"""Typed dependency holder for the Flask desktop-client app.

Replaces the FastAPI ``app.state`` namespace. A single
:class:`DesktopClientState` is stashed on the Flask app's
``extensions`` mapping at construction time and read back via
:func:`get_state` -- from request handlers (which default to
``current_app``) and from background threads (which pass the app
explicitly, since there is no app context off the request path).

Field names intentionally mirror the old ``app.state.<name>`` attribute
names so handler bodies read ``get_state().<name>`` unchanged.
"""

import threading
from pathlib import Path
from typing import Final

import httpx2
from flask import Flask
from flask import current_app
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.auth import AuthStoreInterface
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_store_migration import BackupStoreMigrationManager
from imbue.minds.desktop_client.backup_trim import BackupTrimManager
from imbue.minds.desktop_client.connection_operations import ConnectionOperationRegistry
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.connector_http import ConnectorHttpRoute
from imbue.minds.desktop_client.device_resource_monitor import DeviceResourceMonitor
from imbue.minds.desktop_client.discovery_health import DiscoveryHealthWatchdog
from imbue.minds.desktop_client.environment_signals import ConnectivityDetector
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.forward_cli import EnvelopeStreamConsumer
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.identity_records import IdentityCache
from imbue.minds.desktop_client.imbue_cloud_cli import ActiveShareCache
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_request_sync import MachineRequestSync
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReader
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.permission_requests_consumer import PermissionRequestsConsumer
from imbue.minds.desktop_client.latchkey.sign_in import SignIns
from imbue.minds.desktop_client.local_prerequisites import HostProbeInterface
from imbue.minds.desktop_client.machine_stop_kinds import MachineStopKindTracker
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.notification import NotificationDispatcher
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.profile_ingestion import PageSessionRegistry
from imbue.minds.desktop_client.program_resolution import LoginShellPath
from imbue.minds.desktop_client.provider_relay import ProviderRelayRegistry
from imbue.minds.desktop_client.region_preference import GeoLocationCache
from imbue.minds.desktop_client.request_handler import RequestEventHandler
from imbue.minds.desktop_client.saved_share_links import SavedShareLinkStore
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import MachineSharingLockRegistry
from imbue.minds.desktop_client.share_materials_injection import ShareGatewayStatusCache
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.sign_in_browser import InstalledSignInBrowsers
from imbue.minds.desktop_client.sign_in_browser import SignInBrowsersInterface
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.turn_credentials import TurnCredentialBroker
from imbue.minds.desktop_client.ui_channel import UiChannelBroadcaster
from imbue.minds.desktop_client.ui_publisher import UiStatePublisher
from imbue.minds.desktop_client.update_service import WorkspaceUpdateService
from imbue.minds.desktop_client.wallpaper_cache import WallpaperCache
from imbue.minds.desktop_client.wallpaper_cache import WallpaperRefresher
from imbue.minds.desktop_client.workspace_color_writes import WorkspaceColorWrites
from imbue.minds.desktop_client.workspace_diagnostics import WorkspaceCollectionQueue
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_install_settings_store import WorkspaceInstallSettingsStore
from imbue.minds.desktop_client.workspace_operations import InMemoryWorkspaceOperationRegistry
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRegistryInterface
from imbue.minds.desktop_client.workspace_profile_writer import WorkspaceProfileWriter
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_service_route import WorkspaceServiceForwardRoute
from imbue.minds.primitives import OutputFormat
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.mngr.primitives import HostName
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor

_STATE_KEY: Final[str] = "minds_desktop_client_state"


