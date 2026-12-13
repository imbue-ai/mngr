"""Shared create-orchestration helpers for the Imbue Studio desktop client.

These were extracted from ``app.py`` so that both the browser-facing create
routes (in ``app.py``) and the agent-facing ``/api/v1/workspaces`` create
route (in ``api_v1.py``) can build the same backup request, the same
post-create-attempt account-association callback, and resolve/persist the same region.
``api_v1.py`` cannot import ``app.py`` (``app.py`` imports ``api_v1.py``'s
blueprint factory, which would be a cycle), so this lower-level module is the
single home both import.
"""

from typing import Final

from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_provisioning import env_text_defines_restic_password
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import ConnectionAvailability
from imbue.minds.desktop_client.connections.data_types import ConnectionView
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import connection_backend_from_name
from imbue.minds.desktop_client.connections.primitives import is_region_pinned_for_backend
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.identity_records import IdentityCache
from imbue.minds.desktop_client.imbue_cloud_cli import ActiveShareCache
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.region_preference import GeoLocationCache
from imbue.minds.desktop_client.region_preference import IMBUE_CLOUD_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import MODAL_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import MODAL_REGION_ANY
from imbue.minds.desktop_client.region_preference import MODAL_REGION_NEAREST
from imbue.minds.desktop_client.region_preference import VULTR_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import default_region_for_provider
from imbue.minds.desktop_client.region_preference import known_regions_for_provider
from imbue.minds.desktop_client.region_preference import modal_region_choices
from imbue.minds.desktop_client.region_preference import resolve_default_region
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.shared_workspaces import SHARED_WORKSPACES_PAGE_PATH
from imbue.minds.desktop_client.sharing_handler import ShareQuotaExceededError
from imbue.minds.desktop_client.sharing_handler import SharingError
from imbue.minds.desktop_client.sharing_handler import enable_web_access_for_workspace
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_account_scope import workspace_sharing_settings_route
from imbue.minds.desktop_client.workspace_event_card import build_workspace_system_event_card
from imbue.minds.desktop_client.workspace_record_changes import AccountKeyState
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.errors import MindsConfigError
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import LaunchMode
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId

# Region resolution


def region_provider_key_for_launch_mode(launch_mode: LaunchMode) -> str | None:
    """Map a compute launch mode to its region-config provider key, or None if region-less.

    ``IMBUE_CLOUD``, ``VULTR``, and ``MODAL`` pick the region per create;
    ``DOCKER`` / ``LIMA`` run locally, and the pinned-region clouds (AWS / GCP /
    AZURE) carry their placement on the connection (see
    ``is_region_pinned_for_backend``).
    """
    if launch_mode is LaunchMode.IMBUE_CLOUD:
        return IMBUE_CLOUD_PROVIDER_KEY
    if launch_mode is LaunchMode.VULTR:
        return VULTR_PROVIDER_KEY
    if launch_mode is LaunchMode.MODAL:
        return MODAL_PROVIDER_KEY
    return None


def default_region_for_provider_with_config(
    provider_key: str,
    minds_config: MindsConfig | None,
    geo_cache: GeoLocationCache | None,
) -> str:
    """Resolve the default region to pre-select for a provider (config -> geo -> hardcoded)."""
    configured = minds_config.get_region(provider_key) if minds_config is not None else None
    if geo_cache is not None:
        return resolve_default_region(provider_key, configured, geo_cache)
    # No geo cache (e.g. tests): the stored value if it's a known region, else the hardcoded default.
    if configured and configured in known_regions_for_provider(provider_key):
        return configured
    return default_region_for_provider(provider_key)


def default_modal_region_choice(minds_config: MindsConfig | None) -> str:
    """The Modal placement choice the form pre-selects: the last-used choice, else any region."""
    configured = minds_config.get_region(MODAL_PROVIDER_KEY) if minds_config is not None else None
    if configured and configured in modal_region_choices():
        return configured
    return MODAL_REGION_ANY


class ResolvedRegion(FrozenModel):
    """What a create request's region submission resolved to."""

    region: str = Field(description="The region the create runs in; empty means no placement constraint")
    choice_to_remember: str = Field(
        description="What to store as the provider's last-used pick (a region, or a Modal placement choice); empty stores nothing"
    )


