"""``minds run``: spawn ``mngr forward`` and serve the bare-origin Imbue Studio UI.

Replaces the deleted ``desktop_client/runner.py``. The auth + subdomain-
forwarding logic lives in the ``mngr_forward`` plugin now; this command:

1. Spawns ``mngr forward --service system_interface --preauth-cookie ...`` as
   a subprocess via ``EnvelopeStreamConsumer`` (which feeds the surviving
   ``MngrCliBackendResolver`` from the plugin's envelope stream).
2. Builds the slimmed Imbue Studio bare-origin Flask app and runs it on
   ``--port`` (default 8420).
3. Emits a ``mngr_forward_started`` JSONL event on stdout carrying the
   preauth cookie value, the path of the proxy's local CA certificate, and
   the tier's accounts origin, so the Electron shell can pre-set
   ``mngr_forward_session=<value>`` on ``localhost:<mngr-forward-port>``,
   pin the proxy's TLS to that CA before the first agent-subdomain
   navigation, and recognize the accounts origin a shared workspace's frame
   signs in on (specs/shared-with-me, 4.7).

Agents reach the Imbue Studio API via the latchkey gateway's bundled
``minds-api-proxy`` extension rather than over a per-agent reverse SSH
tunnel; the supervisor wires a gateway into each agent's container (the
desktop gateway reverse-tunneled in, or the VPS-resident gateway
provisioned where the container reaches it over its docker bridge).
"""

import os
import platform
import secrets
import socket
import tempfile
import threading
import webbrowser
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import AbstractSet
from typing import Final

import click
from loguru import logger
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.profiling import enable_writer
from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import MindsRoot
from imbue.minds.bootstrap import PROFILE_FILE_ENV_VAR
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.bootstrap import resolve_effective_mngr_host_dir
from imbue.minds.bootstrap import resolve_minds_root_name
from imbue.minds.build_info import resolve_git_sha
from imbue.minds.build_info import resolve_release_id
from imbue.minds.cli.latchkey_bundle_diagnostics import log_latchkey_bundle_diagnostics
from imbue.minds.config.data_types import DEFAULT_DESKTOP_CLIENT_HOST
from imbue.minds.config.data_types import DEFAULT_DESKTOP_CLIENT_PORT
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.config.loader import EnvConfigError
from imbue.minds.config.loader import load_client_config
from imbue.minds.config.loader import resolve_client_config_path
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.agent_creator import sweep_orphaned_initial_data_copies
from imbue.minds.desktop_client.agent_creator import sweep_orphaned_scratch_clones
from imbue.minds.desktop_client.api_key_store import generate_api_key
from imbue.minds.desktop_client.api_socket import ApiSocketError
from imbue.minds.desktop_client.api_socket import prepare_socket_path
from imbue.minds.desktop_client.api_socket import resolve_api_socket_location
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.app import start_discovery_health_watchdog_loop
from imbue.minds.desktop_client.app import start_folder_syncs
from imbue.minds.desktop_client.app import start_sleep_heartbeat_loop
from imbue.minds.desktop_client.app import start_system_interface_health_probe_loop
from imbue.minds.desktop_client.app import start_workspace_update_loops
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import install_app_in_workspace
from imbue.minds.desktop_client.app_record import app_record_path
from imbue.minds.desktop_client.app_record import build_app_record
from imbue.minds.desktop_client.app_record import parse_launch_command_from_environ
from imbue.minds.desktop_client.app_record import remove_app_record
from imbue.minds.desktop_client.app_record import write_app_record
from imbue.minds.desktop_client.auth import AuthStoreInterface
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backup_reaper import BackupReaperManager
from imbue.minds.desktop_client.backup_reaper import make_quota_evictor
from imbue.minds.desktop_client.backup_verification_store import flush_pending_backup_verification_writes
from imbue.minds.desktop_client.connections.account_lifecycle import list_signed_in_accounts_from_session_store
from imbue.minds.desktop_client.connections.account_lifecycle import sign_out_dead_account
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.connections.provider_settings import is_provider_polled_here
from imbue.minds.desktop_client.connections.provider_settings import read_signed_in_accounts_from_index_or_none
from imbue.minds.desktop_client.device_identity import get_or_create_device_id
from imbue.minds.desktop_client.device_resource_monitor import DeviceResourceMonitor
from imbue.minds.desktop_client.device_resource_monitor import DeviceResourceSettingsStore
from imbue.minds.desktop_client.device_resource_monitor import PsutilDeviceResourceReader
from imbue.minds.desktop_client.discovery_health import DiscoveryHealthWatchdog
from imbue.minds.desktop_client.discovery_health import SupervisorProducerRemediator
from imbue.minds.desktop_client.environment_signals import ConnectivityDetector
from imbue.minds.desktop_client.environment_signals import SleepTracker
from imbue.minds.desktop_client.forward_cli import EnvelopeStreamConsumer
from imbue.minds.desktop_client.forward_cli import ForwardSubprocessConfig
from imbue.minds.desktop_client.forward_cli import start_mngr_forward
from imbue.minds.desktop_client.forward_identity import FORWARD_HEADERS_FILENAME
from imbue.minds.desktop_client.forward_identity import ForwardHeadersFile
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.forward_identity import remove_legacy_forward_identity_file
from imbue.minds.desktop_client.full_disk_access_probe import start_full_disk_access_probe
from imbue.minds.desktop_client.host_access_material import ed25519_public_key_line
from imbue.minds.desktop_client.host_names import read_configured_host_name_base
from imbue.minds.desktop_client.host_timezone import read_host_timezone
from imbue.minds.desktop_client.identity_records import IDENTITY_CACHE_FILENAME
from imbue.minds.desktop_client.identity_records import IdentityCache
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.laptop_agent_types_seed import seed_laptop_agent_types_for_minds
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.handlers.accounts import AccountsPermissionGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.file_sharing import FileSharingGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.handlers.remote_execution import RemoteExecutionGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.workspace import WorkspacePermissionGrantHandler
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.local_doorway import choose_local_doorway_addresses
from imbue.minds.desktop_client.latchkey.local_doorway import decide_is_local_doorway_enabled
from imbue.minds.desktop_client.latchkey.local_doorway import desktop_gateway_directory_preparer
from imbue.minds.desktop_client.latchkey.local_doorway import doorway_source_for_machines
from imbue.minds.desktop_client.latchkey.local_doorway import find_checkout_root
from imbue.minds.desktop_client.latchkey.local_doorway import is_doorway_missing_from_build
from imbue.minds.desktop_client.latchkey.local_doorway import is_doorway_program_present
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_doorway_binary
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_doorway_machine_package_directory
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_answer_key_path
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_setting
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_request_sync import MachineRequestSync
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReader
from imbue.minds.desktop_client.latchkey.owner_operations import fetch_well_known_json
from imbue.minds.desktop_client.latchkey.pending_requests import GatewayPendingRequests
from imbue.minds.desktop_client.latchkey.pending_requests import MachineAwarePendingRequests
from imbue.minds.desktop_client.latchkey.permission_requests_consumer import PermissionRequestsConsumer
from imbue.minds.desktop_client.latchkey_auto_register import LatchkeyAutoRegister
from imbue.minds.desktop_client.lima_image_prefetch import LimaImageCreateGate
from imbue.minds.desktop_client.lima_image_prefetch import is_lima_image_cache_disabled
from imbue.minds.desktop_client.lima_image_prefetch import make_lima_image_prefetcher
from imbue.minds.desktop_client.lima_image_prefetch import make_lima_image_source
from imbue.minds.desktop_client.local_prerequisites import host_platform_from_system
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.notification import NotificationDispatcher
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptStore
from imbue.minds.desktop_client.server import desktop_client_runtime
from imbue.minds.desktop_client.server import serve_desktop_client
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.settings.migration import migrate_account_keyed_settings
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeDocumentStore
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.shared_workspaces import clear_materials_of_shares_retired_elsewhere
from imbue.minds.desktop_client.startup_reconcile import PendingCreateAttemptDiscoverySweep
from imbue.minds.desktop_client.startup_reconcile import StartupHostReconciler
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.supertokens_routes import bounce_latchkey_forward_supervisor
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.system_interface_health import BackendFailureRecorder
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.turn_credentials import ConnectorTurnCredentialClient
from imbue.minds.desktop_client.turn_credentials import TurnCredentialBroker
from imbue.minds.desktop_client.ui_api_settings import apply_account_settings_change_side_effects
from imbue.minds.desktop_client.update_channel import read_release_channel
from imbue.minds.desktop_client.workspace_defaults import DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
from imbue.minds.desktop_client.workspace_defaults import FALLBACK_BRANCH
from imbue.minds.desktop_client.workspace_defaults import is_local_workspace_defaults_opt_in
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_facts_migration import migrate_per_workspace_facts
from imbue.minds.desktop_client.workspace_label_follow import write_records_to_labels
from imbue.minds.desktop_client.workspace_profile_writer import WorkspaceProfileWriter
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import read_device_label
from imbue.minds.desktop_client.workspace_recovery import ProviderErrorConnectivityTrigger
from imbue.minds.desktop_client.workspace_recovery import WorkspaceSshEndpointSource
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_service_route import make_workspace_service_forward_route
from imbue.minds.desktop_client.workspace_template_cache import TEMPLATE_CACHE_DIRNAME
from imbue.minds.desktop_client.workspace_template_cache import make_workspace_template_cache
from imbue.minds.desktop_client.workspace_template_cache import resolve_release_tag_commit
from imbue.minds.envs.docker_cleanup import DockerCleanupError
from imbue.minds.envs.docker_cleanup import start_active_env_state_container
from imbue.minds.errors import LocalDoorwayError
from imbue.minds.primitives import OneTimeCode
from imbue.minds.primitives import OutputFormat
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.mngr_caller import get_default_mngr_caller
from imbue.minds.utils.output import emit_event
from imbue.minds.utils.sentry.core import latchkey_forward_sentry_consent_path
from imbue.minds.utils.sentry.core import resolve_anonymous_user_id
from imbue.minds.utils.sentry.core import resolve_latchkey_forward_sentry_env
from imbue.minds.utils.sentry.core import resolve_sentry_environment
from imbue.minds.utils.sentry.core import setup_sentry
from imbue.minds.utils.sentry.core import write_latchkey_forward_sentry_consent
from imbue.mngr.api.discovery_events import get_discovery_events_dir
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.logging import get_default_cli_events_log_dir
from imbue.mngr.utils.parent_process import start_grandparent_death_watcher
from imbue.mngr_forward.tls import local_ca_cert_path
from imbue.mngr_latchkey.core import LATCHKEY_BINARY
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.device_metadata import build_device_metadata_env
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor
from imbue.mngr_latchkey.remote.sign_in_store import remove_sign_in_stores_left_behind
from imbue.mngr_latchkey.services_catalog import ServicesCatalog