class DesktopClientState(MutableModel):
    """All runtime dependencies the desktop-client request handlers read.

    Most fields are configuration set once at construction (``frozen=True``).
    ``http_client`` and ``permission_requests_consumer`` are mutated during
    the app's lifetime and are intentionally not frozen.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    auth_store: AuthStoreInterface = Field(frozen=True, description="Cookie/session auth store")
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Agent/host discovery resolver")
    http_client: httpx2.Client | None = Field(
        default=None,
        description=(
            "HTTP client for the share-URL readiness probe (its only consumer), created by the "
            "runtime verifying certificate chains but not hostnames -- Python's ssl cannot match "
            "the underscore labels (system_interface-<rand>) of workspaces built before labels "
            "became strict hostname labels. Injected in tests."
        ),
    )
    agent_creator: AgentCreator | None = Field(
        default=None, frozen=True, description="In-flight agent create attempt manager"
    )
    configured_host_name_base: HostName | None = Field(
        default=None,
        frozen=True,
        description="The operator's base for the name of a create that submits none; None gives it an automatic name made for its owner",
    )
    workspace_routes_client: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description=(
            "Calls a workspace's own routes (its sharing grants, profile, backups and updates) through mngr "
            "forward; None without a forward, where every such operation runs its mngr exec command"
        ),
    )
    workspace_service_route: WorkspaceServiceForwardRoute | None = Field(
        default=None,
        frozen=True,
        description=(
            "Reaches a workspace's services through mngr forward, for the workspace pass-through; "
            "None without a forward to reach them through"
        ),
    )
    connector_route: ConnectorHttpRoute | None = Field(
        default=None,
        frozen=True,
        description=(
            "Reaches the connector over HTTP with a signed-in account's session token, for the connector "
            "pass-through; None on an app with no Imbue Cloud configured"
        ),
    )
    imbue_cloud_cli: ImbueCloudCli | None = Field(
        default=None, frozen=True, description="imbue_cloud plugin CLI wrapper"
    )
    turn_credential_broker: TurnCredentialBroker | None = Field(
        default=None,
        frozen=True,
        description="Mints and caches relay credentials for the Screen's ice-servers route; None answers none",
    )
    notification_dispatcher: NotificationDispatcher | None = Field(
        default=None, frozen=True, description="OS notification dispatcher"
    )
    notification_feed: NotificationFeed | None = Field(
        default=None,
        frozen=True,
        description=(
            "Durable in-memory notification feed, reconciled by the channel's notifications "
            "derive; wired by create_desktop_client (None only for apps constructed without it)"
        ),
    )
    api_v1_paths: InstallationPaths | None = Field(
        default=None, frozen=True, description="Workspace data paths; gates the /api/v1 mount"
    )
    minds_config: MindsConfig | None = Field(
        default=None, frozen=True, description="Per-user Imbue Studio config store"
    )
    provider_relay_registry: ProviderRelayRegistry = Field(
        default_factory=ProviderRelayRegistry,
        frozen=True,
        description="Provider sign-in relays armed on this machine, one per callback port",
    )
    sign_in_browsers: SignInBrowsersInterface = Field(
        default_factory=InstalledSignInBrowsers,
        frozen=True,
        description="The browsers a provider sign-in can open in, and opening one there",
    )
    geo_location_cache: GeoLocationCache = Field(
        default_factory=GeoLocationCache, description="One-shot IP-geolocation cache for region defaults"
    )
    host_probe: HostProbeInterface | None = Field(
        default=None,
        frozen=True,
        description=(
            "Reads what the local compute backends need from this machine (Docker, runsc, QEMU/KVM) for the "
            "create form; wired by create_desktop_client (None only for apps constructed without it)"
        ),
    )
    ui_channel_broadcaster: UiChannelBroadcaster = Field(
        default_factory=UiChannelBroadcaster,
        description="Fans serialized /ui/ws channel frames out to every connected SPA window",
    )
    ui_publisher: UiStatePublisher | None = Field(
        default=None,
        description=(
            "Edge-driven publisher deriving+diffing chrome state onto the channel; wired by "
            "create_desktop_client (None only for apps constructed without it, e.g. minimal tests)"
        ),
    )
    machine_stop_kind_tracker: MachineStopKindTracker | None = Field(
        default=None,
        description=(
            "Reads why each stopped cloud machine is stopped from the connector, for the list and the "
            "recovery gate; its background loop is stopped at shutdown (None in minimal tests)"
        ),
    )
    client_env_config: ClientEnvConfig | None = Field(
        default=None, frozen=True, description="Loaded per-env client config (connector URL, etc.)"
    )
    envelope_stream_consumer: EnvelopeStreamConsumer | None = Field(
        default=None, frozen=True, description="mngr forward envelope stream consumer"
    )
    session_store: MultiAccountSessionStore | None = Field(
        default=None, frozen=True, description="Multi-account session store"
    )
    sync_scheduler: WorkspaceSyncScheduler | None = Field(
        default=None, frozen=True, description="Background workspace-record sync loop (kicked on auth changes)"
    )
    folder_sync_manager: FolderSyncManager | None = Field(
        default=None,
        frozen=True,
        description=(
            "Owns the ``mngr pair`` subprocess behind each synced shared path; None when there "
            "is no root concurrency group to run them on, which the pane reports as syncing "
            "being unsupported"
        ),
    )
    connection_store: ConnectionStore | None = Field(
        default=None, frozen=True, description="Per-account cloud connection replicas + the local profile"
    )
    account_settings_store: AccountSettingsStore | None = Field(
        default=None,
        frozen=True,
        description="Per-account replicas of the synced settings document (the device's included)",
    )
    shared_with_me_store: SharedWithMeStore | None = Field(
        default=None,
        frozen=True,
        description="What is shared with each signed-in account: the listing cache and the account documents",
    )
    wallpaper_cache: WallpaperCache | None = Field(
        default=None,
        frozen=True,
        description="The wallpapers the home page paints owned workspace cards with; None without a data dir",
    )
    wallpaper_refresher: WallpaperRefresher | None = Field(
        default=None,
        frozen=True,
        description="Fetches a loaded workspace's wallpaper through the forward; None without a forward to read through",
    )
    workspace_facts_cache: WorkspaceFactsCache | None = Field(
        default=None,
        frozen=True,
        description="Cache of the per-workspace facts that live in each workspace (spec section 7.4)",
    )
    workspace_install_settings_store: WorkspaceInstallSettingsStore | None = Field(
        default=None,
        frozen=True,
        description=(
            "What this install holds per workspace: this computer's client-permission decisions. None for an app "
            "built without a data directory, whose client-permission routes answer 503"
        ),
    )
    saved_share_link_store: SavedShareLinkStore | None = Field(
        default=None,
        frozen=True,
        description=(
            "The share link this computer last saw each workspace's share confirmed at. None for an app built "
            "without a data directory, which keeps none"
        ),
    )
    workspace_profile_writer: WorkspaceProfileWriter | None = Field(
        default=None,
        frozen=True,
        description=(
            "Materializes the profile snapshot into workspaces from before the workspace routes; None in a build "
            "with no mngr caller"
        ),
    )
    provider_materializer: ProviderSettingsMaterializer | None = Field(
        default=None,
        frozen=True,
        description="The single writer of account/connection provider blocks (bounces discovery on change)",
    )
    pending_requests: PendingRequestsInterface | None = Field(
        default=None,
        frozen=True,
        description=(
            "The one answer to 'what permission requests are pending?': gateway-backed reads "
            "plus the append-only verdict index (see latchkey/pending_requests.py)."
        ),
    )
    request_ids_warned_of_agent_named_elsewhere: set[str] = Field(
        default_factory=set,
        frozen=True,
        description=(
            "The pending requests a warning was logged for because the agent each names is not one of the "
            "workspace it belongs to. Every pass that tells the windows of the requests sees them again, so "
            "each is warned about the first time only."
        ),
    )
    request_event_handlers: tuple[RequestEventHandler, ...] = Field(
        default=(), frozen=True, description="Registered request-event grant/deny handlers"
    )
    auth_server_port: int = Field(default=0, frozen=True, description="Bare-origin server port")
    mngr_forward_port: int = Field(default=0, frozen=True, description="mngr forward plugin port")
    mngr_forward_preauth_cookie: str | None = Field(
        default=None, frozen=True, description="Preauth cookie accepted by the mngr forward plugin"
    )
    mngr_forward_browser_bridge_token: str | None = Field(
        default=None,
        frozen=True,
        description="Spawn-time secret for the plugin's /_bridge route (browser twin of the preauth cookie)",
    )
    auth_output_format: OutputFormat = Field(
        default=OutputFormat.JSONL, frozen=True, description="Output format for emitted JSONL events"
    )
    root_concurrency_group: ConcurrencyGroup | None = Field(
        default=None, frozen=True, description="Root concurrency group owning background strands"
    )
    login_shell_path: LoginShellPath | None = Field(
        default=None,
        frozen=True,
        description=(
            "The user's login-shell PATH, read on demand: where a remote command's bare program name resolves, "
            "for the approval dialog and the executor alike. None when the app has no concurrency group to run "
            "the shell under, in which case the desktop's own PATH is used"
        ),
    )
    system_interface_health_tracker: SystemInterfaceHealthTracker | None = Field(
        default=None, frozen=True, description="System-interface health tracker"
    )
    discovery_health_watchdog: DiscoveryHealthWatchdog | None = Field(
        default=None, frozen=True, description="App-global discovery-pipeline health watchdog"
    )
    connectivity_detector: ConnectivityDetector | None = Field(
        default=None,
        frozen=True,
        description="Whether this device can reach anything, for the restart paths that would otherwise be doomed",
    )
    device_resource_monitor: DeviceResourceMonitor | None = Field(
        default=None, frozen=True, description="The titlebar resource gauge's readings of this computer"
    )
    mngr_binary: str = Field(default="mngr", frozen=True, description="Path/name of the mngr binary to shell out to")
    mngr_caller: MngrCaller | None = Field(
        default=None,
        frozen=True,
        description="Warm-process mngr CLI caller for in-request invocations (get-help /assist); tests inject a fake",
    )
    mngr_host_dir: Path = Field(
        default_factory=lambda: Path.home() / ".mngr", frozen=True, description="MNGR_HOST_DIR"
    )
    workspace_color_writes: WorkspaceColorWrites = Field(
        default_factory=WorkspaceColorWrites,
        frozen=True,
        description="Serializes each workspace's color label writes, dropping picks a newer one replaced",
    )
    minds_api_key: str | None = Field(
        default=None, frozen=True, description="Central Imbue Studio API key for /api/v1 + WebDAV"
    )
    session_preauth_cookie: SecretStr | None = Field(
        default=None,
        frozen=True,
        description="Session cookie value accepted as-is from the desktop app that started this process; None outside it",
    )
    latchkey_forward_supervisor: LatchkeyForwardSupervisor | None = Field(
        default=None,
        frozen=True,
        description="Handle on the mngr latchkey forward child started at launch and stopped by the shutdown teardown",
    )
    local_doorway: LocalDoorway | None = Field(
        default=None,
        frozen=True,
        description=(
            "The doorway of this computer, which the backend runs in place of the forward's latchkey gateway "
            "where the use_local_doorway setting, or the env's default for an install that does not hold it, "
            "says so. None otherwise."
        ),
    )
    is_doorway_missing_from_build: bool = Field(
        default=False,
        frozen=True,
        description=(
            "Whether this env runs the doorway by default and this build lacks part of it, so that this "
            "computer runs the latchkey gateway, or the machines of new workspaces get its package, where a "
            "packaged app would use the doorway. Only a run from a checkout whose doorway was not built is so."
        ),
    )
    latchkey_access: LatchkeyAccess | None = Field(
        default=None,
        frozen=True,
        description=(
            "This computer's latchkey, its gateway's client and what a verdict on a request is sent with: what "
            "the routes about a machine's connections work through. None in minimal setups, which have no latchkey."
        ),
    )
    sign_ins: SignIns = Field(
        default_factory=SignIns,
        frozen=True,
        description="The browser sign-ins this app is running, so that the page can end the one it started",
    )
    machine_operator: MachineOperator | None = Field(
        default=None,
        frozen=True,
        description=(
            "Reads and edits a remote workspace's own machine -- its credentials and the policy its "
            "gateway enforces -- synchronously, blocking the caller until the machine answers. None in "
            "minimal setups, which can reach no machine at all and so leave the local edit as the whole "
            "change."
        ),
    )
    device_id: str = Field(
        default="",
        frozen=True,
        description=(
            "This install's device id. Empty when the app was built without one (minimal setups, tests), "
            "and desktop egress is then unsupported."
        ),
    )
    permission_requests_consumer: PermissionRequestsConsumer | None = Field(
        default=None, description="Streaming permission-requests consumer (wired post-construction)"
    )
    machine_request_sync: MachineRequestSync | None = Field(
        default=None,
        description=(
            "Carries a verdict given here to the remote machine that filed the request, and keeps this desktop's "
            "pending requests in step with every machine's records (wired post-construction); None in minimal "
            "setups, which can reach no machine at all."
        ),
    )
    machine_requests_reader: MachineRequestsReader | None = Field(
        default=None,
        description=(
            "Reads the permission requests each machine keeps itself into what the windows are told (wired "
            "post-construction); None in minimal setups, which can reach no machine at all."
        ),
    )
    shutdown_event: threading.Event = Field(
        default_factory=threading.Event, description="Cross-thread flag SSE handlers poll to exit on shutdown"
    )
    connection_operations: ConnectionOperationRegistry = Field(
        default_factory=ConnectionOperationRegistry,
        frozen=True,
        description="The in-flight and recently finished connection registrations and credential updates",
    )
    workspace_operation_registry: WorkspaceOperationRegistryInterface = Field(
        default_factory=InMemoryWorkspaceOperationRegistry,
        description="In-memory registry tracking in-process workspace operations (restart) + their logs",
    )
    backup_trim_manager: BackupTrimManager = Field(
        default_factory=BackupTrimManager,
        frozen=True,
        description="Runs the over-quota backup trim flow on detached threads and tracks per-account progress",
    )
    backup_store_migration_manager: BackupStoreMigrationManager = Field(
        default_factory=BackupStoreMigrationManager,
        frozen=True,
        description="Moves legacy bucket-backed backups into the backup store, a few workspaces per status batch",
    )
    ssh_tunnel_manager: SSHTunnelManager = Field(
        default_factory=SSHTunnelManager,
        description=(
            "Reverse-SSH-tunnel manager owning hub-brokered tunnels into calling workspaces "
            "(local cross-workspace SSH access). Idle until first use; torn down on shutdown."
        ),
    )
    machine_sharing_locks: MachineSharingLockRegistry = Field(
        default_factory=MachineSharingLockRegistry,
        frozen=True,
        description="Per-machine locks serializing the machine-sharing PUT/DELETE handlers",
    )
    workspace_collection_queue: WorkspaceCollectionQueue = Field(
        default_factory=WorkspaceCollectionQueue,
        frozen=True,
        description="Runs bug-report workspace collections one at a time per workspace",
    )
    workspace_update_service: WorkspaceUpdateService | None = Field(
        default=None,
        frozen=True,
        description=(
            "Dispatches and closes out workspace template updates; None for apps built without "
            "an mngr caller (minimal tests), where every update route answers 503"
        ),
    )
    active_share_cache: ActiveShareCache = Field(
        default_factory=ActiveShareCache,
        frozen=True,
        description=(
            "Short-TTL cache of connector share lookups for the sharing readiness poll "
            "(invalidated by the sharing PUT/DELETE handlers)"
        ),
    )
    identity_cache: IdentityCache | None = Field(
        default=None,
        frozen=True,
        description="Cache of other users' identity records (renders user-id grants); None disables lookups",
    )
    forward_identity: ForwardIdentityPublisher | None = Field(
        default=None,
        frozen=True,
        description=(
            "Keeps the forward's request-headers file (the X-Imbue-Identity contract) in step with "
            "which workspaces are shared; None when the app runs without a session store"
        ),
    )
    gateway_status_cache: ShareGatewayStatusCache = Field(
        default_factory=ShareGatewayStatusCache,
        frozen=True,
        description=(
            "Short-TTL cache of in-workspace share gateway status reads for the sharing readiness poll "
            "(invalidated by the sharing PUT/DELETE handlers)"
        ),
    )
    share_state_reader: ShareStateReader = Field(
        default_factory=ShareStateReader,
        frozen=True,
        description=(
            "Reads workspaces' share state one exec at a time per workspace, and keeps the state each was last "
            "read or left in"
        ),
    )

    page_profile_sessions: PageSessionRegistry = Field(
        default_factory=PageSessionRegistry,
        frozen=True,
        description="The synthetic trace process of each page's profiling session; only written to under --profile",
    )

    def has_doorway_machine_package(self) -> bool:
        """Whether this app's forward holds the doorway's installer, which is what installs the doorway on a machine.

        A machine marked for the doorway by an app without it gets no gateway at all: the forward leaves such a
        machine alone. An app that holds the installer and no package of its own, as a packaged build does,
        installs from the env's apt repository, so a machine it marks gets its doorway only once that
        repository can be read.
        """
        supervisor = self.latchkey_forward_supervisor
        return supervisor is not None and supervisor.doorway_package_directory is not None

    def is_doorway_offered_here(self) -> bool:
        """Whether a create in this app may ask for the doorway: the env offers it, and the app can install it."""
        config = self.client_env_config
        return config is not None and config.is_doorway_offered and self.has_doorway_machine_package()

    def is_doorway_on_by_default_here(self) -> bool:
        """Whether a create that does not say runs its machine on the doorway, where the machine is its own.

        A default is followed only where the doorway can be asked for at all, so an app that has no installer
        for it creates on the gateway's package and never fails a create for it. Holding the installer is all
        this asks: it does not know whether the env's apt repository, which an app with no package of its own
        installs from, has been published.
        """
        config = self.client_env_config
        return config is not None and config.is_doorway_on_by_default and self.is_doorway_offered_here()

    def invalidate_sharing_caches(self, host_id: str) -> None:
        """Drop the readiness poll's cached share lookup and gateway verdict for one machine."""
        self.active_share_cache.invalidate(host_id)
        self.gateway_status_cache.invalidate(host_id)


def set_state(app: Flask, state: DesktopClientState) -> None:
    """Stash the desktop-client state on the Flask app's extensions mapping."""
    app.extensions[_STATE_KEY] = state


def get_state(app: Flask | None = None) -> DesktopClientState:
    """Return the desktop-client state for ``app`` (or the current app).

    Pass ``app`` explicitly from background threads, where there is no
    request/app context for ``current_app`` to resolve.
    """
    target = app if app is not None else current_app
    # ``extensions`` values are typed ``Any``; the key is only ever populated by
    # ``set_state`` with a DesktopClientState. A missing key raises KeyError,
    # which is the right signal for "create_desktop_client() never ran".
    return target.extensions[_STATE_KEY]