def _resolve_modal_region(
    submitted_choice: str,
    minds_config: MindsConfig | None,
    geo_cache: GeoLocationCache | None,
) -> ResolvedRegion:
    """Modal's placement: any region (no constraint), the nearest resolved now, or a named region."""
    choice = (
        submitted_choice if submitted_choice in modal_region_choices() else default_modal_region_choice(minds_config)
    )
    if choice == MODAL_REGION_ANY:
        return ResolvedRegion(region="", choice_to_remember=choice)
    if choice == MODAL_REGION_NEAREST:
        nearest = (
            resolve_default_region(MODAL_PROVIDER_KEY, None, geo_cache)
            if geo_cache is not None
            else default_region_for_provider(MODAL_PROVIDER_KEY)
        )
        return ResolvedRegion(region=nearest, choice_to_remember=choice)
    return ResolvedRegion(region=choice, choice_to_remember=choice)


def resolve_effective_region(
    launch_mode: LaunchMode,
    submitted_region: str,
    minds_config: MindsConfig | None,
    geo_cache: GeoLocationCache | None,
) -> ResolvedRegion:
    """Resolve the region to actually create in for a submitted create request.

    Honors the user's submitted value when it's a known region for the provider;
    otherwise falls back to the same default precedence the form uses. Modal
    additionally takes the ``any`` and ``nearest`` placement choices, and
    defaults to ``any`` (no ``--region``, which is Modal's cheapest placement).
    Region-less providers (DOCKER / LIMA) resolve to no region.
    """
    provider_key = region_provider_key_for_launch_mode(launch_mode)
    if provider_key is None:
        return ResolvedRegion(region="", choice_to_remember="")
    if provider_key == MODAL_PROVIDER_KEY:
        return _resolve_modal_region(submitted_region, minds_config, geo_cache)
    if submitted_region and submitted_region in known_regions_for_provider(provider_key):
        return ResolvedRegion(region=submitted_region, choice_to_remember=submitted_region)
    region = default_region_for_provider_with_config(provider_key, minds_config, geo_cache)
    return ResolvedRegion(region=region, choice_to_remember=region)


def persist_region_for_launch_mode(
    minds_config: MindsConfig | None,
    launch_mode: LaunchMode,
    region: str,
) -> None:
    """Persist the chosen region (or Modal placement choice) as the provider's new last-used default. Best-effort."""
    provider_key = region_provider_key_for_launch_mode(launch_mode)
    if minds_config is None or provider_key is None or not region:
        return
    # Best-effort: this runs inside the ``on_created`` callback, which the agent
    # creator invokes inside a try/except that marks the create FAILED on any
    # raised exception. A region-persist failure must never flip an
    # already-successful create. ``set_region`` -> ``_write_raw`` can raise a bare
    # ``OSError`` (disk full / permission) in addition to ``MindsConfigError``, so
    # swallow both at debug level.
    try:
        minds_config.set_region(provider_key, region)
    except (MindsConfigError, OSError) as exc:
        logger.debug("Failed to persist region {} for provider {}: {}", region, provider_key, exc)


# The remote clouds are reachable only through a connection instance
# (``<backend>_<hex>``): they never appear as plain compute options in the form
# (each available connection is its own row), and a create in one of these modes
# must name a connection whose credentials are available here.
CONNECTION_ONLY_LAUNCH_MODES: Final[frozenset[LaunchMode]] = frozenset(
    {LaunchMode.AWS, LaunchMode.GCP, LaunchMode.AZURE, LaunchMode.MODAL}
)


class CloudAccountOption(FrozenModel):
    """One cloud connection whose credentials are available on this device."""

    name: str = Field(description="Connection instance name (the create request's cloud_account value)")
    alias: str = Field(description="User-chosen display alias")
    backend: str = Field(description="Cloud backend (aws / gcp / azure / modal)")
    region: str = Field(description="Pinned region / zone for this connection (empty when the region is per create)")
    owner_user_id: str = Field(description="The owning account's user id, or 'local' for the local profile")
    is_region_pinned: bool = Field(
        description="Whether the region is fixed on the connection (else the create form's region picker applies)"
    )


def available_connection_views(connection_store: ConnectionStore | None) -> list[ConnectionView]:
    """The connections a create may target: only those whose credentials are usable here, in the store's order."""
    if connection_store is None:
        return []
    return [
        view for view in connection_store.list_all_views() if view.availability is ConnectionAvailability.AVAILABLE
    ]