# How long `minds run` waits for the spawned `mngr forward` plugin to report
# its bound port via a `listening` envelope before treating startup as failed.
# The plugin emits this from its own server's startup, so on a warm
# install the wait only needs to cover the subprocess's own interpreter
# start and imports. On a cold install (vanilla Mac, no `~/.minds/.venv`),
# uv has to download the python toolchain + install the venv + load
# plugins first; that can take 30-60s on a fresh machine. A 5s budget was
# tight enough to deterministically fail every first-time-user launch on
# a clean Mac (proven via Tart VM). Give it 120s to comfortably cover
# cold-install while still surfacing a real wedge before the user gives up.
_MNGR_FORWARD_LISTEN_TIMEOUT_SECONDS: Final[float] = 120.0

_SESSION_PREAUTH_COOKIE_LENGTH: Final[int] = 64

# Env var read by the bundled ``minds-api-proxy`` gateway extension to
# decide where to forward inbound proxy requests. Published to the
# ``mngr latchkey forward`` supervisor (and from there to the
# gateway, and from there to the extension) on every Imbue Studio startup so
# the proxy always points at the current bare-origin port, even when
# Imbue Studio re-binds to a different port across restarts.
MINDS_API_PROXY_URL_ENV_VAR: Final[str] = "LATCHKEY_EXTENSION_MINDS_API_URL"

# Env var read by the bundled ``minds-api-proxy`` gateway extension on
# each request; the proxy injects this value as ``Authorization: Bearer
# <key>`` on every forwarded request. Freshly generated per ``minds
# run`` and never persisted to disk -- the supervisor is restarted on
# every Imbue Studio startup and gets the current value in its env, the bare-
# origin server sees the same in-memory value, and the agent itself
# never sees the key at all.
MINDS_API_PROXY_KEY_ENV_VAR: Final[str] = "LATCHKEY_EXTENSION_MINDS_API_KEY"


@click.command()
@click.option(
    "--host",
    default=DEFAULT_DESKTOP_CLIENT_HOST,
    show_default=True,
    help="Host to bind the Imbue Studio bare-origin server to",
)
@click.option(
    "--port",
    default=DEFAULT_DESKTOP_CLIENT_PORT,
    show_default=True,
    help="Port to bind the Imbue Studio bare-origin server to",
)
@click.option(
    "--no-browser",
    is_flag=True,
    default=False,
    help="Do not open the Imbue Studio UI in the system browser",
)
@click.option(
    "--config-file",
    "config_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    envvar="MINDS_CLIENT_CONFIG_PATH",
    help=(
        "Path to the per-env client config TOML. Falls back to the MINDS_CLIENT_CONFIG_PATH "
        "env var, then to the in-repo production config when no other env is active "
        "(MINDS_ROOT_NAME unset or `minds`). Refuses to start when MINDS_ROOT_NAME names "
        "another env and neither is set. Bundled Electron builds pass this flag explicitly "
        "from MINDS_CLIENT_CONFIG_BUNDLE."
    ),
)
@click.option(
    "--profile",
    "profile_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    envvar=PROFILE_FILE_ENV_VAR,
    help=(
        "Record this session as a Perfetto trace at PATH (overwritten): the backend's spans, every warm mngr "
        "process's spans, and the spans the page posts. Falls back to the MINDS_PROFILE_FILE env var, which is "
        "how the Electron shell passes its own --profile. PATH must not be under the logs directory a bug "
        "report uploads. Off when unset."
    ),
)
@click.pass_context
def run(
    ctx: click.Context,
    host: str,
    port: int,
    no_browser: bool,
    config_file: Path | None,
    profile_path: Path | None,
) -> None:
    """Run the Imbue Studio bare-origin server with `mngr forward` as a subprocess."""
    configured_host_name_base = read_configured_host_name_base(os.environ)
    try:
        client_config_path = resolve_client_config_path(config_file)
    except EnvConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    root_name = resolve_minds_root_name()
    # The state root, not the legacy ~/.minds: caches and logs are separate roots
    # so macOS can exclude them from Time Machine and reclaim the cache.
    data_directory = minds_dir_for_role(MindsPathRole.STATE, root_name)
    minds_config = MindsConfig(data_dir=data_directory)
    # Read before anything is started, so a value that cannot be read ends the run with nothing to undo.
    local_doorway_setting = resolve_local_doorway_setting(os.environ, minds_config.get_use_local_doorway())
    paths = InstallationPaths(
        data_dir=data_directory,
        log_root=minds_dir_for_role(MindsPathRole.LOGS, root_name),
    )
    # Enabled before anything else runs so the startup's own spans are in the trace too.
    if profile_path is not None:
        _enable_profile_writer(profile_path, paths.log_dir)

    # Initialize Sentry for the Imbue Studio backend process. ``setup_logging`` already ran
    # in the CLI group callback, so the loguru sinks Sentry layers on top of exist.
    #
    # Sentry always initializes, but what it actually sends is gated live by a single per-machine user
    # setting (stored in MindsConfig): ``report_unexpected_errors`` gates automatic error sends and
    # their log/traceback attachments together. It defaults on for new installs, takes the answer to
    # the consent question's checkbox (checked to start; asked in the start flow, or on the consent
    # screen), and can be changed from Settings -> Error reporting. It is read live, so a change
    # takes effect without restarting. Manual bug reports are always sent (with full diagnostics)
    # regardless of ``report_unexpected_errors``.
    #
    # The minds env selects the Sentry DSN and, for production/staging, which S3 attachment bucket:
    # production and staging each get their own, while every other env (dev-*, ci-*) reports to the
    # dev project; development never uploads attachments regardless. A bare `minds run` with nothing
    # exported is production (main.py seeds MINDS_ROOT_NAME before the bootstrap), the same target
    # the Electron launcher and a packaged build export explicitly. The release id (desktop app version)
    # and git sha come from the Electron launcher via env vars, falling back to the in-repo
    # package.json / "unknown" for bare source runs (see imbue.minds.build_info).
    # The anonymous user id (no PII) is persisted per install and attached to every event so Sentry
    # can count the distinct installs affected by each issue. The same value is shared with the
    # ``mngr latchkey forward`` child (below) so both processes count as one install.
    anonymous_user_id = resolve_anonymous_user_id(data_directory)
    # Resolved up front (and reused below for the state container + the ``mngr forward``
    # consumer): the Sentry attachment sweep needs the discovery events dir under it.
    mngr_host_dir = resolve_effective_mngr_host_dir()
    # Built before Sentry setup so the attachment sweep knows the latchkey plugin
    # data dir (the ``mngr latchkey forward`` child's logs live there).
    latchkey = _build_latchkey(data_directory=data_directory)
    setup_sentry(
        environment=resolve_sentry_environment(),
        release_id=resolve_release_id(),
        git_commit_sha=resolve_git_sha(),
        log_folder=paths.log_dir,
        anonymous_user_id=anonymous_user_id,
        is_error_reporting_enabled=minds_config.get_report_unexpected_errors,
        latchkey_plugin_data_dir=latchkey.plugin_data_dir,
        discovery_events_dir=get_discovery_events_dir(MngrConfig(default_host_dir=mngr_host_dir)),
        mngr_cli_events_dir=get_default_cli_events_log_dir(mngr_host_dir),
    )
    client_env_config = load_client_config(client_config_path)
    checkout_root = find_checkout_root()
    doorway_binary = resolve_doorway_binary(os.environ, checkout_root)
    is_local_doorway_enabled = decide_is_local_doorway_enabled(
        local_doorway_setting, client_env_config.is_doorway_on_by_default, doorway_binary
    )
    connector_url_str = str(client_env_config.connector_url).rstrip("/")
    output_format: OutputFormat = ctx.obj.get("output_format", OutputFormat.HUMAN)

    logger.info("Starting `minds run`...")
    logger.info("  Bare-origin: http://{}:{}", host, port)
    logger.info("  MINDS_ROOT_NAME: {}", root_name)
    logger.info("  Data directory: {}", data_directory)
    logger.info("  Config file: {}", client_config_path)
    logger.info("  connector_url: {}", client_env_config.connector_url)
    logger.info("  litellm_proxy_url: {}", client_env_config.litellm_proxy_url)
    if profile_path is not None:
        logger.info("  Profile file: {}", profile_path)

    auth_store = FileAuthStore(data_directory=paths.auth_dir)
    is_electron = os.getenv("MINDS_ELECTRON") == "1"
    notification_dispatcher = NotificationDispatcher(is_electron=is_electron)
    backend_resolver = MngrCliBackendResolver(
        last_good_agents_path=paths.data_dir / "last_good_agent_topology.json",
    )
    try:
        latchkey.initialize()
    except LatchkeyError:
        log_latchkey_bundle_diagnostics(latchkey.latchkey_binary)
        raise

    # The same-machine API socket doubles as this tier's single-instance guard:
    # a second Imbue Studio for the tier is refused here, before anything below
    # (the latchkey forward restart, ``mngr forward``, the consumer threads)
    # could disturb the one already running. The socket itself is bound once
    # the app is ready to serve.
    tier = MindsRoot(root_name).tier
    socket_location = resolve_api_socket_location(state_dir=data_directory, tier=tier)
    try:
        prepare_socket_path(socket_location.path)
    except ApiSocketError as exc:
        raise click.ClickException(str(exc)) from exc
    if socket_location.is_fallback:
        logger.info("The canonical API socket path is too long for this platform; using {}", socket_location.path)

    # No Imbue Studio of this tier is running a sign-in (the guard above), so a sign-in's directory found now
    # was left by a run that ended in the middle of one.
    remove_sign_in_stores_left_behind(latchkey.plugin_data_dir)

    # Mint a fresh central Imbue Studio API key for this process. The same
    # value is handed to the latchkey gateway's ``minds-api-proxy``
    # extension (via the supervisor restart below, so it can inject
    # ``Authorization: Bearer <key>`` on every forwarded request) and
    # to the desktop client's own bearer-auth gates (so they accept
    # the header the proxy just injected). Generated in memory rather
    # than persisted because the supervisor is always restarted on
    # Imbue Studio startup and there is no other cross-process consumer.
    minds_api_key = generate_api_key()

    root_concurrency_group = ConcurrencyGroup(name="minds-run")
    root_concurrency_group.__enter__()

    # Restart this env's mngr docker *state* container before the discovery
    # producer spawns. The quit flow stops it (``stop_active_env_state_container``)
    # so no stray container is left running; but if it's still stopped when
    # discovery polls, the docker provider can't read host records and reports
    # zero hosts -- which blanks the restored windows and the landing page on the
    # first snapshot. Bring it back up first. Best-effort: a no-op without docker,
    # and a start failure must not block startup (discovery then degrades to
    # ProviderUnavailable + retain-last-known rather than a misleading empty).
    try:
        start_active_env_state_container(
            mngr_host_dir=mngr_host_dir,
            parent_concurrency_group=root_concurrency_group,
        )
    except DockerCleanupError as exc:
        logger.warning("Could not start the Docker state container at launch: {}", exc)

    # Spawn the ``mngr latchkey forward`` supervisor as a child of this process.
    # It owns the shared latchkey gateway + per-agent reverse tunnels, and its
    # lifetime is coupled to ours: the shutdown teardown stops it, and it
    # watches our pid so it also exits if we die without one. On every Imbue
    # Studio start a stale owner is replaced (see
    # ``_restart_mngr_latchkey_forward_supervisor``) so the forward always runs
    # the current code with the current env; the reverse tunnels are
    # re-established as discovery re-fires.
    gateway_client = LatchkeyGatewayClient.from_latchkey(latchkey)

    # Read-or-create eagerly so this install always has a real identity from
    # its very first session (a failure aborts startup).
    device_id = get_or_create_device_id(data_directory, mngr_host_dir)

    # What the gateway's ``minds-api-proxy`` extension reads from the environment, whichever
    # process is the gateway's parent.
    minds_api_proxy_env = {
        MINDS_API_PROXY_URL_ENV_VAR: f"http://127.0.0.1:{port}",
        MINDS_API_PROXY_KEY_ENV_VAR: minds_api_key,
    }

    # With the setting on, this process runs the gateway itself, as the doorway,
    # and the forward below is told its port instead of starting ``latchkey gateway``.
    local_doorway: LocalDoorway | None = None
    if is_local_doorway_enabled:
        # The identity the forward gives the gateway it starts itself.
        local_device = DesktopDeviceIdentity(device_id=DesktopDeviceId(str(device_id)), hostname=socket.gethostname())
        local_doorway = LocalDoorway(
            doorway_binary=doorway_binary,
            latchkey=latchkey,
            device=local_device,
            prepare_directory=desktop_gateway_directory_preparer(
                latchkey, local_device.device_id, root_concurrency_group
            ),
            addresses=choose_local_doorway_addresses(latchkey.listen_host, data_directory, tier),
            answer_key_path=resolve_local_doorway_answer_key_path(data_directory),
            # The gateway inside the doorway reads the same two things from its environment that
            # the gateway the forward starts does: where this app's API is, and this computer's
            # device id, which a rule that should hold on this computer only gates on.
            extra_env={**minds_api_proxy_env, **build_device_metadata_env(str(device_id))},
            parent_pid=os.getpid(),
            concurrency_group=root_concurrency_group,
        )
        logger.info(
            "  Local doorway: on (agents {}, signed listener {}, owner side {})",
            local_doorway.addresses.agent_port,
            local_doorway.addresses.signed_port,
            local_doorway.addresses.owner_socket_path,
        )

    doorway_package_directory = resolve_doorway_machine_package_directory(os.environ, checkout_root)
    if client_env_config.is_doorway_on_by_default and doorway_package_directory is None:
        logger.warning(
            "This env creates workspaces on the doorway by default, but this build has no doorway package to "
            "install on a machine, so its creates use the latchkey gateway's package. A start from a checkout "
            "builds it (`pnpm start`), and so does `just doorway-package`."
        )

    # Build the supervisor once and keep the handle: the startup restart runs on
    # the background thread below, and the same instance is held in the app state
    # so the provider-change request handlers can ``bounce()`` it mid-session
    # (mirroring the SIGHUP Imbue Studio already sends its own ``mngr forward`` observe).
    latchkey_forward_supervisor = LatchkeyForwardSupervisor(
        mngr_binary=MNGR_BINARY,
        latchkey_binary=latchkey.latchkey_binary,
        latchkey_directory=latchkey.latchkey_directory,
        # Spawn the supervisor (and its `mngr observe` discovery
        # producer grandchild) from $HOME, like every other laptop-side mngr
        # invocation -- notably the `mngr forward` consumer below. Without this
        # it inherits Imbue Studio's cwd, which in a dev checkout is the monorepo root:
        # its mngr children then load `<repo>/.mngr/settings.toml`, and under
        # the e2e test that trips mngr's pytest config guard so the supervisor
        # never starts. A dead producer means no discovery snapshots, which the
        # discovery-health watchdog escalates to a terminal BLOCKED takeover.
        cwd=Path.home(),
        # What this computer announces itself as to each remote workspace's
        # machine, so a workspace can tell the user's desktops apart.
        device_id=str(device_id),
        # The forward exits on its own when this process is gone, so a crash
        # here never leaves a gateway and its tunnels running headless.
        parent_pid=os.getpid(),
        gateway_port=None if local_doorway is None else local_doorway.addresses.agent_port,
        # The doorway's signed listener reaches each workspace this computer serves through a second
        # tunnel beside the gateway's.
        signed_listener_port=None if local_doorway is None else local_doorway.addresses.signed_port,
        # Named whether or not this computer runs the doorway: a machine runs
        # whichever generation it was created for.
        doorway_package_directory=doorway_package_directory,
        # The channel is the one this install is on as the app starts: a machine follows it from the
        # install on, and a switch made later reaches a forward once the app has been started again.
        doorway_source=doorway_source_for_machines(
            client_env_config.doorway_repository,
            read_release_channel(
                data_directory, is_update_feed_configured=client_env_config.update_feed_base_url is not None
            ),
        ),
        extra_env={
            **minds_api_proxy_env,
            # A host's permissions file is shared with the user's other computers, so a rule
            # that should hold on this one only has to be able to gate on its device id.
            **build_device_metadata_env(str(device_id)),
            # Publish the daemon's (mostly static) Sentry infrastructure config + the path of the
            # live consent file, while reading only its own MNGR_LATCHKEY_* vars. The toggleable
            # consent lives in the file (written just below and on every change), not in the env,
            # so a grant/revoke reaches the running daemon live.
            **resolve_latchkey_forward_sentry_env(
                consent_file_path=latchkey_forward_sentry_consent_path(data_directory),
                anonymous_user_id=anonymous_user_id,
            ),
        },
    )

    # Seed the daemon's live consent file from Imbue Studio's current consent before it is (re)spawned, so the
    # daemon's gates have a value to read immediately. It is rewritten whenever the user toggles
    # consent (see the error-reporting endpoints), which is what propagates a change to the daemon.
    write_latchkey_forward_sentry_consent(
        latchkey_forward_sentry_consent_path(data_directory),
        is_error_reporting_enabled=minds_config.get_report_unexpected_errors(),
    )

    # Watch our *grandparent* (typically Electron) rather than our immediate
    # parent (the ``uv run`` wrapper, which doesn't propagate Electron's
    # death). When Electron crashes or is killed without running its
    # ``child.on('exit')`` cleanup, this watcher SIGTERMs us so the
    # ``mngr forward`` plugin and its observe / event grandchildren can in
    # turn exit cleanly. Without it, a crashed Electron leaves the entire
    # orphan tree running across restarts.
    start_grandparent_death_watcher(root_concurrency_group)

    # Sleep detector: a ~1s heartbeat whose wall-clock gaps mark the windows in
    # which this process was not running. Started this early because it can only
    # account for sleep that happens after its first tick, and everything that
    # reasons over elapsed time (the stuck-threshold failure run, the discovery
    # staleness baseline) is downstream of it.
    sleep_tracker = SleepTracker()
    start_sleep_heartbeat_loop(sleep_tracker, root_concurrency_group)

    # A read of a Full Disk Access protected file, whose refusal is what puts
    # Imbue Studio on the System Settings list a user grants that permission
    # from (see full_disk_access_probe.py). Nothing waits for it.
    start_full_disk_access_probe(root_concurrency_group, host_platform_from_system(platform.system()))

    # Connectivity detector: answers whether this device can reach anything, and
    # whether the network it is on passes SSH at all. Probed only when a decision
    # depends on it, and repeatedly only while a bad answer is outstanding. A wake
    # invalidates whatever it last found -- the laptop may be somewhere else now.
    connectivity_detector = ConnectivityDetector(
        # Measured against the endpoints Imbue Studio itself dials rather than port 22:
        # an imbue_cloud machine's host answers on a box-forwarded port in the
        # 22000-32000 range, so :22 says nothing about whether this device can
        # reach it.
        workspace_ssh_endpoints_fn=WorkspaceSshEndpointSource(backend_resolver=backend_resolver),
        # So a probe in flight at quit stops opening connections instead of
        # holding the group's drain for a round of timeouts -- which on a dead
        # network, where a round was measured at 9.25s, is most of the time.
        shutdown_event=root_concurrency_group.shutdown_event,
        # And so each of the probe's rounds asks its endpoints at once rather
        # than one after another, which is what made a round the sum of every
        # budget instead of the slowest single endpoint.
        concurrency_group=root_concurrency_group,
    )
    sleep_tracker.add_on_wake_callback(connectivity_detector.invalidate_after_wake)
    # The earliest evidence a cold start on a dead network produces: discovery's
    # first poll of a remote provider fails, long before the user clicks into a
    # machine and gives the STUCK edge something to gate.
    backend_resolver.add_on_change_callback(
        ProviderErrorConnectivityTrigger(
            backend_resolver=backend_resolver,
            connectivity_detector=connectivity_detector,
            concurrency_group=root_concurrency_group,
        )
    )
    root_concurrency_group.start_new_thread(
        target=connectivity_detector.run_background_loop,
        args=(root_concurrency_group,),
        name="connectivity-detector",
        daemon=True,
        # Best-effort: a detector failure must never tear down the app. The loop
        # fences its own probe, because unchecked is not the same as harmless
        # here -- this thread is the only thing that can observe the network
        # coming back, so losing it while a bad reading is outstanding would
        # strand every owed start rather than fall back to dispatching.
        is_checked=False,
    )

    # Run ``mngr message`` (and other ``mngr`` CLI calls) in a pre-warmed,
    # single-use ``mngr`` process instead of spawning (and importing) a fresh
    # interpreter each time, so UI actions like Approve/Deny don't pay the
    # multi-second interpreter+import startup cost. ``initialize`` adopts the
    # app's root concurrency group (which owns every warm process's lifetime)
    # and is non-blocking: it spawns the first warm process (which pays the
    # import cost) on a background thread, off the request path. It must run
    # before any ``call``, so it happens here at startup.
    mngr_caller = get_default_mngr_caller()
    mngr_caller.initialize(root_concurrency_group)
    mngr_message_sender = MngrMessageSender(mngr_caller=mngr_caller, concurrency_group=root_concurrency_group)
    # Its own group, which the teardown shuts down before anything else, so a
    # connect to a machine still in flight at quit gives up at once.
    machine_access_concurrency_group = root_concurrency_group.make_concurrency_group(name="machine-access")
    machine_access_concurrency_group.__enter__()
    machine_operator = MachineOperator(
        access=MachineAccess(
            latchkey=latchkey,
            device_id=device_id,
            concurrency_group=machine_access_concurrency_group,
            # The resolver itself, not a lookup through the app state: machine
            # operations also run on background threads (an auto-registration
            # push), where ``get_state()``'s ``current_app`` is unbound.
            backend_resolver=backend_resolver,
        ),
        local_owner_socket_path=None if local_doorway is None else local_doorway.addresses.owner_socket_path,
        mngr_host_dir=mngr_host_dir,
    )
    # Loading the provider set imports every installed provider plugin, which is
    # seconds of work; started here so the first Permissions tab open finds it
    # done rather than paying for it under a spinner.
    machine_operator.access.warm()
    services_catalog = ServicesCatalog(latchkey_directory=latchkey.latchkey_directory, is_including_every_machine=True)
    latchkey_access = LatchkeyAccess(
        data_dir=data_directory,
        latchkey=latchkey,
        services_catalog=services_catalog,
        gateway_client=gateway_client,
        mngr_message_sender=mngr_message_sender,
        fetch_well_known_json=fetch_well_known_json,
    )
    push_permissions_to_machine = machine_operator.push_permissions
    file_sharing_handler = FileSharingGrantHandler(
        data_dir=data_directory,
        gateway_client=gateway_client,
        latchkey=latchkey,
        mngr_message_sender=mngr_message_sender,
        push_permissions_to_machine=push_permissions_to_machine,
    )
    workspace_permission_handler = WorkspacePermissionGrantHandler(
        data_dir=data_directory,
        latchkey=latchkey,
        gateway_client=gateway_client,
        mngr_message_sender=mngr_message_sender,
        push_permissions_to_machine=push_permissions_to_machine,
    )
    accounts_permission_handler = AccountsPermissionGrantHandler(
        data_dir=data_directory,
        latchkey=latchkey,
        gateway_client=gateway_client,
        mngr_message_sender=mngr_message_sender,
        push_permissions_to_machine=push_permissions_to_machine,
    )
    remote_execution_handler = RemoteExecutionGrantHandler(
        data_dir=data_directory,
        gateway_client=gateway_client,
        mngr_message_sender=mngr_message_sender,
        push_permissions_to_machine=push_permissions_to_machine,
    )
    imbue_cloud_cli = ImbueCloudCli(
        mngr_caller=mngr_caller,
        connector_url=client_env_config.connector_url,
        accounts_base_url=client_env_config.accounts_base_url,
    )
    connection_store = ConnectionStore(
        paths=paths,
        cli=imbue_cloud_cli,
        device_label=read_device_label(),
    )
    # Before anything reads the replicas: a registration the previous process
    # died inside would otherwise be materialized and offered, never synced.
    connection_store.discard_unregistered_connections()
    account_settings_store = AccountSettingsStore(data_dir=paths.data_dir, cli=imbue_cloud_cli)
    # What is shared with each account (specs/shared-with-me): the listing cache
    # the sync pass refreshes, and the account documents holding verdicts and
    # pasted links. Its change callback is bound once the channel publisher exists.
    shared_with_me_store = SharedWithMeStore(
        data_dir=paths.data_dir,
        cli=imbue_cloud_cli,
        documents=SharedWithMeDocumentStore(data_dir=paths.data_dir, cli=imbue_cloud_cli),
    )
    # CLEANUP: remove this call (with settings/migration.py and its MindsConfig
    # helpers) once every supported install has started a phase-3A build.
    # Before anything resolves a setting: the moved config.toml values become
    # the device record and a seed per signed-in account (read from the
    # plugin's on-disk index, not the session store, which would wait on the
    # warm mngr process this early in startup).
    # An unreadable index (None) defers the migration to the next start.
    indexed_accounts = read_signed_in_accounts_from_index_or_none(MindsRoot(root_name))
    migrate_account_keyed_settings(
        minds_config,
        account_settings_store,
        None if indexed_accounts is None else [account.user_id for account in indexed_accounts],
    )
    workspace_facts_cache = WorkspaceFactsCache(records_dir=paths.data_dir / "workspace_facts_cache")
    # CLEANUP: remove this call (with workspace_facts_migration.py and its MindsConfig
    # helpers) once every supported install has started a phase-3B build. Before anything
    # reads a per-workspace fact: the pre-3B stores become dirty cache records, written into
    # each workspace the next time it runs.
    migrate_per_workspace_facts(minds_config, workspace_facts_cache, paths)
    workspace_record_store = WorkspaceRecordStore(
        paths=paths,
        mngr_host_dir=mngr_host_dir,
        cli=imbue_cloud_cli,
        device_id=device_id,
        device_label=read_device_label(),
        connection_store=connection_store,
        discovered_provider_kind_of=lambda agent_id: _discovered_provider_kind_of_workspace(
            backend_resolver, agent_id
        ),
    )
    connection_store.check_account_key = workspace_record_store.reconcile_key_bundle
    connection_store.is_master_password_removal_unconfirmed = (
        workspace_record_store.is_master_password_removal_unconfirmed
    )
    session_store = MultiAccountSessionStore(
        data_dir=data_directory,
        cli=imbue_cloud_cli,
        record_store=workspace_record_store,
        # Lets the identity cache detect out-of-band `mngr imbue_cloud auth
        # signin`/`signout` runs (a terminal under this host dir) by
        # fingerprinting the plugin's on-disk sessions directory.
        mngr_host_dir=mngr_host_dir,
    )
    # The single writer of the account and connection provider blocks. Every
    # write that changes the settings file bounces the observe child, since a
    # running ``mngr observe`` read the provider set once at launch. The
    # envelope consumer is created further down, once the forward subprocess
    # exists, so the removal hook reaches it through this holder.
    forward_consumer_holder: list[EnvelopeStreamConsumer] = []
    provider_materializer = ProviderSettingsMaterializer(
        root_name=root_name,
        connection_store=connection_store,
        connector_url=connector_url_str,
        list_accounts=lambda: list_signed_in_accounts_from_session_store(session_store),
        on_settings_changed=lambda: bounce_latchkey_forward_supervisor(latchkey_forward_supervisor),
        on_provider_instances_removed=lambda names: _forget_provider_instances(
            names, backend_resolver, forward_consumer_holder
        ),
    )
    # Materialize once, synchronously, from the plugin's session index and
    # the local replicas (no network: a pull happens later in the sync pass),
    # before anything below spawns a discovery observer: observers read the
    # provider set at launch, so writing it first avoids a startup bounce.
    # The index file is read directly rather than through the session store
    # because that would wait for the warm mngr process's import before the
    # forward could even be spawned.
    provider_materializer.materialize_without_bounce(
        lambda: read_signed_in_accounts_from_index_or_none(MindsRoot(root_name))
    )
    # The persisted last-good topology may still attribute hosts to providers
    # this device no longer polls (a block removed by an older build, an app
    # killed between the settings write and the forget, a suppressed default):
    # no snapshot will ever prune them, so they are dropped here, before the
    # observer below can replay their last snapshot.
    backend_resolver.forget_providers(
        {
            name
            for name in backend_resolver.list_last_good_provider_names()
            if not is_provider_polled_here(MindsRoot(root_name), name)
        }
    )

    # Background thread: supervisor restart must complete before the
    # gateway-client pre-warm reads the on-disk forward record, or it
    # caches the previous supervisor's stale port for the rest of the
    # process lifetime. Started only now, after the materializer, because
    # the observe producer it spawns reads the provider set once at startup.
    root_concurrency_group.start_new_thread(
        _restart_supervisor_then_prewarm_gateway_client,
        args=(latchkey_forward_supervisor, gateway_client, local_doorway),
        name="mngr-latchkey-supervisor-and-gateway-init",
    )

    backup_reaper = BackupReaperManager(
        paths=paths,
        record_store=workspace_record_store,
        imbue_cloud_cli=imbue_cloud_cli,
        connector_url=str(client_env_config.connector_url),
        concurrency_group=root_concurrency_group,
    )
    # The X-Imbue-Identity contract the proxy stamps on the owner's local
    # requests rides the proxy's generic request-headers file; the publisher
    # rewrites it as shares change (from every sync pass, and immediately on a
    # local enable/disable). Written before the proxy starts so the owner flag
    # is stamped from the first request.
    remove_legacy_forward_identity_file(data_directory)
    forward_headers_file = ForwardHeadersFile(path=data_directory / FORWARD_HEADERS_FILENAME)
    forward_identity = ForwardIdentityPublisher(
        session_store=session_store,
        headers_file=forward_headers_file,
        # Bound lazily: the scheduler is built further down, once the agent creator
        # it needs exists, and holds this publisher.
        on_shared_workspaces_changed=lambda: sync_scheduler.kick(),
    )
    forward_identity.rebuild()
    # A workspace's record names the key the doorway that serves it signs its answers with. This computer's
    # doorway's is asked for at each write, bound only now because the publisher of what is shared exists;
    # a machine's doorway's is written as that doorway reports it.
    workspace_record_store.local_doorway_answer_key_for = lambda agent_id: _local_doorway_answer_key_for_workspace(
        machine_operator, local_doorway, forward_identity, agent_id
    )
    machine_operator.record_machine_answer_key = session_store.set_reported_doorway_answer_key_in_record
    # The one answer to "what permission requests are pending?": gateway-backed
    # reads plus the verdict index seeded from the response event log, and what
    # each machine that keeps its own requests was last read to hold.
    own_pending_requests = GatewayPendingRequests.load(gateway_client=gateway_client, data_dir=data_directory)
    machine_held_requests = MachineHeldRequests()
    pending_requests = MachineAwarePendingRequests(
        own_queue=own_pending_requests,
        held_requests=machine_held_requests,
        plugin_data_dir=latchkey.plugin_data_dir,
        device_id=str(device_id),
    )

    # Spawn the plugin and attach the envelope consumer that feeds the
    # surviving resolver from the plugin's stdout stream. We no longer
    # ask the plugin to set up a per-agent reverse SSH tunnel for the
    # Imbue Studio API: agents reach it through the latchkey gateway's bundled
    # ``minds-api-proxy`` extension instead, so no ``--reverse`` specs
    # are needed here.
    # `mngr forward` and every other laptop-side mngr invocation (including the
    # bundled mngr CLI when run from a Terminal under this MNGR_HOST_DIR) starts
    # with cwd=$HOME, so the DEFAULT_WORKSPACE_TEMPLATE workspace's `[agent_types.X]` blocks in
    # `/home/user/workspace/.mngr/settings.toml` inside the workspace container are invisible to
    # them. Seed the mappings into user-scope settings.toml here so subsequent mngr
    # subprocesses resolve `type=chat` / `main` / `worker` -> ClaudeAgent without depending on cwd.
    seed_laptop_agent_types_for_minds(mngr_host_dir)
    identity_cache = IdentityCache(path=data_directory / IDENTITY_CACHE_FILENAME)
    forward_config = ForwardSubprocessConfig(
        mngr_host_dir=mngr_host_dir,
        # The chrome page embeds workspace origins in an iframe, so the proxy's
        # frame-ancestors policy must allow the Imbue Studio origin. Both loopback
        # spellings are listed: Electron navigates by 127.0.0.1 while the
        # printed browser login URL uses localhost.
        embedder_origins=(f"http://localhost:{port}", f"http://127.0.0.1:{port}"),
        request_headers_file=forward_headers_file.path,
    )
    consumer, preauth_cookie, browser_bridge_token = start_mngr_forward(
        config=forward_config,
        resolver=backend_resolver,
        # So a provider poll that straddled a sleep is not consumed as the
        # provider's last word: its error says the laptop went away, not the
        # backend.
        sleep_tracker=sleep_tracker,
        # A removed connection's (or signed-out account's, or a suppressed
        # default's) last snapshot stays in the events-file replay window; its
        # hosts must not come back here.
        is_provider_polled_here=lambda name: is_provider_polled_here(MindsRoot(root_name), name),
    )
    forward_consumer_holder.append(consumer)

    # App-global discovery-pipeline health watchdog. Detects a stalled pipeline
    # (a producer stall via the resolver's snapshot-freshness age; a consumer
    # death via the lifecycle watcher) and self-heals by re-kicking the producer
    # (supervisor bounce -> restart) before surfacing a terminal app-global
    # BLOCKED screen. The consumer-death callback is wired before
    # ``consumer.start()`` so an early exit is caught.
    discovery_health_watchdog = DiscoveryHealthWatchdog(
        remediator=SupervisorProducerRemediator(supervisor=latchkey_forward_supervisor),
    )
    consumer.add_on_unexpected_exit_callback(lambda _exit_code: discovery_health_watchdog.record_consumer_death())

    # System-interface health tracker: feeds on backend failures observed by
    # the plugin (registered as a callback below) and on the readiness-probe
    # success that ``_wait_for_workspace_ready`` reports through AgentCreator.
    # Constructed here (instead of inside create_desktop_client) so it can
    # be threaded into both AgentCreator (for record_probe_success) and the
    # consumer's failure callback (registered before consumer.start() below;
    # otherwise early failures would dispatch against an empty list).
    # The sleep tracker is threaded in so a probe-failure run that straddles a
    # laptop sleep restarts from the wake instead of convicting a workspace of
    # seconds during which no probe ran at all.
    system_interface_health_tracker = SystemInterfaceHealthTracker(sleep_tracker=sleep_tracker)
    sleep_tracker.add_on_wake_callback(system_interface_health_tracker.invalidate_recovery_progress_after_wake)

    # The plugin reports every backend failure it observes; Imbue Studio decides which
    # ones count. Only envelopes carrying no status code, or an infrastructure
    # 5xx, enroll a suspect -- application errors (and UNRESOLVED, a routeless
    # warm-up) are left alone. STALLED enrolls despite not reporting a failed
    # request at all: a wedged backend and a slow one look identical until the
    # probe adjudicates. The connection-class ones additionally record which
    # cause the plugin classified, which is what the recovery surfaces read to
    # avoid blaming the workspace for a failure on this device's side.
    consumer.add_on_system_interface_backend_failure_callback(
        BackendFailureRecorder(tracker=system_interface_health_tracker)
    )
    consumer.add_on_system_interface_backend_answered_callback(
        lambda agent_id, _status_code: system_interface_health_tracker.record_forwarded_answer(agent_id)
    )

    # All callbacks registered -- now safe to start the envelope reader
    # threads. Doing this earlier (e.g. inside ``start_mngr_forward``)
    # would open a race window where envelopes arriving before the
    # callbacks were registered would be dispatched against an empty
    # callback list and silently dropped.
    consumer.start(root_concurrency_group)

    # Block until the plugin reports the port it bound. The plugin owns its
    # port: it picks one (its default, or an OS-assigned fallback when the
    # default is taken) and reports it via a ``listening`` envelope.
    # Everything below that needs the port (AgentCreator, the desktop app,
    # the health probe, the Electron ``mngr_forward_started`` event) is
    # built only after this returns.
    mngr_forward_port = consumer.wait_for_listening(timeout=_MNGR_FORWARD_LISTEN_TIMEOUT_SECONDS)
    if mngr_forward_port is None:
        consumer.terminate()
        raise click.ClickException(
            "`mngr forward` did not report a listening port (it exited first, or did not report one within "
            f"{_MNGR_FORWARD_LISTEN_TIMEOUT_SECONDS:.0f}s); the plugin likely failed to start. "
            "Check the logs above for its exit code or stderr and retry."
        )
    logger.info("  mngr forward: https://127.0.0.1:{}", mngr_forward_port)

    # AgentCreator is constructed *after* ``start_mngr_forward`` so the
    # readiness probe can use the same preauth cookie the plugin accepts and
    # Electron pre-sets, and after ``wait_for_listening`` so it has the
    # plugin's actual bound port.
    # A background worker keeps the current release's verified image present so a later
    # Lima create can boot it instead of building the toolchain in-VM. Only active when
    # this env configures an image source and the kill switch is unset.
    lima_image_source = make_lima_image_source(client_env_config)
    lima_image_gate: LimaImageCreateGate | None = None
    if lima_image_source is not None and not is_lima_image_cache_disabled(os.environ):
        lima_image_prefetcher = make_lima_image_prefetcher(
            source=lima_image_source,
            current_release_tag=FALLBACK_BRANCH,
            data_dir=paths.data_dir,
            concurrency_group=root_concurrency_group,
        )
        root_concurrency_group.start_new_thread(
            target=lima_image_prefetcher.run_background_loop,
            args=(root_concurrency_group,),
            name="lima-image-prefetch",
            # Best-effort: a prefetch failure must never tear down the desktop app
            # (gated creates fall back / surface a retryable error on their own).
            is_checked=False,
        )
        # A create may pin the release tag's commit rather than name the tag (CI does,
        # for reproducibility). Resolve it once so those creates still take the fast path.
        current_release_commit = resolve_release_tag_commit(
            repo_url=DEFAULT_WORKSPACE_TEMPLATE_GIT_URL,
            release_tag=FALLBACK_BRANCH,
            concurrency_group=root_concurrency_group,
        )
        if current_release_commit is None:
            logger.warning(
                "Could not resolve {} in {}; SHA-pinned creates will build in-VM",
                FALLBACK_BRANCH,
                DEFAULT_WORKSPACE_TEMPLATE_GIT_URL,
            )
        lima_image_gate = LimaImageCreateGate(
            prefetcher=lima_image_prefetcher,
            current_release_tag=FALLBACK_BRANCH,
            current_release_commit=current_release_commit,
            default_repo_url=DEFAULT_WORKSPACE_TEMPLATE_GIT_URL,
            is_dev_loop=is_local_workspace_defaults_opt_in(),
        )
        logger.info("  lima image prefetch: started ({})", FALLBACK_BRANCH)

    # A background prefetch keeps a clone of the pinned release in the cache root, so a
    # create of the default workspace copies it locally instead of cloning from GitHub.
    workspace_template_cache = make_workspace_template_cache(
        repo_url=DEFAULT_WORKSPACE_TEMPLATE_GIT_URL,
        pinned_ref=FALLBACK_BRANCH,
        cache_dir=minds_dir_for_role(MindsPathRole.CACHE, root_name) / TEMPLATE_CACHE_DIRNAME,
        concurrency_group=root_concurrency_group,
    )
    if workspace_template_cache is not None:
        workspace_template_cache.start_prefetch()
        logger.info("  workspace template prefetch: started ({})", FALLBACK_BRANCH)

    # Pending-create-attempt records: written before each ``mngr create`` spawns and
    # deleted only once discovery confirms the workspace, so a quit/crash
    # mid-create can no longer orphan a Lima/Docker VM silently. The sweep
    # callback (registered once the creator exists) performs that
    # discovery-confirmed deletion; the startup reconciler (started below)
    # repairs whatever a previous session left.
    pending_create_attempt_store = PendingCreateAttemptStore(records_dir=paths.data_dir / "pending_create_attempts")

    # The proxy signs its TLS leaves with the local CA it keeps under this host
    # dir, which is the one it was spawned with; every probe of it pins that CA.
    forward_ca_cert_path = local_ca_cert_path(mngr_host_dir)
    workspace_service_route = make_workspace_service_forward_route(
        mngr_forward_port, preauth_cookie, forward_ca_cert_path
    )
    # One client for every caller of a workspace's own routes, so they share what each workspace says it serves.
    workspace_routes_client = WorkspaceRoutesClient(route=workspace_service_route)
    # Materializes the workspace profile snapshot (spec section 8) into a workspace on a template
    # from before the workspace routes, which the front end writes it through otherwise: on create
    # (below, where the creator finishes a workspace whose template ignored its initial data, with
    # the device's zone for the once-at-create timezone file), on each sync pass (the scheduler
    # below), and on association change (the PATCH route marks the hash stale and kicks the scheduler).
    workspace_profile_writer = WorkspaceProfileWriter(
        mngr_caller=mngr_caller,
        workspace_routes=workspace_routes_client,
        backend_resolver=backend_resolver,
        session_store=session_store,
        settings_store=account_settings_store,
        device_id=str(device_id),
        hashes_dir=paths.data_dir / "workspace_profile_hashes",
    )

    agent_creator = AgentCreator(
        paths=paths,
        workspace_routes=workspace_routes_client,
        server_port=port,
        imbue_cloud_cli=imbue_cloud_cli,
        latchkey=latchkey,
        root_concurrency_group=root_concurrency_group,
        mngr_forward_port=mngr_forward_port,
        mngr_forward_preauth_cookie=preauth_cookie,
        mngr_forward_ca_cert_path=forward_ca_cert_path,
        system_interface_health_tracker=system_interface_health_tracker,
        lima_image_gate=lima_image_gate,
        template_clone_cache=workspace_template_cache,
        pending_create_attempt_store=pending_create_attempt_store,
        # CreateAttempt-row changes (a create starting, finishing, or failing) wake
        # the chrome SSE through the resolver's change callbacks so the
        # workspace list re-renders its creating/interrupted/failed rows
        # without waiting for a discovery tick.
        on_create_attempts_changed=backend_resolver.notify_change,
        app_installer=lambda workspace_agent_id, app_source: _install_app_for_create_attempt(
            mngr_caller, backend_resolver, workspace_agent_id, app_source
        ),
        backup_quota_evictor_factory=lambda account_email: _resolve_backup_quota_evictor(
            session_store, workspace_record_store, paths, imbue_cloud_cli, account_email
        ),
        # CLEANUP: remove the two below, with the creator's fields they fill, once SECURITY_FLOOR_VERSION
        # reaches the first template release in which a workspace applies its own initial data. Each is used
        # only for a new workspace whose template ignored the initial data it was handed, as is
        # ``report_backup_setup_failure``, which ``app.py`` binds.
        write_profile_of_older_template=lambda agent_id: _write_profile_of_older_template(
            workspace_profile_writer, agent_id
        ),
        note_backup_credentials_set=lambda agent_id: session_store.set_backup_credentials_in_record(str(agent_id)),
    )
    backend_resolver.add_on_change_callback(
        PendingCreateAttemptDiscoverySweep(
            store=pending_create_attempt_store,
            backend_resolver=backend_resolver,
            live_create_attempt_ids=agent_creator.live_in_flight_create_attempt_ids,
        )
    )

    # The sync loop holds the agent creator (a create in flight defers an
    # account's retirement), so it is built once the creator exists; its first
    # pass waits for discovery, which the forward spawned above is still warming.
    sync_scheduler = WorkspaceSyncScheduler(
        record_store=workspace_record_store,
        session_store=session_store,
        resolver=backend_resolver,
        forward_identity=forward_identity,
        on_shares_retired_elsewhere=lambda no_longer_shared: _clear_shares_retired_elsewhere(
            no_longer_shared, imbue_cloud_cli, session_store, backend_resolver, workspace_routes_client
        ),
        # Newly-materialized SSH material (a cloud workspace unlocked/synced
        # from another install) and a refreshed account session are picked up
        # lazily by discovery; bouncing the observe child makes the workspace
        # reachable (or the account's error clear) now instead of on the next
        # poll.
        on_discovery_bounce_needed=lambda: bounce_latchkey_forward_supervisor(latchkey_forward_supervisor),
        backup_reaper=backup_reaper,
        connection_store=connection_store,
        settings_store=account_settings_store,
        shared_with_me_store=shared_with_me_store,
        machine_operator=machine_operator,
        workspace_profile_writer=workspace_profile_writer,
        flush_workspace_fact_writes=lambda: flush_pending_backup_verification_writes(
            workspace_facts_cache,
            mngr_caller=mngr_caller,
            backend_resolver=backend_resolver,
            workspace_routes=workspace_routes_client,
        ),
        provider_materializer=provider_materializer,
        imbue_cloud_cli=imbue_cloud_cli,
        agent_creator=agent_creator,
        # A session the connector refuses to refresh is signed out locally: the
        # plugin drops its tokens and the materializer removes the account's
        # providers, so discovery stops erroring on it every poll. The wake
        # goes through the resolver because the UI publisher does not exist
        # yet; create_desktop_client subscribes it to the resolver's changes.
        on_account_session_dead=lambda user_id: sign_out_dead_account(
            user_id,
            imbue_cloud_cli,
            session_store,
            connection_store,
            provider_materializer,
            backend_resolver.notify_change,
        ),
    )
    sync_scheduler.start(root_concurrency_group)
    # One-shot startup reconcile for orphaned Lima/Docker hosts: adopts
    # finished-but-unassociated workspaces, destroys stale half-built hosts
    # past the grace window, and gc's stale FAILED/DESTROYED host records.
    # Runs on a background thread once discovery is available; is_checked=False
    # so a reconcile failure degrades to log warnings instead of tearing down
    # the app.
    startup_host_reconciler = StartupHostReconciler(
        backend_resolver=backend_resolver,
        agent_creator=agent_creator,
        pending_create_attempt_store=pending_create_attempt_store,
        session_store=session_store,
        mngr_binary=MNGR_BINARY,
        mngr_host_dir=mngr_host_dir,
        concurrency_group=root_concurrency_group,
    )
    root_concurrency_group.start_new_thread(
        target=startup_host_reconciler.run_once_after_discovery,
        name="startup-host-reconcile",
        is_checked=False,
    )

    # Each create attempt clones its source into a private temp dir and removes
    # it in a ``finally`` -- which a force-quit or crash skips, since the create
    # worker is a daemon thread. Reclaim the day-old leftovers. Backgrounded
    # because rmtree of a ~240MB clone is not instant, and is_checked=False so a
    # failed sweep never tears down the app over disk hygiene.
    root_concurrency_group.start_new_thread(
        target=lambda: sweep_orphaned_scratch_clones(Path(tempfile.gettempdir())),
        name="startup-scratch-clone-sweep",
        is_checked=False,
    )
    # The same exit leaves the copies of a create's initial data behind, which can hold the credentials of the
    # user's own backup storage.
    root_concurrency_group.start_new_thread(
        target=lambda: sweep_orphaned_initial_data_copies(Path(tempfile.gettempdir())),
        name="startup-initial-data-sweep",
        is_checked=False,
    )

    # Every newly-discovered agent on a host Imbue Studio manages gets
    # its id appended to the host's ``latchkey_permissions.json``
    # allowed-agent list, and a remote host's machine is handed the result,
    # pinned again on the policy read back from that machine first.
    LatchkeyAutoRegister(
        backend_resolver=backend_resolver,
        latchkey=latchkey,
        refresh_permissions_from_machine=machine_operator.refresh,
        push_permissions_to_machine=push_permissions_to_machine,
        concurrency_group=root_concurrency_group,
    ).start()

    # Emit the started event so Electron can pre-set the cookie and pin the
    # proxy's CA before the first navigation. ``minds run`` itself does not
    # open the browser at the agent subdomain -- it opens the Imbue Studio
    # bare-origin URL.
    emit_event(
        "mngr_forward_started",
        {
            "preauth_cookie": preauth_cookie,
            "mngr_forward_port": mngr_forward_port,
            "ca_cert_path": str(forward_ca_cert_path),
            "accounts_origin": client_env_config.accounts_origin_url(),
        },
        output_format,
    )

    minds_login_url, session_preauth_cookie = _announce_bare_origin_sign_in(
        auth_store=auth_store,
        port=port,
        is_electron=is_electron,
        output_format=output_format,
    )

    # This computer's resource warnings; the reading thread starts with the server runtime.
    device_resource_monitor = DeviceResourceMonitor(
        reader=PsutilDeviceResourceReader(disk_path=paths.data_dir),
        settings_store=DeviceResourceSettingsStore(data_dir=paths.data_dir),
    )

    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=backend_resolver,
        http_client=None,
        agent_creator=agent_creator,
        imbue_cloud_cli=imbue_cloud_cli,
        notification_dispatcher=notification_dispatcher,
        paths=paths,
        configured_host_name_base=configured_host_name_base,
        workspace_service_route=workspace_service_route,
        workspace_routes_client=workspace_routes_client,
        envelope_stream_consumer=consumer,
        session_store=session_store,
        minds_config=minds_config,
        client_env_config=client_env_config,
        pending_requests=pending_requests,
        request_event_handlers=(
            file_sharing_handler,
            workspace_permission_handler,
            accounts_permission_handler,
            remote_execution_handler,
        ),
        latchkey_access=latchkey_access,
        server_port=port,
        mngr_forward_port=mngr_forward_port,
        mngr_forward_preauth_cookie=preauth_cookie,
        mngr_forward_browser_bridge_token=browser_bridge_token,
        output_format=output_format,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=system_interface_health_tracker,
        mngr_binary=MNGR_BINARY,
        mngr_host_dir=mngr_host_dir,
        minds_api_key=minds_api_key,
        session_preauth_cookie=session_preauth_cookie,
        latchkey_forward_supervisor=latchkey_forward_supervisor,
        local_doorway=local_doorway,
        is_doorway_missing_from_build=is_doorway_missing_from_build(
            local_doorway_setting,
            client_env_config.is_doorway_on_by_default,
            is_program_present=is_doorway_program_present(doorway_binary),
            is_machine_installer_present=doorway_package_directory is not None,
        ),
        machine_operator=machine_operator,
        discovery_health_watchdog=discovery_health_watchdog,
        mngr_caller=mngr_caller,
        connectivity_detector=connectivity_detector,
        sleep_tracker=sleep_tracker,
        sync_scheduler=sync_scheduler,
        device_id=str(device_id),
        identity_cache=identity_cache,
        forward_identity=forward_identity,
        # The Screen's relay credentials: minted from the connector with the owning account's
        # session, never handed into a workspace (specs/turn-relay/spec.md section 6).
        turn_credential_broker=TurnCredentialBroker(
            client=ConnectorTurnCredentialClient(
                connector_url=client_env_config.connector_url,
                mngr_host_dir=mngr_host_dir,
                imbue_cloud_cli=imbue_cloud_cli,
            )
        ),
        connection_store=connection_store,
        provider_materializer=provider_materializer,
        account_settings_store=account_settings_store,
        workspace_facts_cache=workspace_facts_cache,
        workspace_profile_writer=workspace_profile_writer,
        shared_with_me_store=shared_with_me_store,
        device_resource_monitor=device_resource_monitor,
    )

    # A settings pull that landed another device's change applies it like a
    # local edit; bound only now because the surfaces it touches (the update
    # detector, the channel publisher) live on the app built above.
    sync_scheduler.on_account_settings_changed = lambda: apply_account_settings_change_side_effects(app)
    # The slot a colour pick writes under lives on the app's state, so the pass
    # that makes labels follow their records is bound once that exists.
    sync_scheduler.write_records_to_labels = lambda user_ids: write_records_to_labels(
        workspace_record_store,
        user_ids,
        mngr_caller=mngr_caller,
        backend_resolver=backend_resolver,
        color_writes=get_state(app).workspace_color_writes,
        workspace_routes=workspace_routes_client,
    )

    # Background loop driving the discovery-pipeline watchdog: polls snapshot
    # freshness, runs the producer bounce -> restart remediations on a stall, and
    # transitions the app-global state. Started here (not inside
    # create_desktop_client) so test factories can skip the background thread.
    start_discovery_health_watchdog_loop(
        watchdog=discovery_health_watchdog,
        backend_resolver=backend_resolver,
        root_concurrency_group=root_concurrency_group,
        sleep_tracker=sleep_tracker,
    )

    # Background probe loop: flips STUCK / RECOVERY_FAILED agents back to
    # HEALTHY once the plugin probe sees a 200. Started here (not inside
    # ``create_desktop_client``) so test factories that build the app can
    # skip the probe thread by simply not calling this function.
    start_system_interface_health_probe_loop(
        tracker=system_interface_health_tracker,
        backend_resolver=backend_resolver,
        mngr_forward_port=mngr_forward_port,
        mngr_forward_preauth_cookie=preauth_cookie,
        mngr_forward_ca_cert_path=forward_ca_cert_path,
        root_concurrency_group=root_concurrency_group,
        # The same tracker the failure runs are aged against, so the first pass
        # after a wake establishes that wake before it convicts anything of the
        # seconds nobody was watching.
        sleep_tracker=sleep_tracker,
    )

    start_workspace_update_loops(app=app, root_concurrency_group=root_concurrency_group)
    start_folder_syncs(app=app, root_concurrency_group=root_concurrency_group)

    # Wire the permission-requests streaming consumer once the Flask
    # app is built so the on_request callback can mutate the app state
    # directly. The consumer thread runs for the lifetime of
    # ``root_concurrency_group``.
    permission_requests_consumer = PermissionRequestsConsumer(
        gateway_client=gateway_client,
        # A new or withdrawn request only needs to wake the chrome SSE: every
        # surface (badge, inbox, notification feed) re-reads pending state from
        # the gateway-backed view on the way back down.
        on_change=backend_resolver.notify_change,
    )
    permission_requests_consumer.start(root_concurrency_group)
    # Stash on the app state so the shutdown teardown can stop() the consumer
    # before draining the root concurrency group; without this the
    # consumer thread stays blocked on its follow-stream read=None socket
    # for the full CG shutdown timeout and the group surfaces a "1 strand
    # did not finish in time" warning on every clean exit.
    get_state(app).permission_requests_consumer = permission_requests_consumer
    # A verdict given here reaches the other desktops through the machine that
    # filed the request, and a desktop that was away catches up with every
    # machine's records: now, as machines appear in discovery, and periodically.
    machine_request_sync = MachineRequestSync(
        access=machine_operator.access,
        gateway_client=gateway_client,
        pending_requests=own_pending_requests,
        device_id=DesktopDeviceId(str(device_id)),
        concurrency_group=root_concurrency_group,
    )
    backend_resolver.add_on_change_callback(machine_request_sync.notice_topology_change)
    machine_request_sync.start()
    get_state(app).machine_request_sync = machine_request_sync
    # A machine that keeps its own requests is read instead: as it appears in
    # discovery, periodically, and whenever this computer's doorway says its
    # requests changed.
    machine_requests_reader = MachineRequestsReader(
        held_requests=machine_held_requests,
        machine_operator=machine_operator,
        backend_resolver=backend_resolver,
        local_owner_socket_path=None if local_doorway is None else local_doorway.addresses.owner_socket_path,
        on_change=backend_resolver.notify_change,
        concurrency_group=root_concurrency_group,
    )
    backend_resolver.add_on_change_callback(machine_requests_reader.notice_topology_change)
    machine_requests_reader.start()
    get_state(app).machine_requests_reader = machine_requests_reader

    if not no_browser:
        # Open the URL that carries the one-time code rather than the bare
        # origin. The bare origin lands on the unauthenticated landing page
        # ("Use the login URL printed in the terminal"), which is useless
        # for the user when we already know the code; navigating to
        # /login?one_time_code=... drops directly into the authenticated
        # session. If the user already has a valid session cookie, the
        # /login handler 307-redirects to / instead of consuming the code,
        # so this is safe across restarts.
        thread = threading.Thread(target=_sleep_then_open, args=(minds_login_url,), daemon=True)
        thread.start()

    # The ``app.json`` record beside the API socket. A second Imbue Studio for
    # this tier was refused at the socket probe above, so a running instance's
    # record is never overwritten by a start that then fails. The record is
    # advisory (a crash leaves it behind), so it is written before the socket
    # binds and removed on the way out.
    record_path = app_record_path(data_directory)
    write_app_record(
        record_path,
        build_app_record(
            tier=tier,
            root_name=root_name,
            version=resolve_release_id(),
            socket_path=socket_location.path,
            http_url=f"http://127.0.0.1:{port}",
            launch=parse_launch_command_from_environ(os.environ),
            started_at=datetime.now(timezone.utc),
        ),
    )

    # ``desktop_client_runtime`` owns the shared HTTP client + geo-detection
    # startup and the ordered shutdown teardown (close client, terminate
    # consumers, stop the mngr caller, drain the root concurrency group).
    # ``serve_desktop_client`` runs the graceful cheroot server until
    # SIGINT/SIGTERM, flipping ``shutdown_event`` + waking the SSE handlers
    # before the server drains so streams end cleanly with no tracebacks.
    try:
        with desktop_client_runtime(get_state(app), is_externally_managed_client=False):
            serve_desktop_client(app, get_state(app), host=host, port=port, api_socket_path=socket_location.path)
    finally:
        remove_app_record(record_path)