def available_cloud_account_options(connection_store: ConnectionStore | None) -> list[CloudAccountOption]:
    """The create form's connection rows, one per usable connection."""
    options: list[CloudAccountOption] = []
    for view in available_connection_views(connection_store):
        backend = connection_backend_from_name(view.backend)
        options.append(
            CloudAccountOption(
                name=view.instance_name,
                alias=view.alias,
                backend=view.backend,
                region=view.region,
                owner_user_id=view.owner_user_id,
                is_region_pinned=backend is not None and is_region_pinned_for_backend(backend),
            )
        )
    return options


@pure
def is_cloud_account_owned_by(option: CloudAccountOption, account_id: str) -> bool:
    """Whether the create's selected account (``""`` for none) may use a connection.

    A local-profile connection is a device provider, like docker and lima: it
    is offered under every account and under none. An account-owned
    connection is offered only under its own account.
    """
    if option.owner_user_id == LOCAL_PROFILE_USER_ID:
        return True
    return option.owner_user_id == account_id


# Post-create-attempt account-association callback


class OnCreatedCallback(MutableModel):
    """Callable that records the workspace<->account association.

    ``__call__`` is the single hook that runs once the inner ``mngr create``
    has returned the canonical ``AgentId``. An id generated before the create
    is fictional for imbue_cloud agents (the lease forces it back to the pool
    host's pre-baked id), and an association made in the route handler would
    be keyed under a phantom row. The agent creator runs the hook once the
    workspace has confirmed its initial data, and also for a workspace that
    was made and did not confirm it. It runs before the create's last step,
    which asks the connector for a repository that it issues only to a
    workspace whose record exists.

    Sharing is machine-level and user-initiated in the self-hosted relay
    design, so nothing tunnel-related happens at create time anymore.
    """

    session_store: MultiAccountSessionStore = Field(frozen=True, description="Session store for account lookup")
    backend_resolver: BackendResolverInterface = Field(
        frozen=True,
        description=(
            "Backend resolver pinged via notify_change() after the association write so the "
            "chrome SSE workspace list refreshes its 'account' field without waiting for the "
            "next 30s discovery heartbeat."
        ),
    )
    account_id: str = Field(
        frozen=True,
        default="",
        description=(
            "Account that owns this workspace. Empty when no account is selected (private "
            "workspace), in which case no association is recorded."
        ),
    )
    display_name: str = Field(
        frozen=True, default="", description="The user-chosen workspace name, seeded into the workspace record."
    )
    color: str | None = Field(
        frozen=True, default=None, description="The user-chosen accent color, seeded into the workspace record."
    )
    is_cloud_row: bool = Field(
        frozen=True,
        default=False,
        description=(
            "True for an account-synced row (imbue_cloud compute or an account-owned connection): the record "
            "carries no hosting device (any device may modify)."
        ),
    )
    provider_kind: str | None = Field(
        frozen=True,
        default=None,
        description=(
            "The provider instance the create addressed, seeded as the record's provider; None leaves the "
            "association to derive it (the account's Imbue Cloud instance for a cloud row, else discovery)."
        ),
    )

    def __call__(self, agent_id: AgentId, host_id: HostId) -> None:
        if not self.account_id:
            return
        # Bind the workspace to the account by seeding its workspace record with
        # the canonical ids. Discovery hasn't seen the workspace yet, so the
        # record starts with just the form metadata; the reconcile's metadata
        # refresh enriches it (provider, secrets) once discovery catches up.
        # Never let an association hiccup fail the create attempt itself.
        try:
            self.session_store.associate_created_workspace(
                user_id=self.account_id,
                agent_id=str(agent_id),
                host_id=str(host_id),
                display_name=self.display_name,
                color=self.color,
                is_cloud_row=self.is_cloud_row,
                provider_kind=self.provider_kind,
            )
        except WorkspaceSyncError as exc:
            logger.warning("Could not record the account association for {}: {}", agent_id, exc)
            return
        # Wake the chrome SSE so the workspace tile picks up its new
        # 'account' field immediately. Without this, the chrome shows
        # the workspace as unassociated until the next discovery cycle
        # (~30s+) writes an unrelated change.
        if isinstance(self.backend_resolver, MngrCliBackendResolver):
            self.backend_resolver.notify_change()