def _announce_bare_origin_sign_in(
    auth_store: AuthStoreInterface,
    port: int,
    is_electron: bool,
    output_format: OutputFormat,
    # The URL sign-in starts from, and the preauth session cookie (None outside the desktop app)
) -> tuple[str, SecretStr | None]:
    """Emit the ``login_url`` event that tells the caller how to sign in to the bare origin.

    The plugin uses its own ``mngr_forward_session`` cookie on the agent subdomains.
    """
    # The desktop app is handed a preauth value to set as its windows' session
    # cookie, and no one-time code is minted for it: the app would not spend
    # one, and a code nothing spends stays good in every log that printed it.
    if is_electron:
        session_preauth_cookie = SecretStr(secrets.token_urlsafe(_SESSION_PREAUTH_COOKIE_LENGTH))
        minds_login_url = f"http://localhost:{port}/"
        logger.info("Imbue Studio serving the desktop app at {}", minds_login_url)
        emit_event(
            "login_url",
            {"login_url": minds_login_url, "preauth_cookie": session_preauth_cookie.get_secret_value()},
            output_format,
        )
        return minds_login_url, session_preauth_cookie

    # Anything else gets the one-time login URL.
    code = OneTimeCode(secrets.token_urlsafe(32))
    auth_store.add_one_time_code(code=code)
    minds_login_url = f"http://localhost:{port}/login?one_time_code={code}"
    logger.info("Imbue Studio login URL (one-time use): {}", minds_login_url)
    emit_event("login_url", {"login_url": minds_login_url, "message": minds_login_url}, output_format)
    return minds_login_url, None


def _enable_profile_writer(profile_path: Path, log_dir: Path) -> None:
    """Start the session's trace file, refusing one under the logs directory a bug report uploads."""
    if profile_path.resolve().is_relative_to(log_dir.resolve()):
        raise click.ClickException(
            f"--profile must not name a file under the logs directory {log_dir}: a trace names every route and "
            "command of the session, and a bug report uploads that directory."
        )
    enable_writer(profile_path, process_name="minds run")


def _write_profile_of_older_template(workspace_profile_writer: WorkspaceProfileWriter, agent_id: AgentId) -> None:
    """Write into a new workspace whose template ignored its initial data, by this app's command, whichever of
    the profile snapshot and the once-at-create timezone file (spec section 8.4; the device's zone) the
    workspace's status names no route for. A workspace that serves both routes is written by the front end when
    it is opened."""
    workspace_profile_writer.write_profile_for_create(agent_id, read_host_timezone())


def _install_app_for_create_attempt(
    mngr_caller: MngrCaller,
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: AgentId,
    app_source: AppSource,
) -> AppInstallOutcome:
    """The creator's app installer: install the app into the new workspace, where the installer hands it to
    the workspace's first chat."""
    return install_app_in_workspace(
        mngr_caller,
        build_agent_address(workspace_agent_id, backend_resolver),
        app_source,
        is_handed_over_to_first_chat=True,
    )