class WebAccessEnabler(MutableModel):
    """Post-create hook that brings sharing up so the new workspace is reachable from /web.

    Best-effort by design: it runs after the account association inside the
    agent creator's ``on_created`` (which marks the whole create FAILED on any
    raised exception), and a share bring-up hiccup must not flip an
    already-successful create -- the user can enable sharing from the
    workspace settings instead.
    """

    cli: ImbueCloudCli = Field(frozen=True, description="CLI used for the connector share bring-up")
    session_store: MultiAccountSessionStore = Field(
        frozen=True, description="Session store resolving the workspace's owning account"
    )
    is_cloud_row: bool = Field(
        frozen=True,
        description=(
            "True for imbue_cloud compute: the share bring-up is client-side either way, "
            "but a cloud row skips the desktop-latency relay-region measurement."
        ),
    )
    backend_resolver: BackendResolverInterface = Field(
        frozen=True,
        description="Resolves the workspace shell's origin label, recorded server-side as the chrome's entry origin",
    )
    client_env_config: ClientEnvConfig = Field(
        frozen=True,
        description=(
            "Captured at construction (in the request context) so the connector/broker URLs can be resolved "
            "in the post-create worker thread, where get_state()'s current_app is unbound."
        ),
    )
    notification_feed: NotificationFeed | None = Field(
        frozen=True,
        default=None,
        description=(
            "Where a failed bring-up is reported to the user: the create itself succeeded and the creating page "
            "has already moved on, so the feed is the one surface that outlives it."
        ),
    )
    active_share_cache: ActiveShareCache = Field(
        frozen=True,
        description=(
            "The readiness poll's connector share-lookup cache (captured in the request context, like "
            "client_env_config). Invalidated after the bring-up attempt, so a negative lookup cached "
            "while this worker was still enabling never delays the ready signal by the cache TTL."
        ),
    )
    identity_cache: IdentityCache | None = Field(
        default=None, frozen=True, description="The desktop's identity cache (captured in the request context)"
    )
    forward_identity: ForwardIdentityPublisher | None = Field(
        default=None,
        frozen=True,
        description="Marks the workspace shared for the forward once the share is up (captured in the request context)",
    )
    machine_operator: MachineOperator | None = Field(
        default=None,
        frozen=True,
        description=(
            "Tells the doorway that serves the workspace that it has web access once the share is up (captured "
            "in the request context)"
        ),
    )
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description="Calls the new workspace's own routes for its share state (captured in the request context)",
    )
    share_state_reader: ShareStateReader = Field(
        frozen=True,
        description="Reads and keeps the new workspace's share state with the app's other sharing requests",
    )

    def __call__(self, agent_id: AgentId, host_id: HostId) -> None:
        try:
            enable_web_access_for_workspace(
                agent_id=agent_id,
                host_id=str(host_id),
                is_cloud_row=self.is_cloud_row,
                cli=self.cli,
                session_store=self.session_store,
                backend_resolver=self.backend_resolver,
                client_env_config=self.client_env_config,
                identity_cache=self.identity_cache,
                forward_identity=self.forward_identity,
                machine_operator=self.machine_operator,
                workspace_routes=self.workspace_routes,
                share_state_reader=self.share_state_reader,
            )
        except ShareQuotaExceededError as exc:
            logger.warning("Could not enable web access for {}: {}", agent_id, exc)
            self._notify_sharing_not_enabled(agent_id, str(exc), is_share_quota_exceeded=True)
        except SharingError as exc:
            logger.warning("Could not enable web access for {}: {}", agent_id, exc)
            self._notify_sharing_not_enabled(agent_id, str(exc), is_share_quota_exceeded=False)
        except Exception as exc:
            # Best-effort side effect: any unexpected failure (a bug, a
            # transport error the share flow did not wrap into SharingError)
            # must be logged with a traceback but never propagate -- this runs
            # in the post-create worker, and a raised error would both crash
            # that worker and skip the create's remaining steps (region
            # persistence). The user can still enable sharing from settings.
            logger.opt(exception=exc).error("Unexpected error enabling web access for {}", agent_id)
            self._notify_sharing_not_enabled(
                agent_id, "an unexpected error; see the logs", is_share_quota_exceeded=False
            )
        finally:
            # Mirror the sharing PUT handler: the share state may have changed
            # even on failure (the connector create can succeed before the
            # injection fails), and a readiness poll racing this worker may
            # have cached a "not shared" lookup -- drop it so the poll sees
            # the new state immediately rather than at TTL expiry.
            self.active_share_cache.invalidate(str(host_id))

    def _notify_sharing_not_enabled(self, agent_id: AgentId, detail: str, is_share_quota_exceeded: bool) -> None:
        if self.notification_feed is None:
            return
        # The card opens the place its remedy names.
        if is_share_quota_exceeded:
            remedy = (
                "Review your shared workspaces to free a slot, then turn sharing on from the workspace's Share panel."
            )
            link_path = SHARED_WORKSPACES_PAGE_PATH
        else:
            remedy = "Turn sharing on from the workspace's Sharing settings to try again."
            link_path = workspace_sharing_settings_route(str(agent_id), share_target=None)
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title="Sharing was not enabled",
                body=f"{detail.rstrip('.')}. {remedy}",
                link_path=link_path,
                backend_resolver=self.backend_resolver,
            )
        )


class CreateOnCreatedCallback(MutableModel):
    """A create's two hooks: the account association, and then optional web access and region persistence.

    ``write_record`` is the association, which the agent creator runs before the
    create's last step and before it is DONE, and before it fails a create whose
    workspace was made and did not confirm its settings. Calling the object runs the rest,
    once the create is DONE: neither web access nor the remembered region is
    part of the create, and neither holds the redirect back. Composing these
    effects into one object (rather than a nested closure at each create call
    site) keeps the shared create orchestration in one place and out of the
    route handlers.
    """

    base_callback: OnCreatedCallback | None = Field(
        frozen=True,
        default=None,
        description="Account-association callback, or None when no account is selected.",
    )
    minds_config: MindsConfig | None = Field(
        frozen=True, default=None, description="Config used to persist the chosen region as the new default."
    )
    launch_mode: LaunchMode = Field(frozen=True, description="Compute launch mode whose region default is updated.")
    region: str = Field(
        frozen=True,
        default="",
        description="The region, or Modal placement choice, to persist as last-used on a successful create.",
    )
    web_access_enabler: WebAccessEnabler | None = Field(
        frozen=True,
        default=None,
        description="Brings sharing up post-create when the form's web-access toggle was on.",
    )

    def write_record(self, agent_id: AgentId, host_id: HostId) -> None:
        if self.base_callback is not None:
            self.base_callback(agent_id, host_id)

    def __call__(self, agent_id: AgentId, host_id: HostId) -> None:
        # Web access rides on the association ``write_record`` made (the share
        # flows resolve the owning account through it), so it runs after.
        if self.web_access_enabler is not None:
            self.web_access_enabler(agent_id, host_id)
        persist_region_for_launch_mode(self.minds_config, self.launch_mode, self.region)


def _build_web_access_enabler(launch_mode: LaunchMode, is_web_access_enabled: bool) -> WebAccessEnabler | None:
    if not is_web_access_enabled:
        return None
    cli = get_state().imbue_cloud_cli
    session_store = get_state().session_store
    client_env_config = get_state().client_env_config
    if cli is None or session_store is None or client_env_config is None:
        # Without the CLI, accounts, or client env config there is nothing to
        # grant (or no connector URL to point the workspace at); the route
        # already refused a web-access create with no account, so this only
        # covers apps assembled without the imbue_cloud integration. Captured
        # here, in the request context, so the enabler -- which runs in a
        # post-create worker thread -- never has to touch current_app.
        logger.warning(
            "Web access was requested but the imbue_cloud CLI, session store, or client env config is not configured"
        )
        return None
    return WebAccessEnabler(
        cli=cli,
        session_store=session_store,
        is_cloud_row=launch_mode is LaunchMode.IMBUE_CLOUD,
        backend_resolver=get_state().backend_resolver,
        client_env_config=client_env_config,
        notification_feed=get_state().notification_feed,
        active_share_cache=get_state().active_share_cache,
        identity_cache=get_state().identity_cache,
        forward_identity=get_state().forward_identity,
        machine_operator=get_state().machine_operator,
        workspace_routes=get_state().workspace_routes_client,
        share_state_reader=get_state().share_state_reader,
    )