def _resolve_backup_quota_evictor(
    session_store: MultiAccountSessionStore,
    workspace_record_store: WorkspaceRecordStore,
    paths: InstallationPaths,
    imbue_cloud_cli: ImbueCloudCli,
    account_email: str,
) -> Callable[[], bool] | None:
    """Bind quota eviction for a creation's account, or None when the account is unknown.

    Partial-applied over the app's stores at startup to form the
    ``AgentCreator.backup_quota_evictor_factory`` (account email -> evictor).
    """
    account = next((entry for entry in session_store.list_accounts() if str(entry.email) == account_email), None)
    if account is None:
        return None
    return make_quota_evictor(
        record_store=workspace_record_store,
        paths=paths,
        imbue_cloud_cli=imbue_cloud_cli,
        user_id=str(account.user_id),
        account_email=account_email,
    )


def _discovered_provider_kind_of_workspace(backend_resolver: BackendResolverInterface, agent_id: str) -> str | None:
    """The provider instance this device's discovery places a workspace on, or None for one it does not know."""
    return backend_resolver.get_discovered_provider_name(AgentId(agent_id))


def _local_doorway_answer_key_for_workspace(
    machine_operator: MachineOperator,
    local_doorway: LocalDoorway | None,
    forward_identity: ForwardIdentityPublisher,
    agent_id: str,
) -> str | None:
    """The key this computer's doorway signs its answers with, for a workspace that doorway serves to the web.

    That is a workspace this computer hosts with no machine of its own, and
    only while it is shared, which is when a web client has answers to
    check. The doorway signs with the one key for every such workspace. None
    for every other workspace: a machine's doorway serves it, with a key of
    its own that is written as that doorway reports it, or no doorway does.
    """
    if (
        local_doorway is None
        or not forward_identity.is_marked_shared(agent_id)
        or not machine_operator.is_hosted_on_this_computer(agent_id)
    ):
        return None
    answer_key = local_doorway.read_answer_key()
    return ed25519_public_key_line(answer_key) if answer_key is not None else None