def build_create_on_created_callback(
    account_id: str,
    minds_config: MindsConfig | None,
    launch_mode: LaunchMode,
    # The region, or Modal placement choice, to remember as the provider's last-used pick.
    region: str,
    display_name: str = "",
    color: str | None = None,
    is_web_access_enabled: bool = False,
    # True when the create targets a connection the selected account owns: like
    # the account instance, any device that unlocks the account can reach it.
    is_account_owned_connection: bool = False,
    # The connection instance the create addresses (None for every other compute).
    connection_instance_name: str | None = None,
) -> CreateOnCreatedCallback:
    """Build a create's hooks: the association (``write_record``), and web access + region persistence after it."""
    return CreateOnCreatedCallback(
        base_callback=build_on_created_callback(
            account_id,
            display_name=display_name,
            color=color,
            is_cloud_row=launch_mode is LaunchMode.IMBUE_CLOUD or is_account_owned_connection,
            provider_kind=connection_instance_name,
        ),
        minds_config=minds_config,
        launch_mode=launch_mode,
        region=region,
        web_access_enabler=_build_web_access_enabler(launch_mode, is_web_access_enabled),
    )


def build_on_created_callback(
    account_id: str,
    display_name: str = "",
    color: str | None = None,
    is_cloud_row: bool = False,
    provider_kind: str | None = None,
) -> OnCreatedCallback | None:
    """Build a callback that records the account association after an agent create attempt.

    Returns None if no account is selected (nothing to record).
    """
    if not account_id:
        return None

    session_store: MultiAccountSessionStore | None = get_state().session_store
    backend_resolver: BackendResolverInterface = get_state().backend_resolver

    if session_store is None:
        return None

    return OnCreatedCallback(
        session_store=session_store,
        backend_resolver=backend_resolver,
        account_id=account_id,
        display_name=display_name,
        color=color,
        is_cloud_row=is_cloud_row,
        provider_kind=provider_kind,
    )


# The master password question (specs/master-password/spec.md, section 5.11)

CREATE_ERROR_CODE_MASTER_PASSWORD_REQUIRED: Final[str] = "master_password_required"

# Worded for an agent to pass on to the user: an agent cannot be asked the question, and must never be handed
# a master password.
MASTER_PASSWORD_REQUIRED_FOR_CREATE_MESSAGE: Final[str] = (
    "The backups of a workspace that is not on Imbue Cloud, such as one on this computer, can be restored "
    "from another computer only if its account has a master password, and this account has none. "
    "The user sets one in Imbue Studio under Settings > Account, in a window of this account, or declines by "
    "creating such a workspace themselves once, in the app. "
    "A create with backups off (backup_provider CONFIGURE_LATER) or on Imbue Cloud (launch_mode IMBUE_CLOUD) "
    "needs no answer."
)


@pure
def is_master_password_question_raised_by_backups(
    # The key state of the account the workspace is under; None for a workspace under no account.
    account_key_state: AccountKeyState | None,
    is_on_imbue_cloud: bool,
) -> bool:
    """Whether backing a workspace up raises the question of setting a master password.

    It does when the workspace is under an account that has none and is not
    on Imbue Cloud: its backup credentials then stay on this device, and
    nobody can restore the backups once the device is lost. A create with
    backups raises it of the workspace it is about to make, and the Backup
    page of a workspace whose backups are turned on later.
    """
    return account_key_state is AccountKeyState.DEFAULT and not is_on_imbue_cloud


# Worded for an agent to pass on to the user, as the sentence above is.
OWN_STORAGE_NEEDS_MASTER_PASSWORD_FOR_CREATE_MESSAGE: Final[str] = (
    "The backups of a workspace on Imbue Cloud can go to storage of the user's own only if its account has a "
    "master password, and this account has none: the copy of that storage's keys kept with the account would "
    "be readable by Imbue. "
    "The user sets one in Imbue Studio under Settings > Account, in a window of this account. "
    "A create that backs up to Imbue Studio's storage (backup_provider IMBUE_CLOUD), or with backups off "
    "(backup_provider CONFIGURE_LATER), needs none."
)


@pure
def is_own_storage_refused_by_create(
    # The key state of the account the workspace is created under; None for a create under no account.
    account_key_state: AccountKeyState | None,
    launch_mode: LaunchMode,
    backup_provider: BackupProvider,
) -> bool:
    """Whether a create may not send its backups to storage of the user's own.

    It may not when the workspace is on Imbue Cloud under an account that has
    no master password: the encrypted part of its record, which carries its
    backup credentials, is then sealed under a key the connector can derive
    (``specs/web-desktop-consolidation/phase_5_web_backups.md``, section 4.9).
    """
    return (
        account_key_state is AccountKeyState.DEFAULT
        and launch_mode is LaunchMode.IMBUE_CLOUD
        and backup_provider is BackupProvider.API_KEY
    )


def account_key_state_for_backups_question(
    session_store: MultiAccountSessionStore | None, account_id: str
) -> AccountKeyState | None:
    """The key state of the account a workspace is recorded under.

    None for a workspace under no account, and on an app that keeps no
    account records, where a workspace is recorded under none.
    """
    if not account_id or session_store is None or session_store.record_store is None:
        return None
    return session_store.record_store.key_state_of_account(account_id)


def is_master_password_answer_awaited_for_backups(
    session_store: MultiAccountSessionStore | None,
    minds_config: MindsConfig | None,
    account_id: str,
    is_on_imbue_cloud: bool,
) -> bool:
    """Whether backing up a workspace under the account waits on its owner's answer to the master password question.

    The owner answers by setting a master password, after which the question
    is no longer raised, or with "Not now", which this device keeps for the
    account.
    """
    account_key_state = account_key_state_for_backups_question(session_store, account_id)
    if not is_master_password_question_raised_by_backups(account_key_state, is_on_imbue_cloud):
        return False
    return minds_config is None or not minds_config.get_is_master_password_declined_for_local_backups(account_id)


def is_create_awaiting_master_password_answer(
    session_store: MultiAccountSessionStore | None,
    minds_config: MindsConfig | None,
    account_id: str,
    launch_mode: LaunchMode,
    backup_provider: BackupProvider,
) -> bool:
    """Whether a create is refused until its account's owner has answered the master password question.

    A create with backups off raises no question: backups that are turned on
    later raise it then.
    """
    return backup_provider is not BackupProvider.CONFIGURE_LATER and is_master_password_answer_awaited_for_backups(
        session_store, minds_config, account_id, is_on_imbue_cloud=launch_mode is LaunchMode.IMBUE_CLOUD
    )


# Backup request


@pure
def default_backup_provider_for_account(account_email: str) -> BackupProvider:
    """The backup provider a create that names none gets: Imbue backups under an account, nothing without one.

    The same default the create form preselects, applied to the API's create
    (an agent's, or any client that leaves ``backup_provider`` out), so a
    workspace created from inside another is backed up like one created from
    the form. Each workspace gets a repository of its own, keyed by its own
    random password; nothing of another workspace's setup is copied.
    """
    return BackupProvider.IMBUE_CLOUD if account_email else BackupProvider.CONFIGURE_LATER


def build_backup_request_or_error(
    *,
    backup_provider: BackupProvider,
    api_key_env: str,
    account_email: str,
) -> tuple[BackupSetupRequest | None, str | None]:
    """Resolve form backup inputs into a ``BackupSetupRequest`` or an error message.

    No password is involved: repositories are initialized with each
    workspace's own random password, and the master password's only role in
    the application is wrapping the account's sync DEK (see ``dek_store``).
    Returns ``(request, None)`` on success or ``(None, message)`` for a
    validation error the caller should re-render on the form.
    """
    if backup_provider is BackupProvider.CONFIGURE_LATER:
        return BackupSetupRequest(backup_provider=BackupProvider.CONFIGURE_LATER), None
    if backup_provider is BackupProvider.IMBUE_CLOUD and not account_email:
        return None, "Backups to Imbue Cloud need a signed-in account. Sign in, or turn backups off."
    # The user never sets the repository password: Imbue Studio initializes the repo
    # and assigns each workspace its own random RESTIC_PASSWORD, so reject it
    # if a user puts one in the api_key env block.
    if backup_provider is BackupProvider.API_KEY and env_text_defines_restic_password(api_key_env):
        return None, (
            "Leave the password out -- Imbue Studio gives each workspace its own. "
            "Provide only the backup location and the keys it needs."
        )
    return (
        BackupSetupRequest(
            backup_provider=backup_provider,
            api_key_env_text=api_key_env if backup_provider is BackupProvider.API_KEY else "",
            account_email=account_email,
        ),
        None,
    )