def _clear_shares_retired_elsewhere(
    no_longer_shared_by_user_id: Mapping[str, Sequence[str]],
    imbue_cloud_cli: ImbueCloudCli,
    session_store: MultiAccountSessionStore,
    backend_resolver: BackendResolverInterface,
    workspace_routes: WorkspaceRoutesClient | None,
) -> None:
    cleared = clear_materials_of_shares_retired_elsewhere(
        no_longer_shared_by_user_id, imbue_cloud_cli, session_store, backend_resolver, workspace_routes
    )
    if cleared:
        logger.info("Cleared the share materials of {} workspace(s) whose share was retired elsewhere", len(cleared))


def _build_latchkey(data_directory: Path) -> Latchkey:
    # The latchkey-binary path is supplied by the Electron shell (which
    # bundles its own copy of latchkey under the app resources) via
    # ``MINDS_LATCHKEY_BINARY``. We fall back to ``"latchkey"`` on PATH
    # when the env var is not set, e.g. when Imbue Studio is invoked outside
    # the Electron shell.
    binary_override = os.environ.get("MINDS_LATCHKEY_BINARY")
    latchkey_binary = binary_override if binary_override else LATCHKEY_BINARY
    # Single rooted directory for both upstream latchkey's credential
    # store (passed as ``LATCHKEY_DIRECTORY``) and the plugin's own
    # ``mngr_latchkey/`` metadata subdir. ``MINDS_LATCHKEY_DIRECTORY``
    # is honored as an override for users who want to share credentials
    # across multiple ``MINDS_ROOT_NAME``s.
    directory_override = os.environ.get("MINDS_LATCHKEY_DIRECTORY")
    latchkey_directory: Path
    if directory_override:
        latchkey_directory = Path(directory_override).expanduser()
    else:
        latchkey_directory = data_directory / "latchkey"
    # The per-env encryption key is loaded lazily on every subprocess
    # spawn inside ``Latchkey`` itself (via ``_load_encryption_key``)
    # so the secret only lives in parent-process memory for the
    # duration of a single env-builder + process-spawn call, never
    # cached as a long-lived attribute on this object.
    return Latchkey(
        latchkey_binary=latchkey_binary,
        latchkey_directory=latchkey_directory,
    )


def _sleep_then_open(url: str, delay: float = 1.0) -> None:
    """Wait ``delay`` seconds before opening ``url`` in the system browser.

    Uses ``threading.Event().wait`` instead of ``time.sleep`` so we honor
    the project ratchet against ``time.sleep``.
    """
    threading.Event().wait(timeout=delay)
    webbrowser.open(url)


def _restart_supervisor_then_prewarm_gateway_client(
    supervisor: LatchkeyForwardSupervisor,
    gateway_client: LatchkeyGatewayClient,
    local_doorway: LocalDoorway | None,
) -> None:
    """Start the doorway when this process runs one, restart the latchkey supervisor, then pre-warm the gateway client.

    Order matters: the gateway client's ``ensure_initialized`` reads
    the bound port from the supervisor's on-disk record, so it must
    run after the supervisor restart has stamped the fresh port.

    The supervisor was constructed in ``run`` with the bare-origin port
    baked into its ``extra_env``; it's threaded through to the
    supervisor as ``LATCHKEY_EXTENSION_MINDS_API_URL`` so the gateway's
    bundled ``minds-api-proxy`` extension knows where to forward agent
    traffic. Restarting the supervisor on every Imbue Studio start is what
    makes this work across port changes: the env var is re-read at
    spawn time, not cached anywhere. ``minds_api_key`` is published
    alongside as ``LATCHKEY_EXTENSION_MINDS_API_KEY`` so the proxy
    can inject ``Authorization: Bearer <key>`` on every forwarded
    request.

    With a doorway to run, a forward an earlier run left behind is stopped
    before the doorway starts: starting it prepares the latchkey directory,
    which nothing else may be serving meanwhile. A doorway that does not come
    up is logged and left to its own watch, which keeps trying; the forward is
    started on its port all the same.
    """
    if local_doorway is not None:
        supervisor.stop()
        try:
            local_doorway.start()
        except LocalDoorwayError as e:
            logger.error("Could not start the doorway of this computer: {}", e)
    _restart_mngr_latchkey_forward_supervisor(supervisor)
    try:
        gateway_client.ensure_initialized()
    except LatchkeyGatewayClientError as e:
        logger.warning(
            "Could not pre-warm the latchkey gateway client; first request will retry: {}",
            e,
        )


def _restart_mngr_latchkey_forward_supervisor(supervisor: LatchkeyForwardSupervisor) -> None:
    """Start the ``mngr latchkey forward`` supervisor on Imbue Studio startup, replacing any stale owner.

    Uses :meth:`LatchkeyForwardSupervisor.restart` rather than
    ``ensure_running``: the forward is a child of this process and is stopped on
    shutdown, so a live owner at startup is one an earlier run left behind (a
    crash that beat its parent-pid watch, or an older build), and it is
    terminated and replaced rather than adopted, unless another Imbue Studio
    claims the directory first in the gap between the two. Spawning fresh on
    every start is also what keeps ``LATCHKEY_EXTENSION_MINDS_API_URL`` in sync
    with the current bare-origin port -- Imbue Studio re-binds its server on
    every start, and the spawn re-publishes the env var (baked into the
    supervisor's ``extra_env`` at construction time in ``run``).

    Failures are logged as warnings rather than raised: a broken
    supervisor degrades latchkey to "unreachable from inside agents"
    but should not prevent Imbue Studio itself from starting.
    """
    try:
        info = supervisor.restart()
    except LatchkeyError as e:
        logger.warning("Could not start the mngr latchkey forward supervisor: {}", e)
        return
    logger.info("mngr latchkey forward supervisor running (pid={})", info.pid)


def _forget_provider_instances(
    provider_names: AbstractSet[str],
    backend_resolver: MngrCliBackendResolver,
    forward_consumer_holder: Sequence[EnvelopeStreamConsumer],
) -> None:
    """Drop every discovery trace of provider instances the materializer just deleted: the aggregator first, so no
    later push hands their hosts back, then the resolver and its persisted last-good topology."""
    for consumer in forward_consumer_holder:
        consumer.forget_provider_instances(provider_names)
    backend_resolver.forget_providers(provider_names)
