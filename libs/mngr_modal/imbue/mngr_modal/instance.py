import argparse
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from collections.abc import Generator
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from functools import wraps
from pathlib import Path
from typing import Any
from typing import Final
from typing import Mapping
from typing import ParamSpec
from typing import Sequence
from typing import TypeVar

from dockerfile_parse import DockerfileParser
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError
from pyinfra.api import Host as PyinfraHost
from tenacity import retry
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import wait_exponential

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import info_span
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.logging import trace_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNameConflictError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ModalAuthError
from imbue.mngr.errors import SnapshotNotFoundError
from imbue.mngr.hosts.background_tasks import determine_agent_probe_result
from imbue.mngr.hosts.common import check_agent_type_known
from imbue.mngr.hosts.common import resolve_alternate_process_name_prefixes
from imbue.mngr.hosts.common import resolve_expected_process_name
from imbue.mngr.hosts.common import timestamp_to_datetime
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.hosts.offline_host import derive_offline_host_state
from imbue.mngr.hosts.offline_host import make_readable_offline_host
from imbue.mngr.hosts.offline_host import validate_and_create_discovered_agent
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.cleanup_failures import collect_cleanup_failures
from imbue.mngr.interfaces.cleanup_failures import collecting_cleanup_failures
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import BoundedProviderDiscoveryResult
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CleanupFailure
from imbue.mngr.interfaces.data_types import CleanupFailureCategory
from imbue.mngr.interfaces.data_types import CpuResources
from imbue.mngr.interfaces.data_types import HostConfig
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostLifecycleOptions
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.interfaces.data_types import SnapshotRecord
from imbue.mngr.interfaces.data_types import VolumeInfo
from imbue.mngr.interfaces.data_types import discovered_host_size_from_resources
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.provider_instance import HostDiscoveryReadRegistry
from imbue.mngr.interfaces.provider_instance import bounded_result_from_cached_hosts
from imbue.mngr.interfaces.volume import HostVolume
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import CreatePhase
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import VolumeId
from imbue.mngr.primitives import read_checked_out_branch
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.providers.host_access_manifest import host_access_key_dir
from imbue.mngr.providers.host_key_store import has_host_key_store
from imbue.mngr.providers.host_key_store import remove_host_key_record
from imbue.mngr.providers.listing_utils import build_lifecycle_probe_reading
from imbue.mngr.providers.listing_utils import build_listing_collection_script
from imbue.mngr.providers.listing_utils import parse_listing_collection_output
from imbue.mngr.providers.published_ports import reject_sshd_port_declarations
from imbue.mngr.providers.ssh_host_setup import REQUIRED_HOST_PACKAGES
from imbue.mngr.providers.ssh_host_setup import SSHD_START_OPTIONS
from imbue.mngr.providers.ssh_host_setup import build_add_authorized_keys_command
from imbue.mngr.providers.ssh_host_setup import build_add_known_hosts_command
from imbue.mngr.providers.ssh_host_setup import build_check_and_install_packages_command
from imbue.mngr.providers.ssh_host_setup import build_configure_ssh_command
from imbue.mngr.providers.ssh_host_setup import build_start_activity_watcher_command
from imbue.mngr.providers.ssh_host_setup import build_start_volume_sync_command
from imbue.mngr.providers.ssh_host_setup import log_client_key_configuration
from imbue.mngr.providers.ssh_host_setup import parse_warnings_from_output
from imbue.mngr.providers.ssh_host_setup import resolve_host_log_dir
from imbue.mngr.utils.activity_time import compute_idle_seconds
from imbue.mngr.utils.docker_build_progress import count_dockerfile_instructions
from imbue.mngr.utils.ssh import build_ssh_connect_command
from imbue.mngr.utils.thread_cleanup import mngr_executor
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_modal.build_progress import MODAL_BUILD_STEP
from imbue.mngr_modal.build_progress import ModalBuildOutputWatcher
from imbue.mngr_modal.build_progress import ModalBuildProgressParser
from imbue.mngr_modal.config import ModalProviderConfig
from imbue.mngr_modal.constants import MODAL_HOST_ACCESS_MANIFEST
from imbue.mngr_modal.constants import MODAL_HOST_KEY_NAME
from imbue.mngr_modal.constants import MODAL_KNOWN_HOSTS_NAME
from imbue.mngr_modal.constants import MODAL_SSH_KEY_NAME
from imbue.mngr_modal.errors import ModalHostKeyMissingError
from imbue.mngr_modal.errors import ModalMngrError
from imbue.mngr_modal.errors import ModalSandboxDiedMngrError
from imbue.mngr_modal.errors import ModalSandboxTimeoutMngrError
from imbue.mngr_modal.errors import ModalSnapshotEndpointTimeoutMngrError
from imbue.mngr_modal.errors import NoSnapshotsModalMngrError
from imbue.mngr_modal.published_ports import published_endpoints_from_tunnels
from imbue.mngr_modal.published_ports import reject_udp_declarations
from imbue.mngr_modal.published_ports import sandbox_unencrypted_ports
from imbue.mngr_modal.routes.deployment import DEPLOY_MAX_DURATION_SECONDS
from imbue.mngr_modal.routes.deployment import ensure_function_deployed
from imbue.mngr_modal.routes.deployment import get_function_url
from imbue.mngr_modal.ssh_utils import add_host_to_known_hosts
from imbue.mngr_modal.ssh_utils import create_pyinfra_host
from imbue.mngr_modal.ssh_utils import load_or_create_per_host_client_keypair
from imbue.mngr_modal.ssh_utils import load_or_create_per_host_host_keypair
from imbue.mngr_modal.ssh_utils import per_host_key_dir
from imbue.mngr_modal.ssh_utils import resolve_modal_client_keypair
from imbue.mngr_modal.ssh_utils import wait_for_sshd_with_retry
from imbue.mngr_modal.volume import ModalVolume
from imbue.modal_proxy.data_types import StreamType
from imbue.modal_proxy.data_types import TunnelInfo
from imbue.modal_proxy.errors import ModalProxyAuthError
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.errors import ModalProxyImageBuildError
from imbue.modal_proxy.errors import ModalProxyInvalidError
from imbue.modal_proxy.errors import ModalProxyNotFoundError
from imbue.modal_proxy.errors import ModalProxyRemoteError
from imbue.modal_proxy.errors import ModalProxySandboxGoneError
from imbue.modal_proxy.errors import ModalProxyTransientError
from imbue.modal_proxy.interface import AppInterface
from imbue.modal_proxy.interface import ExecProcess
from imbue.modal_proxy.interface import ImageInterface
from imbue.modal_proxy.interface import ModalInterface
from imbue.modal_proxy.interface import SandboxInterface
from imbue.modal_proxy.interface import SecretInterface
from imbue.modal_proxy.interface import VolumeInterface

# Constants
CONTAINER_SSH_PORT: Final[int] = 22

# Fallback base image when the caller specifies neither an image nor a Dockerfile.
#
# This must name a Debian release explicitly, and must match the release that the
# workspace template's apt sources are pinned to (default-workspace-template's
# system/scripts/write_apt_sources.sh currently pins the trixie suites).
#
# `modal.Image.debian_slim()` cannot be used here: Modal hardcodes it to bookworm
# (Debian 12) for every image builder version, in its own base-images.json, so it
# does not track the template. A Debian 12 host whose apt points at Debian 13 turns
# the workspace's first `apt-get install` into a full cross-release upgrade, which
# replaces libc6, ld.so and openssh-server (9.2p1 -> 10.0p1) underneath the sshd
# started by _start_sshd_in_sandbox. sshd re-execs the on-disk binary once per
# incoming connection, so the surviving 9.2 listener hands every later connection to
# the 10.0 binary, which rejects 9.2's `-R` re-exec flag; the child dies before
# logging is initialised and the socket closes with no banner and no log entry. That
# surfaces as "Error reading SSH protocol banner" on a host that is otherwise healthy.
DEFAULT_BASE_IMAGE: Final[str] = "python:3.12-slim-trixie"
# 2 minutes default sandbox lifetime (so that we don't just leave tons of them running--we're not doing a good job of cleaning them up yet)
DEFAULT_SANDBOX_TIMEOUT: Final[int] = 2 * 60
# Seconds to wait for sshd to be ready
SSH_CONNECT_TIMEOUT: Final[int] = 60

# Seconds a create may wait for its app's snapshot endpoint before the wait is
# worth saying out loud. An app's own cold deploy starts well before this wait
# does and normally resolves it instantly, so waiting this long means queueing
# behind other creates' deploys of the same app -- the thing worth reporting.
SNAPSHOT_ENDPOINT_SLOW_WAIT_SECONDS: Final[float] = 60.0

# SSH user mngr connects as inside sandboxes. The client key is authorized for
# exactly this user by _start_sshd_in_sandbox, so every SSH connection
# (readiness probes included) must authenticate as this user.
DEFAULT_SSH_USER: Final[str] = "root"

# Gives /tmp back the sticky bit (the conventional 1777) on every sandbox boot. Modal loses it
# twice over: an image build step that writes under /tmp without chmodding it drops the bit, and
# `snapshot_filesystem()` drops sticky/setuid/setgid on every entry changed since the image, which
# /tmp always is by the time a host stops. Software that checks its socket or lock directory can
# refuse a world-writable /tmp without it (codex >= 0.157 will not bind its app-server socket
# there). Only /tmp is restored: other special bits a snapshot dropped stay dropped. Best-effort,
# so an image whose default user cannot chmod /tmp still boots.
_RESTORE_TMP_STICKY_BIT_COMMAND: Final[str] = "{ chmod +t /tmp 2>/dev/null || true; }"

# Tag key constants for sandbox metadata stored in Modal tags.
# Only host_id and host_name are stored as tags (for discovery). All other
# metadata is stored on the Modal Volume for persistence and sharing.
TAG_HOST_ID: Final[str] = "mngr_host_id"
TAG_HOST_NAME: Final[str] = "mngr_host_name"
TAG_USER_PREFIX: Final[str] = "mngr_user_"

# Mount path for the persistent host volume inside the sandbox.
# The host_dir (e.g., /mngr) is symlinked to this path so all data
# written to host_dir persists on the volume.
HOST_VOLUME_MOUNT_PATH: Final[str] = "/host_volume"

# Infix between the mngr config prefix and the host hex in volume names.
# The full volume name is {config.prefix}vol-{host_id_hex} (e.g., "mngr-vol-abc123def...").
HOST_VOLUME_INFIX: Final[str] = "vol-"

# Maximum length for Modal volume names.
MODAL_VOLUME_NAME_MAX_LENGTH: Final[int] = 64

# Fixed namespace for deterministic VolumeId derivation from Modal volume names.
_MODAL_VOLUME_ID_NAMESPACE: Final[uuid.UUID] = uuid.UUID("c8f1a2b3-d4e5-6789-abcd-ef0123456789")

# A shell no-op: the cheapest command that exits 0 if and only if the sandbox ran it.
_SANDBOX_LIVENESS_PROBE_COMMAND: Final[str] = ":"

_SANDBOX_CREATE_ATTEMPT_COUNT: Final[int] = 3

# Dockerfile instructions that write to the image filesystem, and so are the ones worth
# giving a cached layer of their own.
_FILESYSTEM_INSTRUCTIONS: Final[frozenset[str]] = frozenset({"RUN", "COPY", "ADD"})

P = ParamSpec("P")
T = TypeVar("T")


@pure
def _is_sandbox_timeout(exc: BaseException) -> bool:
    """Check if an exception (or its cause chain) indicates a Modal sandbox timeout."""
    current: BaseException | None = exc
    while current is not None:
        if "SandboxTimeoutError" in type(current).__name__:
            return True
        current = current.__cause__
    return False


def _run_command_in_sandbox(sandbox: SandboxInterface, command: str) -> tuple[str, int]:
    """Run one command in a sandbox and return its stdout and exit code.

    Every step of this talks to the sandbox's task, so Modal ending that task
    part-way through fails the call instead of yielding an exit code.
    """
    process = sandbox.exec("sh", "-c", command)
    return process.get_stdout().read(), process.wait()


def _is_sandbox_running_commands(sandbox: SandboxInterface) -> bool:
    """Ask a freshly created sandbox to run a command, and report whether it did.

    Modal loses a fraction of sandboxes on the way up, and answers for one of those
    in whichever way its teardown has reached -- a SIGKILLed command while the
    container is still addressable, a refused call once its task is gone. No such
    answer is a verdict on the command, only on the sandbox.
    """
    try:
        return sandbox.exec("sh", "-c", _SANDBOX_LIVENESS_PROBE_COMMAND).wait() == 0
    except ModalProxySandboxGoneError as e:
        logger.debug("Modal refused a command for sandbox {}: {}", sandbox.get_object_id(), e)
        return False


def _parse_volume_spec(spec: str) -> tuple[str, str]:
    """Parse a volume mount spec of the form 'volume_name:mount_path'."""
    parts = spec.split(":", 1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise MngrError(f"Invalid volume spec '{spec}': expected format 'volume_name:/mount/path'")
    return (parts[0].strip(), parts[1].strip())


# The filesystem version a `-b volume=` volume is created with when it does not exist yet: a v1
# volume holds at most 500,000 files, a v2 volume has no file limit. Modal refuses to open a volume
# at any version but its own, so a volume that already exists is opened without one.
MOUNTED_VOLUME_FS_VERSION: Final[int] = 2


def _build_modal_volumes(
    volume_specs: tuple[tuple[str, str], ...],
    environment_name: str,
    modal_interface: ModalInterface,
) -> dict[str, VolumeInterface]:
    """Build a dict of mount_path -> VolumeInterface for sandbox creation."""
    volumes: dict[str, VolumeInterface] = {}
    for volume_name, mount_path in volume_specs:
        with log_span("Ensuring volume: {} at {}", volume_name, mount_path):
            volumes[mount_path] = _ensure_mounted_volume(volume_name, environment_name, modal_interface)
    return volumes


def _ensure_mounted_volume(
    volume_name: str, environment_name: str, modal_interface: ModalInterface
) -> VolumeInterface:
    """The named volume as it exists, or a new one at MOUNTED_VOLUME_FS_VERSION."""
    try:
        volume = modal_interface.volume_from_name(
            volume_name, create_if_missing=False, environment_name=environment_name
        )
        # `volume_from_name` returns a lazy reference; resolving its id is what fails for a volume
        # that does not exist.
        volume.get_object_id()
        return volume
    except ModalProxyNotFoundError:
        logger.debug("Volume {} does not exist; creating it at v{}", volume_name, MOUNTED_VOLUME_FS_VERSION)
        return modal_interface.volume_from_name(
            volume_name,
            create_if_missing=True,
            environment_name=environment_name,
            version=MOUNTED_VOLUME_FS_VERSION,
        )


def build_sandbox_tags(
    host_id: HostId,
    name: HostName,
    user_tags: Mapping[str, str] | None,
) -> dict[str, str]:
    """Build the tags dict to store on a Modal sandbox.

    Only stores host_id, host_name, and user tags. All other metadata
    (SSH info, config, snapshots) is stored on the Modal Volume.
    """
    tags: dict[str, str] = {
        TAG_HOST_ID: str(host_id),
        TAG_HOST_NAME: str(name),
    }

    # Store user tags with a prefix to separate them from mngr tags
    if user_tags:
        for key, value in user_tags.items():
            tags[TAG_USER_PREFIX + key] = value

    return tags


def parse_sandbox_tags(
    tags: dict[str, str],
) -> tuple[HostId, HostName, dict[str, str]]:
    """Parse tags from a Modal sandbox into structured data.

    Returns (host_id, name, user_tags). All other metadata is read from the volume.
    """
    host_id = HostId(tags[TAG_HOST_ID])
    name = HostName(tags[TAG_HOST_NAME])

    # Extract user tags (those with the user prefix)
    user_tags: dict[str, str] = {}
    for key, value in tags.items():
        if key.startswith(TAG_USER_PREFIX):
            user_key = key[len(TAG_USER_PREFIX) :]
            user_tags[user_key] = value

    return host_id, name, user_tags


def handle_modal_auth_error(func: Callable[P, T]) -> Callable[P, T]:
    """Decorator to convert ModalProxyAuthError to ModalAuthError.

    Wraps provider methods to catch Modal authentication errors at the boundary
    and convert them to our ModalAuthError with a helpful message.
    """

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return func(*args, **kwargs)
        except ModalProxyAuthError as e:
            # The wrapped callables are all ModalProviderInstance methods, so the first
            # positional arg is the instance; surface its name so the error (and its
            # disable hint) reference the actual provider instance rather than the default.
            instance = args[0] if args else None
            if isinstance(instance, ModalProviderInstance):
                raise ModalAuthError(instance.name) from e
            raise ModalAuthError() from e

    return wrapper


class SandboxConfig(HostConfig):
    """Configuration parsed from build arguments."""

    gpu: str | None = None
    cpu: float = 1.0
    memory: float = 1.0
    image: str | None = None
    dockerfile: str | None = None
    timeout: int = DEFAULT_SANDBOX_TIMEOUT
    region: str | None = None
    context_dir: str | None = None
    secrets: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Environment variable names to pass as secrets during image build",
    )
    cidr_allowlist: tuple[str, ...] = Field(
        default_factory=tuple,
        description="CIDR ranges to restrict network access to",
    )
    offline: bool = False
    volumes: tuple[tuple[str, str], ...] = Field(
        default_factory=tuple,
        description="Volume mounts as (volume_name, mount_path) pairs",
    )
    docker_build_args: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Docker build args as KEY=VALUE pairs, supplied to the image build as docker build --build-arg does",
    )
    published_ports: tuple[PublishedPortDeclaration, ...] = Field(
        default_factory=tuple,
        description="The --publish declarations (TCP only), each given a sandbox tunnel on every sandbox start",
    )

    @property
    def effective_cidr_allowlist(self) -> list[str] | None:
        """Compute the cidr_allowlist to pass to Modal.

        Returns None (allow all) when neither --offline nor --cidr-allowlist is set.
        Returns [] (block all) when --offline is set without explicit CIDRs.
        Returns the explicit list when --cidr-allowlist is provided.
        """
        if self.cidr_allowlist:
            return list(self.cidr_allowlist)
        if self.offline:
            return []
        return None


class HostRecord(FrozenModel):
    """Host metadata stored on the Modal Volume.

    This record contains all information needed to connect to and restore a host.
    It is stored at /hosts/<host_id>.json on the volume.

    For failed hosts (those that failed during creation), only certified_host_data
    is required. The SSH fields and config will be None since the host never started.
    """

    certified_host_data: CertifiedHostData = Field(
        frozen=True,
        description="The certified host data loaded from data.json",
    )
    ssh_host: str | None = Field(default=None, description="SSH hostname for connecting to the sandbox")
    ssh_port: int | None = Field(default=None, description="SSH port number")
    ssh_host_public_key: str | None = Field(default=None, description="SSH host public key for verification")
    config: SandboxConfig | None = Field(default=None, description="Sandbox configuration")


class _ImageBuildAttempt(FrozenModel):
    """An image build we triggered, and the state needed to report on it if it fails.

    Modal only hands over a failed build's logs through the very image object
    that failed, and the output capture accumulates everything streamed since
    the app was created -- so telling whether *this* build streamed means
    comparing against how long the capture was before it started.
    """

    image: ImageInterface = Field(description="The image whose build was triggered")
    captured_length_before_build: int = Field(description="Length of the Modal output capture before the build began")

    def has_streamed_into(self, captured_output: str) -> bool:
        return len(captured_output) > self.captured_length_before_build


class DockerfileLayerPlan(FrozenModel):
    """A single-stage Dockerfile as a registry base image and the chain of Modal image layers built on it."""

    base_image: ImageReference = Field(description="The registry image the Dockerfile's FROM instruction names")
    instruction_batches: tuple[tuple[str, ...], ...] = Field(
        description="The instructions after FROM, grouped in order into one batch per image layer"
    )


class ModalProviderApp(FrozenModel):
    """Encapsulates a Modal app and its associated resources.

    This class manages the lifecycle of a Modal app, including:
    - The Modal app itself and its run context
    - Output capture for detecting build failures
    - The state volume for persisting host records

    Instances are created by ModalProviderBackend and passed to ModalProviderInstance.
    Multiple ModalProviderInstance objects can share the same ModalProviderApp if they
    use the same app_name.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    app_name: str = Field(frozen=True, description="The name of the Modal app")
    environment_name: str = Field(frozen=True, description="The Modal environment name for user isolation")
    app: AppInterface = Field(frozen=True, description="The Modal app interface")
    volume: VolumeInterface = Field(frozen=True, description="The volume interface for state storage")
    modal_interface: ModalInterface = Field(frozen=True, description="The Modal interface for SDK operations")
    close_callback: Callable[[], None] = Field(frozen=True, description="Callback to clean up the app context")
    get_output_callback: Callable[[], str] = Field(frozen=True, description="Callback to get the log output buffer")

    def get_captured_output(self) -> str:
        """Get all captured Modal output.

        Returns the contents of the output buffer that has been capturing Modal
        logs since the app was created. This can be used to detect build failures
        or other issues by inspecting the captured output.
        """
        return self.get_output_callback()

    def close(self) -> None:
        self.close_callback()


@pure
def check_host_name_is_unique(
    provider_name: ProviderInstanceName,
    name: HostName,
    host_records: Sequence[HostRecord],
    running_host_ids: set[HostId],
) -> None:
    """Check that no non-destroyed host already uses the given name.

    Skips destroyed hosts (no snapshots, no failure_reason, not running) since
    their names should be reusable.

    Raises HostNameConflictError if a non-destroyed host with the same name exists.
    """
    for host_record in host_records:
        if HostName(host_record.certified_host_data.host_name) != name:
            continue

        # Skip destroyed hosts (not running, no snapshots, not failed)
        host_id = HostId(host_record.certified_host_data.host_id)
        is_running = host_id in running_host_ids
        has_snapshots = len(host_record.certified_host_data.snapshots) > 0
        is_failed = host_record.certified_host_data.failure_reason is not None
        if not is_running and not has_snapshots and not is_failed:
            continue

        raise HostNameConflictError(provider_name, name)


# Bound on waiting for the build watcher's final drain after a build ends.
_BUILD_WATCHER_JOIN_TIMEOUT_SECONDS: Final[float] = 5.0


class ModalProviderInstance(BaseProviderInstance):
    """Provider instance for managing Modal sandboxes as hosts.

    Each sandbox runs sshd and is accessed via pyinfra's SSH connector.
    Sandboxes have a maximum lifetime (timeout) after which they are automatically
    terminated by Modal.

    Host metadata (SSH info, config, snapshots) is stored on a Modal Volume
    for persistence and sharing between mngr instances. Only host_id, host_name,
    and user tags are stored as sandbox tags for discovery via Sandbox.list().

    An instance-level cache maps host_id to sandbox objects to avoid relying on Modal's
    eventually consistent tag queries for recently created sandboxes.
    """

    # Instance-level caches of sandboxes. These avoid the need to query
    # Modal's eventually consistent tag API for recently created sandboxes.
    _sandbox_cache_by_id: dict[HostId, SandboxInterface] = PrivateAttr(default_factory=dict)
    _sandbox_cache_by_name: dict[HostName, SandboxInterface] = PrivateAttr(default_factory=dict)
    # Cache for host records read from the volume to avoid repeated reads
    _host_record_cache_by_id: dict[HostId, HostRecord] = PrivateAttr(default_factory=dict)
    # a reference to the ssh process, just in case we ever need it (and to prevent it from being garbage collected)
    _ssh_process: ExecProcess | None = PrivateAttr(default=None)
    # a list of *all* currently running sandboxes for this app
    _full_sandbox_list_cache: list[SandboxInterface] | None = PrivateAttr(default=None)
    # FIXME: this should be used to protect access to *all* of our cache variables, not just _full_sandbox_list_cache
    _cache_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    config: ModalProviderConfig = Field(frozen=True, description="Modal provider configuration")
    modal_app: ModalProviderApp = Field(frozen=True, description="Modal app manager")

    @property
    def supports_snapshots(self) -> bool:
        return True

    @property
    def supports_shutdown_hosts(self) -> bool:
        return False

    @property
    def supports_volumes(self) -> bool:
        return True

    @property
    def supports_mutable_tags(self) -> bool:
        return True

    @property
    def app_name(self) -> str:
        """Get the Modal app name from the modal_app manager."""
        return self.modal_app.app_name

    @property
    def environment_name(self) -> str:
        """Get the Modal environment name from the modal_app manager."""
        return self.modal_app.environment_name

    @property
    def _modal_interface(self) -> ModalInterface:
        """Get the Modal interface from the modal_app manager."""
        return self.modal_app.modal_interface

    @property
    def _keys_dir(self) -> Path:
        """The per-instance key dir, ``<profile>/providers/modal/<instance>/keys/``.

        The same shape as the vps providers' key dir, so a consumer that
        carries a host's access material to another machine handles every
        backend with one layout: per-host material under
        ``keys/host_keys/<host uuid hex>/`` and the pins in ``keys/known_hosts``.
        """
        instance_dir = self.mngr_ctx.profile_dir / "providers" / "modal" / str(self.name)
        return host_access_key_dir(instance_dir, MODAL_HOST_ACCESS_MANIFEST)

    def _get_ssh_keypair(self, host_id: HostId) -> tuple[Path, str]:
        """The client keypair that opens this host: its per-host pair, else the instance's shared pair; never minted.

        Only ``create_host`` mints a client key. A read path that minted one
        would present a key the sandbox never authorized, and that key would
        then win over a shared key installed later (see
        ``resolve_modal_client_keypair``, which raises
        ``ModalHostKeyMissingError`` when this machine holds neither).
        """
        return resolve_modal_client_keypair(self._keys_dir, host_id)

    def _get_host_keypair(self, host_id: HostId) -> tuple[Path, str]:
        """The per-host sshd host keypair for this host's sandbox, minted if it is not on disk yet.

        The key is injected into the sandbox at every boot (create and
        snapshot-restore alike), so restore re-serves the same per-host key.
        """
        return load_or_create_per_host_host_keypair(self._keys_dir, host_id, MODAL_HOST_KEY_NAME)

    @property
    def _known_hosts_path(self) -> Path:
        """Get the path to the known_hosts file for this provider instance."""
        return self._keys_dir / MODAL_KNOWN_HOSTS_NAME

    # Host Volume Methods

    @property
    def _host_volume_prefix(self) -> str:
        """The prefix used for host volume names on Modal."""
        return f"{self.mngr_ctx.config.prefix}{HOST_VOLUME_INFIX}"

    def _get_host_volume_name(self, host_id: HostId) -> str:
        """Derive the Modal volume name for a host's persistent volume.

        Uses the mngr config prefix and the HostId hex part to produce a name
        like "mngr-vol-abc123def...". Truncates to fit Modal's 64-char limit.
        """
        host_hex = str(host_id)[len("host-") :]
        name = f"{self._host_volume_prefix}{host_hex}"
        return name[:MODAL_VOLUME_NAME_MAX_LENGTH]

    def _build_host_volume(self, host_id: HostId) -> VolumeInterface:
        """Get or create the persistent host volume for a sandbox."""
        volume_name = self._get_host_volume_name(host_id)
        return self._modal_interface.volume_from_name(
            volume_name,
            create_if_missing=True,
            environment_name=self.environment_name,
        )

    def _build_experimental_options(self) -> dict[str, bool] | None:
        """Build the ``experimental_options`` passed to Modal when creating a sandbox.

        Requests the VM runtime (https://modal.com/docs/guide/vm-sandboxes) when
        enabled on the provider config; returns None to use Modal's default runtime.
        """
        if self.config.is_vm_runtime_enabled:
            return {"vm_runtime": True}
        return None

    # No backoff: each attempt already spends a container start-up waiting on the
    # liveness probe, so there is nothing to pace.
    @retry(
        stop=stop_after_attempt(_SANDBOX_CREATE_ATTEMPT_COUNT),
        retry=retry_if_exception_type(ModalSandboxDiedMngrError),
        reraise=True,
    )
    def _create_running_sandbox(
        self,
        *,
        image: ImageInterface,
        app: AppInterface,
        config: SandboxConfig,
        volumes: Mapping[str, VolumeInterface],
    ) -> SandboxInterface:
        """Create a Modal sandbox and return it only once it is running commands.

        ``sandbox_create`` returns as soon as Modal accepts the sandbox, and ``tunnels()``
        resolves from the allocated tunnel rather than from a running container, so
        neither tells us the container started. Modal loses a fraction of sandboxes on
        the way up, and a caller handed one of those reads its failure as a failure of
        whichever bring-up command happened to be first.

        Raises ModalSandboxDiedMngrError when every attempt dies before running a command.
        """
        # Add the shutdown buffer to the timeout sent to Modal so the activity watcher can
        # trigger a clean shutdown before Modal's hard timeout kills the host.
        modal_timeout = config.timeout + self.config.shutdown_buffer_seconds
        with log_span(
            "Creating Modal sandbox",
            timeout=config.timeout,
            modal_timeout=modal_timeout,
            shutdown_buffer=self.config.shutdown_buffer_seconds,
            cpu=config.cpu,
            memory_gb=config.memory,
        ):
            sandbox = self._modal_interface.sandbox_create(
                image=image,
                app=app,
                # note: we do NOT pass the environment_name here because that is deprecated (it is inferred from the app)
                timeout=modal_timeout,
                cpu=config.cpu,
                # Memory is in GB but Modal expects MB
                memory=int(config.memory * 1024),
                unencrypted_ports=sandbox_unencrypted_ports(CONTAINER_SSH_PORT, config.published_ports),
                gpu=config.gpu,
                region=config.region,
                cidr_allowlist=config.effective_cidr_allowlist,
                volumes=volumes,
                experimental_options=self._build_experimental_options(),
            )
        logger.trace("Created Modal sandbox", sandbox_id=sandbox.get_object_id())

        with log_span("Waiting for the new Modal sandbox to run a command"):
            if _is_sandbox_running_commands(sandbox):
                return sandbox
        # Terminating the dud keeps it from lingering and billing, but it is already
        # unusable, so a failure to terminate must not mask why we are discarding it.
        try:
            sandbox.terminate()
        except ModalProxyError as e:
            logger.warning("Failed to terminate discarded sandbox {}: {}", sandbox.get_object_id(), e)
        raise ModalSandboxDiedMngrError(f"Modal sandbox {sandbox.get_object_id()} died before it ran a single command")

    def _run_bring_up_command(self, sandbox: SandboxInterface, command: str, description: str) -> str:
        """Run one host bring-up command in a sandbox and return its stdout.

        Modal reports exit 137 (SIGKILL) for every command queued against a sandbox
        that has died, so a non-zero exit says nothing about the command itself until
        the sandbox's own liveness has been checked. ``poll()`` is that check, and a
        command Modal refuses outright never reaches it.

        Raises ModalSandboxDiedMngrError if the sandbox died, MngrError if the command
        failed on a live sandbox.
        """
        try:
            stdout, exit_code = _run_command_in_sandbox(sandbox, command)
        except ModalProxySandboxGoneError as e:
            raise ModalSandboxDiedMngrError(
                f"Modal sandbox {sandbox.get_object_id()} was gone while mngr was trying to {description}"
            ) from e
        if exit_code == 0:
            return stdout
        sandbox_exit_code = sandbox.poll()
        if sandbox_exit_code is not None:
            raise ModalSandboxDiedMngrError(
                f"Modal sandbox {sandbox.get_object_id()} exited with code {sandbox_exit_code} "
                f"while mngr was trying to {description}"
            )
        raise MngrError(f"Failed to {description} (exit code {exit_code}): {stdout}")

    def _get_host_volume(self, host: HostInterface | HostId) -> ModalVolume | None:
        """Build a fresh, lazy reference to a host's persistent volume.

        Returns None when host volumes are disabled for this provider or when
        the name cannot be resolved to a volume at all. The reference is
        unresolved, so callers that need to know the volume exists must ask it
        to resolve.
        """
        if not self.config.is_host_volume_created:
            return None
        host_id = host.id if isinstance(host, HostInterface) else host
        volume_name = self._get_host_volume_name(host_id)
        try:
            vol_iface = self._modal_interface.volume_from_name(
                volume_name, create_if_missing=False, environment_name=self.environment_name
            )
        except (ModalProxyNotFoundError, ModalProxyInvalidError):
            return None
        return ModalVolume.model_construct(modal_volume=vol_iface)

    @handle_modal_auth_error
    def get_volume_for_host(self, host: HostInterface | HostId) -> HostVolume | None:
        """Get the host volume for reading data written by the sandbox.

        Returns a HostVolume wrapping the persistent volume mounted inside
        the sandbox. Returns None if the volume does not exist or if
        host volume creation is disabled.

        Confirms existence by resolving the volume's id, since ``volume_from_name``
        returns a lazy reference that doesn't fail for a deleted volume. Callers
        that only need a reference and want to skip that network probe should use
        :meth:`get_volume_reference_for_host`.
        """
        volume = self._get_host_volume(host)
        if volume is None:
            return None
        try:
            volume.resolve_id()
        except (ModalProxyNotFoundError, ModalProxyInvalidError):
            return None
        return HostVolume.model_construct(volume=volume)

    @handle_modal_auth_error
    def get_volume_reference_for_host(self, host: HostInterface | HostId) -> HostVolume | None:
        """Return a host-volume *reference* without verifying it exists.

        Cheap: constructs the lazy ``volume_from_name`` reference and skips the
        existence probe that :meth:`get_volume_for_host` performs, so this does no
        network round-trip beyond resolving the reference. Returns None only when
        host volumes are disabled for this provider. A reference to a
        since-deleted volume is still returned; operations on it fail at access
        time.
        """
        volume = self._get_host_volume(host)
        if volume is None:
            return None
        return HostVolume.model_construct(volume=volume)

    # Volume-based Host Record Methods

    def get_state_volume(self) -> ModalVolume:
        """Get the state volume for persisting host records and agent data.

        This volume is used to persist host records (including snapshots) across
        sandbox termination. It is NOT the same as the host volume (which is
        mounted inside sandboxes and writable by untrusted code). The state
        volume is only accessed by mngr itself and contains trusted data.
        """
        return ModalVolume.model_construct(modal_volume=self.modal_app.volume)

    def _get_host_record_path(self, host_id: HostId) -> str:
        """Get the path for a host record on the volume."""
        return f"/hosts/{host_id}.json"

    def _write_host_record(self, host_record: HostRecord) -> None:
        """Write a host record to the state volume."""
        volume = self.get_state_volume()
        host_id = HostId(host_record.certified_host_data.host_id)
        path = self._get_host_record_path(host_id)
        # FIXME: we need to make sure that this is the same in both places that this is called. This logic should move to a method on host_record, and we should update this and Host::set_certified_data to use that method as well, to ensure consistency.
        data = host_record.model_dump_json(by_alias=True, indent=2)

        with log_span("Writing the host record to the state volume", path=path):
            volume.write_files({path: data.encode("utf-8")})
        logger.trace("Wrote host record to volume: {}", path, host_data=data)

        # Update the cache with the new host record
        self._host_record_cache_by_id[host_id] = host_record

    def _save_failed_host_record(
        self,
        host_id: HostId,
        host_name: HostName,
        tags: Mapping[str, str] | None,
        failure_reason: str,
        build_log: str,
    ) -> None:
        """Save a host record for a host that failed during creation.

        This allows the failed host to be visible in 'mngr list' so users can see
        what went wrong and debug build failures.
        """
        now = datetime.now(timezone.utc)
        host_data = CertifiedHostData(
            host_id=str(host_id),
            host_name=str(host_name),
            user_tags=dict(tags) if tags else {},
            snapshots=[],
            failure_reason=failure_reason,
            build_log=build_log,
            created_at=now,
            updated_at=now,
        )

        host_record = HostRecord(
            certified_host_data=host_data,
        )

        with log_span("Saving failed host record for host_id={}", host_id):
            self._write_host_record(host_record)

    def _read_host_record(self, host_id: HostId, use_cache: bool = True) -> HostRecord | None:
        """Read a host record from the volume.

        Returns None if the host record doesn't exist.
        Uses a cache to avoid repeated reads of the same host record.
        """

        # Check cache first
        if use_cache and host_id in self._host_record_cache_by_id:
            logger.trace("Used cached host record for host_id={}", host_id)
            return self._host_record_cache_by_id[host_id]

        volume = self.get_state_volume()
        path = self._get_host_record_path(host_id)

        try:
            with log_span("Reading the host record from the state volume", path=path):
                data = volume.read_file(path)
            try:
                host_record = HostRecord.model_validate_json(data)
            except ValidationError as e:
                raise MngrError(f"Failed to parse host record JSON for host_id={host_id}: {e}\n{data}") from e
            logger.trace("Read host record from volume: {}", path, host_data=data.decode("utf-8"))
            # Cache the result
            self._host_record_cache_by_id[host_id] = host_record
            return host_record
        except (ModalProxyNotFoundError, FileNotFoundError):
            return None

    def _destroy_agents_on_host(self, host_id: HostId) -> None:
        """Remove the agents for this host from the state volume."""
        volume = self.get_state_volume()

        # delete all agent records for this host
        host_dir = f"/hosts/{host_id}"
        try:
            volume.remove_file(host_dir, recursive=True)
        except (ModalProxyNotFoundError, FileNotFoundError):
            pass
        logger.trace("Deleted agent records from state volume dir: {}", host_dir)

        # Clear cache entries for this host
        self._evict_cached_host(host_id)
        self._host_record_cache_by_id.pop(host_id, None)

    def _delete_host_record(self, host_id: HostId) -> None:
        """Delete a host record from the state volume and clear caches."""
        volume = self.get_state_volume()

        # finally, delete the actual host record itself
        path = self._get_host_record_path(host_id)
        try:
            volume.remove_file(path)
        except (ModalProxyNotFoundError, FileNotFoundError):
            pass
        logger.trace("Deleted host record from volume: {}", path)

        # Clear cache entries for this host
        self._evict_cached_host(host_id)
        self._host_record_cache_by_id.pop(host_id, None)

    def _mark_host_destroyed(self, host_id: HostId) -> None:
        """Set stop_reason to DESTROYED on the host record.

        This marks the host as DESTROYED for state derivation while preserving
        snapshot records so gc_snapshots can age-gate their deletion.
        """
        host_record = self._read_host_record(host_id, use_cache=False)
        if host_record is None:
            return

        updated_certified_data = host_record.certified_host_data.model_copy_update(
            to_update(host_record.certified_host_data.field_ref().stop_reason, HostState.DESTROYED.value),
            to_update(host_record.certified_host_data.field_ref().updated_at, datetime.now(timezone.utc)),
        )
        self._write_host_record(
            host_record.model_copy_update(
                to_update(host_record.field_ref().certified_host_data, updated_certified_data),
            )
        )
        logger.debug("Marked host as DESTROYED: {}", host_id)

    def _list_all_host_records(self, cg: ConcurrencyGroup) -> list[HostRecord]:
        """List all host records stored on the state volume.

        Returns a list of all HostRecord objects found on the volume.
        Host records are stored at /hosts/<host_id>.json.
        """
        host_records, _agent_record_by_host_id = self._list_all_host_and_agent_records(cg, is_including_agents=False)
        return host_records

    # FOLLOWUP: this takes the vast majority of the time for most commands, eg, is a significant performance bottleneck
    #  In order to work around that, we should cache this data locally. We'll need to invalidate that cache any time we mutate a host record, but otherwise it will really help us speed up listing (and all operations that use listing, which is basically everything, because we often need to find a host/agent by name or id)
    #  If we use the cache *only for mngr list*, we should be relatively safe--we can regenerate the cache after basically any command that changes it (and time it out), and then list will show you what you expect
    def _list_all_host_and_agent_records(
        self, cg: ConcurrencyGroup, is_including_agents: bool = True
    ) -> tuple[list[HostRecord], dict[HostId, list[dict[str, Any]]]]:
        with log_span("Listing all host/agent records from state volume"):
            volume = self.get_state_volume()

            futures: list[Future[HostRecord | None]] = []
            future_by_host_id: dict[HostId, Future[list[dict[str, Any]]]] = {}
            with mngr_executor(parent_cg=cg, name="modal_list_all_host_records", max_workers=32) as executor:
                # List files in the /hosts/ directory on the volume
                with log_span("Listing /hosts/ directory on state volume"):
                    try:
                        entries = volume.listdir("/hosts/")
                    except (ModalProxyNotFoundError, FileNotFoundError):
                        entries = []
                logger.debug("Found {} entries in /hosts/ on state volume", len(entries))

                for entry in entries:
                    filename = entry.path
                    # Host records are stored as hosts/<host_id>.json
                    if filename.endswith(".json"):
                        # Extract host_id from path like "hosts/host-abc.json"
                        basename = filename.rsplit("/", 1)[-1]
                        host_id_str = basename.removesuffix(".json")
                        host_id = HostId(host_id_str)
                        futures.append(executor.submit(self._read_host_record, host_id))
                        if is_including_agents:
                            future_by_host_id[host_id] = executor.submit(
                                self.list_persisted_agent_data_for_host, host_id
                            )

            result = [record for future in futures if (record := future.result()) is not None]
            logger.debug("Listed {} host record(s) from volume", len(result))
            other_result = {host_id: future.result() for host_id, future in future_by_host_id.items()}
            return result, other_result

    # FIXME: needs to be parallelized if there are many agents on a single host, pass in the concurrency group and use that if there are many entries
    def list_persisted_agent_data_for_host(self, host_id: HostId) -> list[dict[str, Any]]:
        """List persisted agent data for a stopped host.

        Agent records are stored at /hosts/{host_id}/{agent_id}.json on the state volume.
        These are persisted when a host shuts down so that mngr list can
        show agents on stopped hosts.
        """
        volume = self.get_state_volume()

        agent_records: list[dict[str, Any]] = []
        host_dir = f"/hosts/{host_id}"
        try:
            entries = volume.listdir(host_dir)
        except (ModalProxyNotFoundError, FileNotFoundError):
            # Host directory doesn't exist yet (no agents persisted for this host)
            return agent_records

        for entry in entries:
            filename = entry.path
            if filename.endswith(".json"):
                # Read the agent record
                agent_path = filename.lstrip("/")
                try:
                    content = volume.read_file(agent_path)
                except (ModalProxyNotFoundError, FileNotFoundError):
                    # File was deleted between listdir and read (TOCTOU race on distributed volume)
                    continue
                try:
                    agent_data = json.loads(content.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as e:
                    # Corrupted or partially written file. Log and skip it.
                    logger.warning("Skipped invalid agent record file {}: {}", agent_path, e)
                    continue
                else:
                    agent_records.append(agent_data)

        logger.trace("Listed agent records for host {} from volume", host_id)
        return agent_records

    def persist_agent_data(self, host_id: HostId, agent_data: Mapping[str, object]) -> None:
        """Persist agent data to the state volume.

        Called when an agent is created or its data.json is updated. Writes
        the agent data to /hosts/{host_id}/{agent_id}.json on the state volume.
        """
        agent_id = agent_data.get("id")
        if not agent_id:
            logger.warning("Cannot persist agent data without id field")
            return

        volume = self.get_state_volume()
        host_dir = f"/hosts/{host_id}"
        agent_path = f"{host_dir}/{agent_id}.json"

        # Serialize the agent data to JSON
        data = json.dumps(dict(agent_data), indent=2)

        volume.write_files({agent_path: data.encode("utf-8")})
        logger.trace("Persisted agent data to volume: {}", agent_path)

    def remove_persisted_agent_data(self, host_id: HostId, agent_id: AgentId) -> None:
        """Remove persisted agent data from the state volume.

        Called when an agent is destroyed. Removes the agent data file from
        /hosts/{host_id}/{agent_id}.json on the state volume.
        """
        volume = self.get_state_volume()
        agent_path = f"/hosts/{host_id}/{agent_id}.json"

        try:
            volume.remove_file(agent_path)
        except (ModalProxyNotFoundError, FileNotFoundError):
            # File doesn't exist, nothing to remove
            pass
        logger.trace("Removed agent data from volume: {}", agent_path)

    def _on_certified_host_data_updated(self, host_id: HostId, certified_data: CertifiedHostData) -> None:
        """Update the certified host data in the volume's host record.

        Called when the host's data.json is modified. Updates the
        certified_host_data field in the volume's host record to keep
        the volume in sync with the host.

        Reads the current host record from the volume to avoid overwriting
        any changes made by other operations (snapshots, tags, etc.).
        """
        with log_span("Updating certified host data on volume", host_id=str(host_id)):
            host_record = self._read_host_record(host_id, use_cache=False)
            if host_record is None:
                raise MngrError(f"Host record not found on volume for {host_id}")
            updated_host_record = host_record.model_copy_update(
                to_update(host_record.field_ref().certified_host_data, certified_data),
            )
            self._write_host_record(updated_host_record)

    def _get_modal_image_definition(
        self,
        base_image: str | None = None,
        dockerfile: Path | None = None,
        context_dir: Path | None = None,
        secrets: Sequence[str] = (),
        docker_build_args: Sequence[str] = (),
    ) -> ImageInterface:
        """Build a Modal image.

        If dockerfile is provided, builds from that Dockerfile with per-layer caching.
        Instructions are applied in batches, each ending at the instruction that makes
        its layer worth caching -- or at the end of the Dockerfile, for whatever trails
        the last such instruction -- so a failed build re-runs from that batch rather
        than from the start.

        Elif base_image is provided (e.g., "python:3.12-slim"), uses that as the
        base. Otherwise uses debian:bookworm-slim.

        The context_dir specifies the directory for Dockerfile COPY/ADD instructions.
        If not provided, defaults to the Dockerfile's parent directory.

        The secrets parameter is a sequence of environment variable names whose values
        will be read from the current environment and passed to the Modal image build
        process. These are available during Dockerfile RUN commands via --mount=type=secret.

        The docker_build_args parameter is a sequence of KEY=VALUE strings supplying values
        for the Dockerfile's ARG instructions, as docker build --build-arg does. For example,
        passing 'CLAUDE_CODE_VERSION=2.1.50' builds with that value for ARG CLAUDE_CODE_VERSION.

        SSH and tmux setup is handled at runtime in _start_sshd_in_sandbox to
        allow warning if these tools are not pre-installed in the base image.
        """
        modal_interface = self._modal_interface
        # Build modal secrets from environment variables
        modal_secrets = _build_modal_secrets_from_env(secrets, modal_interface)

        if dockerfile is not None:
            dockerfile_contents = dockerfile.read_text()
            effective_context_dir = context_dir if context_dir is not None else dockerfile.parent
            image = _build_image_from_dockerfile_contents(
                dockerfile_contents,
                modal_interface=modal_interface,
                context_dir=effective_context_dir,
                is_each_layer_cached=True,
                secrets=modal_secrets,
                build_args=_parse_dockerfile_build_args(dockerfile_contents, docker_build_args),
            )
        elif base_image:
            image = modal_interface.image_from_registry(base_image)
        else:
            # `debian_slim` ships pip/wheel/uv in its base (Modal's "package_tools"); a plain
            # registry image does not, and the workspace template's provision commands shell
            # out to `uv` (e.g. `uv sync --all-packages`). Install them so swapping the base
            # away from debian_slim stays behaviour-preserving.
            image = (
                modal_interface.image_from_registry(DEFAULT_BASE_IMAGE)
                .apt_install(*(pkg.package for pkg in REQUIRED_HOST_PACKAGES))
                .dockerfile_commands(["RUN pip install --no-cache-dir uv wheel"])
            )

        return image

    def _check_and_install_packages(
        self,
        sandbox: SandboxInterface,
    ) -> None:
        """Check for required packages and install if missing, with warnings.

        Uses a single shell command to check for all packages and install missing ones,
        which is faster than multiple exec calls and allows the logic to be reused
        by other providers.

        Checks for sshd, tmux, curl, rsync, and git. If any is missing, logs a warning
        and installs via apt. This allows users to pre-configure their base images
        for faster startup while supporting images without these tools.
        """
        # Build and execute the combined check-and-install command.
        # Pass the host volume mount path so host_dir is symlinked to the volume,
        # or None to create host_dir as a regular directory.
        effective_volume_mount_path = HOST_VOLUME_MOUNT_PATH if self.config.is_host_volume_created else None
        check_install_cmd = build_check_and_install_packages_command(
            str(self.host_dir),
            host_volume_mount_path=effective_volume_mount_path,
        )
        stdout = self._run_bring_up_command(sandbox, check_install_cmd, "install required packages")

        # Parse warnings from output and log them
        warnings = parse_warnings_from_output(stdout)
        for warning in warnings:
            logger.warning(warning)

    def _start_sshd_in_sandbox(
        self,
        sandbox: SandboxInterface,
        client_public_key: str,
        host_private_key: str,
        host_public_key: str,
        ssh_user: str = DEFAULT_SSH_USER,
        known_hosts: Sequence[str] | None = None,
        authorized_keys: Sequence[str] | None = None,
    ) -> None:
        """Set up SSH access and start sshd in the sandbox.

        This method handles the complete SSH setup including package installation
        (if needed), key configuration, and starting the sshd daemon.

        All setup (except starting sshd) is done via a single shell command for
        speed and to allow reuse by other providers.
        """
        with log_span("Checking for required packages"):
            # Check for required packages and install if missing
            self._check_and_install_packages(sandbox)

        with log_span("Configuring SSH and preparing sshd in sandbox", ssh_user=ssh_user):
            # Build a single combined command for all SSH setup + sshd prep to minimize round trips
            setup_parts: list[str] = [
                build_configure_ssh_command(
                    user=ssh_user,
                    client_public_key=client_public_key,
                    host_private_key=host_private_key,
                    host_public_key=host_public_key,
                ),
            ]

            if known_hosts:
                add_known_hosts_cmd = build_add_known_hosts_command(ssh_user, tuple(known_hosts))
                if add_known_hosts_cmd is not None:
                    setup_parts.append(add_known_hosts_cmd)

            if authorized_keys:
                add_authorized_keys_cmd = build_add_authorized_keys_command(ssh_user, tuple(authorized_keys))
                if add_authorized_keys_cmd is not None:
                    setup_parts.append(add_authorized_keys_cmd)

            setup_parts.append(_RESTORE_TMP_STICKY_BIT_COMMAND)

            # Ensure the logs directory exists before sshd starts writing to it
            sshd_log_path = f"{self.host_dir}/logs/sshd.log"
            setup_parts.append(f"mkdir -p '{self.host_dir}/logs'")
            setup_parts.append(f"mkdir -p '{self.host_dir}/events/logs'")

            combined_cmd = " && ".join(setup_parts)
            self._run_bring_up_command(sandbox, combined_cmd, "configure SSH in sandbox")

        with log_span("Starting sshd in sandbox"):
            # Start sshd (-D: don't detach, -E: log to file instead of syslog)
            # stdout/stderr are suppressed so Modal doesn't track them for performance/stability reasons.
            # The rest of the options come from the shared constant, so a sandbox's
            # sshd is configured identically to every other container sshd mngr starts.
            self._ssh_process = sandbox.exec(
                "/usr/sbin/sshd",
                "-D",
                *shlex.split(SSHD_START_OPTIONS),
                "-E",
                sshd_log_path,
                stdout=StreamType.DEVNULL,
                stderr=StreamType.DEVNULL,
            )

    @retry(
        wait=wait_exponential(min=1, max=5),
        stop=stop_after_attempt(3),
        retry=retry_if_exception_type(ModalProxyError),
        reraise=True,
    )
    def _get_tunnels_from_sandbox(self, sandbox: SandboxInterface, *, tunnel_timeout: int) -> dict[int, TunnelInfo]:
        """Read a running sandbox's tunnels: the SSH one and one per published port.

        ``tunnel_timeout`` is forwarded to the Modal SDK's ``tunnels()`` call
        and controls how many seconds the backend will wait for the sandbox to
        be ready before raising ``SandboxTimeoutError``.

        Retries on ModalProxyError to absorb cold-start latency.
        """
        try:
            with log_span("Waiting for the Modal sandbox's SSH tunnel", tunnel_timeout_seconds=tunnel_timeout):
                return dict(sandbox.tunnels(timeout=tunnel_timeout))
        except ModalProxyError as e:
            if _is_sandbox_timeout(e):
                raise ModalSandboxTimeoutMngrError("Sandbox failed to come online fast enough") from e
            raise

    def _wait_for_sshd(
        self, hostname: str, port: int, host_id: HostId, timeout_seconds: float = SSH_CONNECT_TIMEOUT
    ) -> None:
        """Wait for sshd to be ready to accept connections."""
        private_key_path, _ = self._get_ssh_keypair(host_id)
        wait_for_sshd_with_retry(
            hostname,
            port,
            timeout_seconds,
            private_key_path,
            username=DEFAULT_SSH_USER,
            known_hosts_path=self._known_hosts_path,
        )

    def _create_pyinfra_host(self, hostname: str, port: int, private_key_path: Path) -> PyinfraHost:
        """Create a pyinfra host with SSH connector."""
        return create_pyinfra_host(hostname, port, private_key_path, self._known_hosts_path)

    def _create_host_data_records_in_modal(
        self,
        sandbox: SandboxInterface,
        host_id: HostId,
        host_name: HostName,
        user_tags: Mapping[str, str] | None,
        config: SandboxConfig,
        host_data: CertifiedHostData,
        ssh_host: str,
        ssh_port: int,
        host_public_key: str,
    ):
        # Set sandbox tags
        sandbox_tags = self._build_sandbox_tags(
            host_id=host_id,
            name=host_name,
            user_tags=user_tags,
        )
        with log_span("Setting sandbox tags: {}", list(sandbox_tags.keys())):
            sandbox.set_tags(sandbox_tags)

        # Create and write the initial host record to the volume
        # This must happen BEFORE host.set_certified_data() because the callback
        # _on_certified_host_data_updated expects the host record to already exist
        host_record = HostRecord(
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_host_public_key=host_public_key,
            config=config,
            certified_host_data=host_data,
        )
        self._write_host_record(host_record)

    def _setup_sandbox_ssh_and_create_host(
        self,
        sandbox: SandboxInterface,
        host_id: HostId,
        host_name: HostName,
        user_tags: Mapping[str, str] | None,
        config: SandboxConfig,
        host_data: CertifiedHostData,
        known_hosts: Sequence[str] | None = None,
        authorized_keys: Sequence[str] | None = None,
    ) -> tuple[Host, str, int, str]:
        """Set up SSH in a sandbox and create a Host object.

        This helper consolidates the common logic for setting up SSH access
        after a sandbox is created, used by both create_host and start_host.

        Returns a tuple of (Host, ssh_host, ssh_port, host_public_key) so callers
        can use the SSH info for creating/updating host records.
        """

        with self.mngr_ctx.concurrency_group.make_concurrency_group("start ssh and create host") as concurrency_group:
            # For persistent apps, deploy the snapshot function and create shutdown script
            snapshot_url_future: Future[str] | None = None
            if self.config.is_persistent:
                snapshot_url_future = Future()
                if os.environ.get("MNGR_MODAL_DISABLE_SNAPSHOT_DEPLOY", "0") != "1":
                    start_mngr_thread(
                        concurrency_group=concurrency_group,
                        target=_set_result,
                        args=(
                            snapshot_url_future,
                            lambda: ensure_function_deployed(
                                "snapshot_and_shutdown", self.app_name, self.environment_name, self._modal_interface
                            ),
                        ),
                    )
                else:
                    start_mngr_thread(
                        concurrency_group=concurrency_group,
                        target=_set_result,
                        args=(
                            snapshot_url_future,
                            lambda: get_function_url(
                                "snapshot_and_shutdown", self.app_name, self.environment_name, self._modal_interface
                            ),
                        ),
                    )

            # Get SSH connection info.
            # Use the sandbox timeout as the tunnel timeout so that the tunnel
            # request waits long enough for image builds and container startup.
            tunnels = self._get_tunnels_from_sandbox(sandbox, tunnel_timeout=config.timeout)
            ssh_host, ssh_port = tunnels[CONTAINER_SSH_PORT].tcp_socket
            logger.trace("Found SSH endpoint available", ssh_host=ssh_host, ssh_port=ssh_port)
            # Every sandbox start allocates fresh tunnels, so the published endpoints
            # recorded on the host are the ones this sandbox got.
            host_data = host_data.model_copy_update(
                to_update(
                    host_data.field_ref().published_endpoints,
                    tuple(published_endpoints_from_tunnels(tunnels, config.published_ports)),
                ),
            )

            # Get SSH keypairs
            private_key_path, client_public_key = self._get_ssh_keypair(host_id)
            host_key_path, host_public_key = self._get_host_keypair(host_id)
            host_private_key = host_key_path.read_text()

            # set up all the data in modal:
            modal_ops_thread = start_mngr_thread(
                concurrency_group=concurrency_group,
                target=self._create_host_data_records_in_modal,
                args=(sandbox, host_id, host_name, user_tags, config, host_data, ssh_host, ssh_port, host_public_key),
            )

            log_client_key_configuration(
                host_id,
                self.name,
                self.mngr_ctx.get_profile_user_id(),
                client_public_key,
                tuple(authorized_keys or ()),
            )
            # Start sshd with our host key
            self._start_sshd_in_sandbox(
                sandbox,
                client_public_key,
                host_private_key,
                host_public_key,
                known_hosts=known_hosts,
                authorized_keys=authorized_keys,
            )

            # Add the host to our known_hosts file before waiting for sshd
            with log_span("Adding host to known_hosts", ssh_host=ssh_host, ssh_port=ssh_port):
                add_host_to_known_hosts(self._known_hosts_path, ssh_host, ssh_port, host_public_key, host_id=host_id)

            # Wait for sshd to be ready
            with (
                self.mngr_ctx.progress_reporter.step(
                    ProgressStepId("modal.wait_ssh"),
                    "Waiting for the sandbox's SSH",
                    CreatePhase.CREATING_HOST.step_id,
                ),
                info_span("Waiting for sshd to be ready..."),
            ):
                self._wait_for_sshd(ssh_host, ssh_port, host_id, self.config.ssh_connect_timeout)

            with log_span("Executing post-ssh operations"):
                # Create pyinfra host and connector
                pyinfra_host = self._create_pyinfra_host(ssh_host, ssh_port, private_key_path)
                connector = PyinfraConnector(pyinfra_host)

                # for latency reasons, we set this afterwards:
                true_on_updated_host_data = self._on_certified_host_data_updated

                # Create the Host object with callback for future certified data updates
                host = Host(
                    id=host_id,
                    host_name=host_name,
                    connector=connector,
                    provider_instance=self,
                    mngr_ctx=self.mngr_ctx,
                    on_updated_host_data=None,
                )
                host.connect()

                # Record BOOT activity for idle detection
                set_boot_thread = start_mngr_thread(
                    concurrency_group=concurrency_group, target=host.record_activity, args=(ActivitySource.BOOT,)
                )

                # Write the host data.json (will also update volume via callback since host record already exists)
                set_certified_data_thread = start_mngr_thread(
                    concurrency_group=concurrency_group, target=host.set_certified_data, args=(host_data,)
                )

                # then wait for them both, just a minor optimization to parallelize the writes
                set_boot_thread.join(60.0)
                set_certified_data_thread.join(60.0)

            with log_span("Waiting for deploy to finish and creating shutdown script"):
                if snapshot_url_future is not None:
                    snapshot_url = await_snapshot_endpoint_url(snapshot_url_future, self.app_name)
                    self._create_shutdown_script(host, sandbox, host_id, snapshot_url)

            # Start the activity watcher. We have to start it here because we only created the shutdown script (with the hardcoded sandbox id)
            # in the above block, thus this cannot be started any earlier.
            # Plus we really want the boot time to be written, etc, as otherwise it can be a bit racey
            with log_span("Starting activity watcher in sandbox"):
                start_activity_watcher_cmd = build_start_activity_watcher_command(
                    str(self.host_dir), host_log_dir=self._host_log_dir_str()
                )
                self._run_bring_up_command(sandbox, start_activity_watcher_cmd, "start activity watcher in sandbox")

            # Start periodic volume sync to flush writes to the host volume (only when a host volume is mounted)
            if self.config.is_host_volume_created:
                with log_span("Starting volume sync in sandbox"):
                    volume_sync_cmd = build_start_volume_sync_command(
                        HOST_VOLUME_MOUNT_PATH, str(self.host_dir), host_log_dir=self._host_log_dir_str()
                    )
                    self._run_bring_up_command(sandbox, volume_sync_cmd, "start volume sync in sandbox")

            with log_span("Waiting for modal operations to complete"):
                # something has gone horribly wrong if those operations take longer than that
                modal_ops_thread.join(timeout=2 * 60.0)

            # update the on_updated_host_data field so that future updates will be propagated to the volume:
            final_host = host.model_copy_update(
                to_update(host.field_ref().on_updated_host_data, true_on_updated_host_data),
            )

            return final_host, ssh_host, ssh_port, host_public_key

    def _host_log_dir_str(self) -> str:
        """Directory for plain-text service logs (shutdown, activity watcher, volume sync) in sandboxes."""
        return resolve_host_log_dir(str(self.host_dir), self.config.host_log_dir)

    def _create_shutdown_script(
        self,
        host: Host,
        sandbox: SandboxInterface,
        host_id: HostId,
        snapshot_url: str,
    ) -> None:
        """Create the shutdown.sh script on the host.

        The script uses curl to call the deployed snapshot_and_shutdown endpoint,
        passing the sandbox_id and host_id as JSON payload.
        """
        sandbox_id = sandbox.get_object_id()
        host_dir_str = str(host.host_dir)
        log_dir_str = self._host_log_dir_str()

        # Build the optional volume sync section for the shutdown script
        volume_sync_section = (
            (
                f"# Sync the host volume to ensure all data is flushed before snapshot\n"
                f'log "Syncing host volume before shutdown..."\n'
                f'sync {HOST_VOLUME_MOUNT_PATH} 2>/dev/null || log "Warning: host volume sync failed"\n'
            )
            if self.config.is_host_volume_created
            else ""
        )

        # Create the shutdown script content
        # The script sends a POST request to the snapshot_and_shutdown endpoint
        # It also gathers agent data from the agents directory to persist to the volume
        # The stop_reason parameter indicates why the host stopped:
        # - PAUSED: Host became idle (called by activity_watcher.sh)
        # - STOPPED: User explicitly stopped the host
        script_content = f'''#!/bin/bash
set -euo pipefail

# Auto-generated shutdown script for mngr Modal host
# This script snapshots and shuts down the host by calling the deployed Modal function
# It also gathers agent data to persist to the volume so agents show up in mngr list
#
# Usage: shutdown.sh [stop_reason]
#   stop_reason: 'PAUSED' (idle shutdown, default) or 'STOPPED' (user requested)

LOG_FILE="{log_dir_str}/shutdown.log"
mkdir -p "$(dirname "$LOG_FILE")"

log() {{
    echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG_FILE"
    echo "$*"
}}

log "=== Shutdown script started ==="
log "SNAPSHOT_URL: {snapshot_url}"
log "SANDBOX_ID: {sandbox_id}"
log "HOST_ID: {host_id}"
log "STOP_REASON: ${{1:-PAUSED}}"

SNAPSHOT_URL="{snapshot_url}"
SANDBOX_ID="{sandbox_id}"
HOST_ID="{host_id}"
HOST_DIR="{host_dir_str}"
STOP_REASON="${{1:-PAUSED}}"

# Gather agent data from all agent directories
# This creates a JSON array of agent data objects
gather_agents() {{
    local agents_dir="$HOST_DIR/agents"
    local first=true
    echo -n "["
    if [ -d "$agents_dir" ]; then
        for agent_dir in "$agents_dir"/*/; do
            if [ -f "${{agent_dir}}data.json" ]; then
                if [ "$first" = true ]; then
                    first=false
                else
                    echo -n ","
                fi
                cat "${{agent_dir}}data.json"
            fi
        done
    fi
    echo -n "]"
}}

# Build the JSON payload with agent data
log "Gathering agents..."
AGENTS=$(gather_agents)
log "Agents: $AGENTS"

{volume_sync_section}# Send the shutdown request with agent data and stop reason
# Use --max-time to prevent hanging if the endpoint is slow
log "Sending shutdown request to $SNAPSHOT_URL"
RESPONSE=$(curl -s --max-time 30 -w "\\n%{{http_code}}" -X POST "$SNAPSHOT_URL" \\
    -H "Content-Type: application/json" \\
    -d '{{"sandbox_id": "'"$SANDBOX_ID"'", "host_id": "'"$HOST_ID"'", "stop_reason": "'"$STOP_REASON"'", "agents": '"$AGENTS"'}}') || CURL_EXIT=$?
if [ -n "${{CURL_EXIT:-}}" ]; then
    log "curl request failed with exit code $CURL_EXIT"
    log "Response (if any): $RESPONSE"
    log "=== Shutdown script: curl failed, forcing shutdown ==="
{volume_sync_section}    kill -9 1
fi

HTTP_CODE=$(echo "$RESPONSE" | tail -n1)
BODY=$(echo "$RESPONSE" | sed '$d')
log "HTTP status: $HTTP_CODE"
log "Response: $BODY"
log "=== Shutdown script completed ==="
'''

        # Write the script to the host
        commands_dir = host.host_dir / "commands"
        script_path = commands_dir / "shutdown.sh"

        with log_span("Creating shutdown script at {}", script_path):
            host.write_text_file(script_path, script_content, mode="755")

    def _parse_build_args(
        self,
        build_args: Sequence[str] | None,
    ) -> SandboxConfig:
        """Parse build arguments into sandbox configuration.

        Accepts arguments in two formats:
        - Key-value: gpu=h100, cpu=2, memory=4
        - Flag style: --gpu=h100, --gpu h100

        Both formats can be mixed. Unknown arguments raise an error.
        """

        # Boolean flags that can be passed as bare words (e.g. -b offline)
        boolean_flags = {"offline"}

        # Normalize arguments: convert "key=value" to "--key=value" and
        # bare boolean flag names like "offline" to "--offline"
        normalized_args: list[str] = []
        for arg in build_args or []:
            if "=" in arg and not arg.startswith("-"):
                # Key-value format: gpu=h100 -> --gpu=h100
                normalized_args.append(f"--{arg}")
            elif not arg.startswith("-") and arg in boolean_flags:
                # Bare boolean flag: offline -> --offline
                normalized_args.append(f"--{arg}")
            else:
                normalized_args.append(arg)

        # Use argparse for robust parsing
        parser = argparse.ArgumentParser(
            prog="build_args",
            add_help=False,
            exit_on_error=False,
        )
        parser.add_argument("--gpu", type=str, default=self.config.default_gpu)
        parser.add_argument("--cpu", type=float, default=self.config.default_cpu)
        parser.add_argument("--memory", type=float, default=self.config.default_memory)
        parser.add_argument("--image", type=str, default=self.config.default_image)
        parser.add_argument("--file", type=str, default=None, dest="dockerfile")
        parser.add_argument("--timeout", type=int, default=self.config.default_sandbox_timeout)
        parser.add_argument("--region", type=str, default=self.config.default_region)
        parser.add_argument("--context-dir", type=str, default=None)
        parser.add_argument("--secret", type=str, action="append", default=[])
        parser.add_argument("--cidr-allowlist", type=str, action="append", default=[])
        parser.add_argument("--offline", action="store_true", default=False)
        parser.add_argument("--volume", type=str, action="append", default=[])
        parser.add_argument("--docker-build-arg", type=str, action="append", default=[])

        try:
            parsed, unknown = parser.parse_known_args(normalized_args)
        except argparse.ArgumentError as e:
            raise MngrError(f"Invalid build argument: {e}") from None

        if unknown:
            raise MngrError(f"Unknown build arguments: {unknown}")

        return SandboxConfig(
            gpu=parsed.gpu,
            cpu=parsed.cpu,
            memory=parsed.memory,
            image=parsed.image,
            dockerfile=parsed.dockerfile,
            timeout=parsed.timeout,
            region=parsed.region,
            context_dir=parsed.context_dir,
            secrets=tuple(parsed.secret),
            cidr_allowlist=tuple(parsed.cidr_allowlist),
            offline=parsed.offline,
            volumes=tuple(_parse_volume_spec(v) for v in parsed.volume),
            docker_build_args=tuple(parsed.docker_build_arg),
        )

    # Tag Management Helpers

    def _build_sandbox_tags(
        self,
        host_id: HostId,
        name: HostName,
        user_tags: Mapping[str, str] | None,
    ) -> dict[str, str]:
        """Build the tags dict to store on a Modal sandbox."""
        return build_sandbox_tags(host_id, name, user_tags)

    def _parse_sandbox_tags(
        self,
        tags: dict[str, str],
    ) -> tuple[HostId, HostName, dict[str, str]]:
        """Parse tags from a Modal sandbox into structured data."""
        return parse_sandbox_tags(tags)

    def _get_modal_app(self) -> AppInterface:
        """Get or create the Modal app for this provider instance.

        The app is lazily created by the modal_app manager when first needed.
        This allows basic property tests to run without Modal credentials.

        Modal output is captured at the modal_app level.

        Raises ModalProxyAuthError if Modal credentials are not configured.
        """
        return self.modal_app.app

    @contextmanager
    def _watch_build_output(
        self, dockerfile: Path | None, captured_length_before_build: int
    ) -> Generator[None, None, None]:
        """Feed the build's captured output to the step-count parser on a side thread while the build runs."""
        total_steps = count_dockerfile_instructions(dockerfile.read_text()) if dockerfile is not None else None
        watcher = ModalBuildOutputWatcher(
            read_captured_output=self.get_captured_output,
            parser=ModalBuildProgressParser(reporter=self.mngr_ctx.progress_reporter, total_steps=total_steps),
            start_offset=captured_length_before_build,
        )
        thread = start_mngr_thread(
            concurrency_group=self.mngr_ctx.concurrency_group,
            target=watcher.run_until_stopped,
            name="modal-build-progress",
            is_checked=False,
        )
        try:
            yield
        finally:
            watcher.stop()
            thread.join(_BUILD_WATCHER_JOIN_TIMEOUT_SECONDS)

    def get_captured_output(self) -> str:
        """Get all captured Modal output for this provider instance.

        Returns the contents of the output buffer that has been capturing Modal
        logs since the app was created. This can be used to detect build failures
        or other issues by inspecting the captured output.

        Returns an empty string if no app has been created yet.
        """
        return self.modal_app.get_captured_output()

    def _collect_build_log(self, error: ModalProxyError | MngrError, build_attempt: _ImageBuildAttempt | None) -> str:
        """Assemble the build output to report for a host that failed to come up.

        Modal's live log stream is best-effort: when its build-failure result
        beats the stream, nothing is streamed and the user is told only that
        "Image build for <id> failed", with no sign of which line of their
        Dockerfile broke. Ask Modal for the failing layer's output in exactly
        that case -- fetching a build that did stream would only print it back
        a second time.
        """
        captured_output = self.get_captured_output()
        if not isinstance(error, ModalProxyImageBuildError) or build_attempt is None:
            return captured_output
        if build_attempt.has_streamed_into(captured_output):
            return captured_output
        with log_span("Fetching build logs for a failed build that Modal never streamed"):
            try:
                fetched_build_log = build_attempt.image.fetch_build_logs()
            except ModalProxyError as fetch_error:
                # Explaining the failure must never displace it.
                logger.warning("Could not fetch the failed build's logs from Modal: {}", fetch_error)
                return ""
        if not fetched_build_log:
            logger.warning("Modal has no build output for the failed image build")
        return fetched_build_log

    def _list_all_sandboxes_for_app(self, app: AppInterface) -> list[SandboxInterface]:
        """
        Caches the list of all sandboxes currently running for this app so that we're not constantly polling modal

        Because this is cached, you MUST call reset_caches() if you want to see a new sandbox come online.
        """
        with self._cache_lock:
            if self._full_sandbox_list_cache is not None:
                return self._full_sandbox_list_cache
            self._full_sandbox_list_cache = self._modal_interface.sandbox_list(app_id=app.get_app_id())
            return self._full_sandbox_list_cache

    def _lookup_sandbox_by_host_id_once(self, host_id: HostId) -> SandboxInterface | None:
        """Perform a single lookup of a sandbox by host_id tag.

        This is a helper for _find_sandbox_by_host_id that does not retry.
        If the sandbox is found, it is appended to result_container and True is returned.
        Otherwise, returns False.
        """
        app = self._get_modal_app()
        # FOLLOWUP: Unfortunately, Modal's tag-based filtering via Sandbox.list(tags={...}) has a
        # bug on their side. We are waiting on Modal to respond before we can use it. Once fixed,
        # this should be:
        #     for sandbox in self._modal_interface.sandbox_list(app_id=app.get_app_id(), tags={TAG_HOST_ID: str(host_id)}):
        #         return sandbox
        #     return None
        for sandbox in self._list_all_sandboxes_for_app(app):
            if sandbox.get_tags().get(TAG_HOST_ID) == str(host_id):
                return sandbox
        return None

    def _cache_sandbox(self, host_id: HostId, name: HostName, sandbox: SandboxInterface) -> None:
        """Cache a sandbox by host_id and name for fast lookup.

        Also invalidates the full sandbox list cache so that subsequent
        discover_hosts calls will see the new sandbox.
        """
        self._sandbox_cache_by_id[host_id] = sandbox
        self._sandbox_cache_by_name[name] = sandbox
        self._full_sandbox_list_cache = None

    def _uncache_sandbox(self, host_id: HostId, name: HostName | None = None) -> None:
        """Remove a sandbox from the caches.

        Also invalidates the full sandbox list cache so that subsequent
        discover_hosts calls reflect the removal.
        """
        self._sandbox_cache_by_id.pop(host_id, None)
        if name is not None:
            self._sandbox_cache_by_name.pop(name, None)
        self._full_sandbox_list_cache = None

    def _uncache_host(self, host_id: HostId) -> None:
        """Remove a host from the host cache.

        This should be called when a host transitions state (e.g., from online to offline
        or vice versa) to ensure the next lookup returns the correct host type.
        """
        self._evict_cached_host(host_id)

    def reset_caches(self) -> None:
        """Reset all caches on this instance.

        This is primarily used for discovery streaming, where we need to actually see new data, and for
        test isolation to ensure a clean state between tests
        """
        self._sandbox_cache_by_id.clear()
        self._sandbox_cache_by_name.clear()
        for host_id in list(self._host_by_id_cache):
            self._evict_cached_host(host_id)
        self._host_record_cache_by_id.clear()
        self._full_sandbox_list_cache = None

    def _find_sandbox_by_host_id(
        self, host_id: HostId, timeout: float = 5.0, poll_interval: float = 1.0
    ) -> SandboxInterface | None:
        """Find a Modal sandbox by its mngr host_id tag."""
        # Check cache first - this avoids eventual consistency issues for recently created sandboxes
        if host_id in self._sandbox_cache_by_id:
            sandbox = self._sandbox_cache_by_id[host_id]
            logger.trace("Found sandbox in cache for host_id={}", host_id)
            return sandbox

        # Fall back to querying Modal's API
        return self._lookup_sandbox_by_host_id_once(host_id)

    def _lookup_sandbox_by_name_once(self, name: HostName) -> SandboxInterface | None:
        """Perform a single lookup of a sandbox by host_name tag."""
        app = self._get_modal_app()
        # FOLLOWUP: Same Modal tag-filtering bug as _lookup_sandbox_by_host_id_once.
        # Once fixed, this should use tags={TAG_HOST_NAME: str(name)} in sandbox_list.
        for sandbox in self._list_all_sandboxes_for_app(app):
            if sandbox.get_tags().get(TAG_HOST_NAME) == str(name):
                return sandbox
        return None

    def _find_sandbox_by_name(
        self, name: HostName, timeout: float = 5.0, poll_interval: float = 1.0
    ) -> SandboxInterface | None:
        """Find a Modal sandbox by its mngr host_name tag.

        First checks the local cache (populated when sandboxes are created), then
        falls back to querying Modal's API. The cache avoids Modal's eventual
        consistency issues for recently created sandboxes.

        The app_id identifies the app within its environment, so sandboxes created
        in that app's environment will be found via app_id alone.

        Due to Modal's eventual consistency, tags may not be immediately visible
        after a sandbox is created. This method polls for the sandbox with delays
        to handle this race condition when the sandbox isn't in the cache.
        """
        # Check cache first - this avoids eventual consistency issues for recently created sandboxes
        if name in self._sandbox_cache_by_name:
            sandbox = self._sandbox_cache_by_name[name]
            logger.trace("Found sandbox in cache for name={}", name)
            return sandbox

        # Fall back to querying Modal's API
        return self._lookup_sandbox_by_name_once(name)

    def _list_sandboxes(self) -> list[SandboxInterface]:
        """List all Modal sandboxes managed by this mngr provider instance.

        The app_id identifies the app within its environment, so sandboxes created
        in that app's environment will be found via app_id alone.
        """
        app = self._get_modal_app()
        sandboxes: list[SandboxInterface] = []
        for sandbox in self._list_all_sandboxes_for_app(app):
            tags = sandbox.get_tags()
            if TAG_HOST_ID in tags:
                sandboxes.append(sandbox)

        logger.trace("Listed all mngr sandboxes for app={} in env={}", self.app_name, self.environment_name)
        return sandboxes

    def _create_host_from_sandbox(
        self,
        sandbox: SandboxInterface,
        host_record: HostRecord | None = None,
    ) -> Host | None:
        """Create a Host object from a Modal sandbox.

        This reads host metadata from the volume and adds the host key to
        known_hosts for the sandbox's SSH endpoint, enabling SSH connections
        to succeed without host key verification prompts.

        The Host is configured with a callback to sync certified data changes
        back to the volume, ensuring operations like snapshot creation persist
        their metadata.

        Returns None if the host record doesn't exist on the volume.
        """
        # FIXME: technically this method can fail if the sandbox goes offline right then, we should return None and warn here
        tags = sandbox.get_tags()
        host_id, name, user_tags = self._parse_sandbox_tags(tags)

        with trace_span("Everything else for {}", host_id, _is_trace_span_enabled=False):
            # Read host metadata from the volume
            if host_record is None:
                with trace_span("Reading host record again pointlessly {}", host_id, _is_trace_span_enabled=False):
                    host_record = self._read_host_record(host_id, use_cache=False)
                    if host_record is None:
                        logger.warning("Skipped sandbox {}: no host record on volume", sandbox.get_object_id())
                        return None

            # Failed hosts don't have SSH info and can't be connected to
            if host_record.ssh_host is None or host_record.ssh_port is None or host_record.ssh_host_public_key is None:
                logger.warning(
                    "Skipped sandbox {}: host record missing SSH info (likely failed host)", sandbox.get_object_id()
                )
                return None

            # Reuse the cached Host if SSH details have not changed
            cached = self._host_by_id_cache.get(host_id)
            if isinstance(cached, Host):
                cached_name = cached.connector.name
                cached_port = cached.connector.host.data.get("ssh_port")
                if cached_name == host_record.ssh_host and cached_port == host_record.ssh_port:
                    return cached

            # Add the sandbox's host key to known_hosts so SSH connections will work
            with trace_span("Adding to known hosts {}", host_id, _is_trace_span_enabled=False):
                add_host_to_known_hosts(
                    self._known_hosts_path,
                    host_record.ssh_host,
                    host_record.ssh_port,
                    host_record.ssh_host_public_key,
                    host_id=host_id,
                )

            with trace_span("Creating pyinfra {}", host_id, _is_trace_span_enabled=False):
                private_key_path, _ = self._get_ssh_keypair(host_id)
                pyinfra_host = self._create_pyinfra_host(
                    host_record.ssh_host,
                    host_record.ssh_port,
                    private_key_path,
                )
                connector = PyinfraConnector(pyinfra_host)

            return Host(
                id=host_id,
                host_name=HostName(host_record.certified_host_data.host_name),
                connector=connector,
                provider_instance=self,
                mngr_ctx=self.mngr_ctx,
                on_updated_host_data=lambda callback_host_id, certified_data: self._on_certified_host_data_updated(
                    callback_host_id, certified_data
                ),
            )

    def _create_host_from_host_record(
        self,
        host_record: HostRecord,
    ) -> OfflineHost:
        """Create an OfflineHost object from a host record (for stopped hosts).

        This is used when there is no running sandbox but the host record
        exists on the volume. The OfflineHost provides read-only access to
        stored host data without SSH connectivity.

        The certified_host_data is populated with information available from
        the host record.
        """
        host_id = HostId(host_record.certified_host_data.host_id)
        return make_readable_offline_host(
            OfflineHost(
                id=host_id,
                certified_host_data=host_record.certified_host_data,
                provider_instance=self,
                mngr_ctx=self.mngr_ctx,
                on_updated_host_data=lambda callback_host_id, certified_data: self._on_certified_host_data_updated(
                    callback_host_id, certified_data
                ),
            )
        )

    # Name Uniqueness

    def _check_host_name_is_unique(self, name: HostName) -> None:
        """Check that no non-destroyed host on this provider already uses the given name."""
        with log_span("Checking host name uniqueness for {}", name):
            host_records, _agent_data = self._list_all_host_and_agent_records(
                cg=self.mngr_ctx.concurrency_group, is_including_agents=False
            )
            running_host_ids = self._list_running_host_ids(cg=self.mngr_ctx.concurrency_group)

        check_host_name_is_unique(self.name, name, host_records, running_host_ids)

    # Core Lifecycle Methods

    @handle_modal_auth_error
    def create_host(
        self,
        name: HostName,
        image: ImageReference | None = None,
        tags: Mapping[str, str] | None = None,
        build_args: Sequence[str] | None = None,
        start_args: Sequence[str] | None = None,
        lifecycle: HostLifecycleOptions | None = None,
        known_hosts: Sequence[str] | None = None,
        authorized_keys: Sequence[str] | None = None,
        snapshot: SnapshotName | None = None,
        published_ports: Sequence[PublishedPortDeclaration] | None = None,
    ) -> Host:
        """Create a new Modal sandbox host.

        If snapshot is provided, the host is created from the snapshot image
        instead of building a new one. Published ports become sandbox tunnels
        (TCP only; a UDP declaration fails here, before any sandbox exists).
        """
        declarations = tuple(published_ports or ())
        reject_udp_declarations(self.name, declarations)
        reject_sshd_port_declarations(self.name, declarations, CONTAINER_SSH_PORT)
        # Generate host ID
        host_id = HostId.generate()

        if start_args:
            # someday we can allow this by understanding if these result in a different configuration for the sandbox,
            # and if so, first building, then snapshotting, then starting a second sandbox from that snapshot
            # (with the right start args for that second sandbox)
            raise NotImplementedError(
                "separate start_args are not yet supported for Modal provider: use build_args instead"
            )

        # Check that no existing host already uses this name
        # FOLLOWUP: this check is not atomic -- a race condition exists where two concurrent
        # create_host calls could both pass the check and create hosts with the same name.
        # We will need some kind of locking (e.g. a volume-based lock file) to prevent this.
        self._check_host_name_is_unique(name)

        logger.info("Creating host {} in {} ...", name, self.name)

        # Parse build arguments (including --file if specified)
        parsed_config = self._parse_build_args(build_args)
        config = parsed_config.model_copy_update(
            to_update(parsed_config.field_ref().published_ports, declarations),
        )
        base_image = str(image) if image else config.image
        dockerfile_path = Path(config.dockerfile) if config.dockerfile else None
        context_dir_path = Path(config.context_dir) if config.context_dir else None

        if not base_image and not dockerfile_path and snapshot is None:
            logger.warning(
                "No image or Dockerfile specified -- building from the default base image {} plus "
                "mngr's required host packages. Consider using your own Dockerfile "
                "(-b --file=<path>) to include your project's dependencies for faster startup.",
                DEFAULT_BASE_IMAGE,
            )

        build_attempt: _ImageBuildAttempt | None = None
        try:
            # Get or create the Modal app (uses singleton pattern with context manager)
            with log_span("Getting Modal app", app_name=self.app_name):
                app = self._get_modal_app()

            if snapshot is not None:
                # Use the snapshot image instead of building
                with log_span("Loading Modal image from snapshot {}", str(snapshot)):
                    modal_image = self._modal_interface.image_from_id(str(snapshot))
            else:
                # Prepare the Modal image definition (lazy -- does not trigger a remote build)
                with log_span("Preparing Modal image definition"):
                    modal_image = self._get_modal_image_definition(
                        base_image, dockerfile_path, context_dir_path, config.secrets, config.docker_build_args
                    )

                # Eagerly trigger the image build so we can measure build time separately from sandbox creation
                build_attempt = _ImageBuildAttempt(
                    image=modal_image, captured_length_before_build=len(self.get_captured_output())
                )
                with (
                    self.mngr_ctx.progress_reporter.step(
                        MODAL_BUILD_STEP, "Building the image", CreatePhase.CREATING_HOST.step_id
                    ),
                    log_span("Building Modal image"),
                    self._watch_build_output(dockerfile_path, build_attempt.captured_length_before_build),
                ):
                    modal_image.build(app)

            # Build volume mounts from build args
            sandbox_volumes = _build_modal_volumes(config.volumes, self.environment_name, self._modal_interface)

            # Add the persistent host volume so all host_dir data is preserved (if enabled)
            if self.config.is_host_volume_created:
                with log_span("Ensuring host volume for {}", host_id):
                    sandbox_volumes[HOST_VOLUME_MOUNT_PATH] = self._build_host_volume(host_id)

            sandbox = self._create_running_sandbox(image=modal_image, app=app, config=config, volumes=sandbox_volumes)
        except (ModalProxyError, MngrError) as e:
            # On failure, save a failed host record so the user can see what happened
            failure_reason = str(e)
            build_log = self._collect_build_log(e, build_attempt)
            logger.error("Host creation failed: {}", failure_reason)
            self._save_failed_host_record(
                host_id=host_id,
                host_name=name,
                tags=tags,
                failure_reason=failure_reason,
                build_log=build_log,
            )
            if isinstance(e, ModalProxyRemoteError):
                raise MngrError(f"Failed to create Modal sandbox: {e}\n{build_log}") from None
            elif isinstance(e, ModalProxyInvalidError):
                # An invalid argument (e.g. a non-existent --snapshot image id) is a
                # user/config error, not an internal bug. Surface it as a clean
                # MngrError so the CLI prints a single-line message instead of
                # dumping a raw Python traceback.
                raise MngrError(f"Failed to create Modal host: {e}") from None
            else:
                raise

        # Cache the sandbox for fast lookup (avoids Modal's eventual consistency issues)
        self._cache_sandbox(host_id, name, sandbox)

        lifecycle_options = lifecycle if lifecycle is not None else HostLifecycleOptions()
        activity_config = lifecycle_options.to_activity_config(
            default_idle_timeout_seconds=self.config.default_idle_timeout,
            default_idle_mode=self.config.default_idle_mode,
            default_activity_sources=self.config.default_activity_sources,
        )

        # Store full host metadata on the volume for persistence
        # Note: max_host_age is the sandbox timeout (without the buffer we added to modal_timeout)
        # so the activity watcher can trigger a clean shutdown before Modal's hard kill
        now = datetime.now(timezone.utc)
        host_data = CertifiedHostData(
            idle_timeout_seconds=activity_config.idle_timeout_seconds,
            activity_sources=activity_config.activity_sources,
            max_host_age=config.timeout,
            host_id=str(host_id),
            host_name=str(name),
            user_tags=dict(tags) if tags else {},
            snapshots=[],
            tmux_session_prefix=self.mngr_ctx.config.prefix,
            created_at=now,
            updated_at=now,
        )

        # Mint this host's own client + host keypairs up front. A clone
        # (create_host --snapshot) lands here with a fresh host_id, so it mints
        # fresh keypairs rather than inheriting the source host's.
        load_or_create_per_host_client_keypair(self._keys_dir, host_id, MODAL_SSH_KEY_NAME, MODAL_KNOWN_HOSTS_NAME)
        load_or_create_per_host_host_keypair(self._keys_dir, host_id, MODAL_HOST_KEY_NAME)

        # Set up SSH and create host object using shared helper
        with log_span("Setting up SSH and creating Host object for {}", host_id):
            host, ssh_host, ssh_port, host_public_key = self._setup_sandbox_ssh_and_create_host(
                sandbox=sandbox,
                host_id=host_id,
                host_name=name,
                user_tags=tags,
                config=config,
                host_data=host_data,
                known_hosts=known_hosts,
                authorized_keys=authorized_keys,
            )

        return host

    def on_agent_created(self, agent: AgentInterface, host: OnlineHostInterface) -> None:
        # Optionally create an initial snapshot based on config
        # When enabled, this ensures the host can be restarted even after a hard kill
        if self.config.is_snapshotted_after_create:
            with info_span("Creating initial snapshot for host...", host_id=str(host.id)):
                sandbox = self._find_sandbox_by_host_id(host.id)
                assert sandbox is not None, "Sandbox must exist for online host"
                self._create_initial_snapshot(sandbox, host)

    @handle_modal_auth_error
    def stop_host(
        self,
        host: HostInterface | HostId,
        create_snapshot: bool = True,
        timeout_seconds: float = 60.0,
    ) -> None:
        """Stop a Modal sandbox.

        Note: Modal sandboxes cannot be stopped and resumed - they can only be
        terminated. If create_snapshot is True (the default), a snapshot is
        created before termination to allow the host to be restarted later.
        """
        host_id = host.id if isinstance(host, HostInterface) else host
        logger.info("Stopping (terminating) Modal sandbox: {}", host_id)

        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox and create_snapshot:
            try:
                with log_span("Creating snapshot before termination", host_id=str(host_id)):
                    self.create_snapshot(host, SnapshotName("stop"))
            except (MngrError, ModalProxyError) as e:
                logger.warning("Failed to create snapshot before termination: {}", e)

        # Disconnect SSH after snapshot but before termination
        if isinstance(host, Host):
            host.disconnect()
        self._evict_cached_host(host_id)

        if sandbox:
            try:
                sandbox.terminate()
            except ModalProxyError as e:
                # Do NOT swallow this: a failed terminate means the Modal sandbox is
                # still running (a billing orphan). Swallowing it would let destroy_host
                # report success and the UI spin on "Destroying...". Surface it so the
                # caller (destroy_host records a CleanupFailure; `mngr stop`/`destroy`
                # exits non-zero) sees the failure. We deliberately raise *before*
                # writing stop_reason=STOPPED and clearing caches, since the host is
                # not actually stopped.
                logger.warning("Error terminating sandbox: {}", e)
                raise ModalMngrError(f"Failed to terminate sandbox for host {host_id}: {e}") from e
        else:
            logger.debug("Failed to find sandbox (may already be terminated)", host_id=str(host_id))

        # Record stop_reason=STOPPED to distinguish user-initiated stops from idle pauses
        # Note that we are explicitly avoiding going through the normal host.set_certified_data(host_data) call here
        # because A) we *don't* want to save this into the host record on the host, so that it makes more sense when it
        # is eventually started again, and B) this is a small optimization so that we don't need to get the host
        # record twice, since we use it to figure out the name below as well
        host_record = self._read_host_record(host_id, use_cache=False)
        if host_record is not None:
            updated_certified_data = host_record.certified_host_data.model_copy_update(
                to_update(host_record.certified_host_data.field_ref().stop_reason, HostState.STOPPED.value),
                to_update(host_record.certified_host_data.field_ref().updated_at, datetime.now(timezone.utc)),
            )
            self._write_host_record(
                host_record.model_copy_update(
                    to_update(host_record.field_ref().certified_host_data, updated_certified_data),
                )
            )

        # Remove from all caches since the sandbox is now terminated
        # Read host record to get the name for cache cleanup (re-read in case it was just updated)
        host_name = HostName(host_record.certified_host_data.host_name) if host_record else None
        self._uncache_sandbox(host_id, host_name)
        # Also invalidate host cache so next lookup returns an OfflineHost
        self._uncache_host(host_id)

    @handle_modal_auth_error
    def start_host(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId | None = None,
    ) -> Host:
        """Start a stopped host, optionally restoring from a specific snapshot.

        If the sandbox is still running, returns the existing host. If the
        sandbox has been terminated, creates a new sandbox from a snapshot.
        When snapshot_id is provided, that specific snapshot is used. When
        snapshot_id is None, the most recent snapshot is automatically used.

        Note: For a host to be restartable, it must have at least one snapshot.
        Snapshots are created in two cases:
        1. During host creation if is_snapshotted_after_create=True (default)
        2. During stop_host() if create_snapshot=True (default)

        If neither snapshot was created (e.g., is_snapshotted_after_create=False
        and the sandbox was hard-killed), this method raises NoSnapshotsModalMngrError.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        # If the sandbox is still running, return it. A just-terminated sandbox
        # can linger in Sandbox.list under Modal's V2 Sandbox backend, so confirm it is
        # actually alive (poll() reports the authoritative state) rather than
        # trusting list-presence -- otherwise a stopped or hard-killed host is
        # mistaken for running and this returns early, skipping the snapshot
        # restore below (its stop_reason clear and its no-snapshot check).
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None and sandbox.poll() is None:
            host_obj = self._create_host_from_sandbox(sandbox)
            if host_obj is not None:
                if snapshot_id is not None:
                    logger.warning(
                        "Sandbox {} is still running; ignoring snapshot_id parameter. "
                        "Stop the host first to restore from a snapshot.",
                        host_id,
                    )
                return host_obj

        # Sandbox is not running - restore from snapshot
        # First check if this is a failed host (can't be started)
        host_record = self._read_host_record(host_id, use_cache=False)
        if host_record is not None and host_record.certified_host_data.failure_reason is not None:
            raise MngrError(
                f"Host {host_id} failed during creation and cannot be started. "
                f"Reason: {host_record.certified_host_data.failure_reason}"
            )

        # If no snapshot_id provided, use the most recent snapshot
        if snapshot_id is None:
            # Load host record to get available snapshots
            if host_record is None:
                raise HostNotFoundError(self.name, host_id)

            if not host_record.certified_host_data.snapshots:
                raise NoSnapshotsModalMngrError(
                    f"Modal sandbox {host_id} is not running and has no snapshots. "
                    "Cannot restart. Create a new host instead."
                )

            # Use the most recent snapshot (sorted by created_at descending). The
            # initial snapshot (taken after agent creation, so it carries the agent)
            # is a valid restore point; a graceful stop/pause leaves a newer one that
            # is used in preference.
            sorted_snapshots = sorted(
                host_record.certified_host_data.snapshots, key=lambda s: s.created_at, reverse=True
            )
            snapshot_id = SnapshotId(sorted_snapshots[0].id)
            logger.info("Using most recent snapshot for restart", snapshot_id=str(snapshot_id))

        # Load host record from volume
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        # Find the snapshot in the host record
        snapshot_data: SnapshotRecord | None = None
        for snap in host_record.certified_host_data.snapshots:
            if snap.id == str(snapshot_id):
                snapshot_data = snap
                break

        if snapshot_data is None:
            raise SnapshotNotFoundError(self.name, snapshot_id)

        # The snapshot id is the Modal image ID
        modal_image_id = snapshot_data.id
        logger.info("Restoring Modal sandbox from snapshot", host_id=str(host_id), snapshot_id=str(snapshot_id))

        # Use configuration from host record
        config = host_record.config
        if config is None:
            raise MngrError(
                f"Host {host_id} has no configuration and cannot be started. "
                "This may indicate the host was never fully created."
            )
        host_name = HostName(host_record.certified_host_data.host_name)
        user_tags = host_record.certified_host_data.user_tags

        # Create the image reference from the snapshot (the id IS the Modal image ID)
        with log_span("Creating sandbox from snapshot image", image_id=modal_image_id):
            modal_image = self._modal_interface.image_from_id(modal_image_id)

            # Get or create the Modal app
            app = self._get_modal_app()

            # Build volume mounts from the stored config
            sandbox_volumes = _build_modal_volumes(config.volumes, self.environment_name, self._modal_interface)

            # Re-attach the persistent host volume (if enabled)
            if self.config.is_host_volume_created:
                sandbox_volumes[HOST_VOLUME_MOUNT_PATH] = self._build_host_volume(host_id)

            new_sandbox = self._create_running_sandbox(
                image=modal_image, app=app, config=config, volumes=sandbox_volumes
            )
        logger.info("Created sandbox from snapshot", sandbox_id=new_sandbox.get_object_id())

        # Cache the sandbox for fast lookup (avoids Modal's eventual consistency issues)
        self._cache_sandbox(host_id, host_name, new_sandbox)
        # Invalidate any cached OfflineHost so we return the new online Host
        self._uncache_host(host_id)

        # Clear stop_reason on resume. When a sandbox is shut down, the shutdown path
        # persists stop_reason into the host record -- PAUSED for a graceful idle/timeout
        # shutdown (activity_watcher.sh -> shutdown.sh), STOPPED for an explicit
        # ``mngr stop``. We are now booting a fresh sandbox from that record's snapshot,
        # so the host is running again and that stale reason must be cleared: otherwise
        # state derivation keeps reporting the host as PAUSED/STOPPED, and if it later
        # hard-crashes it is mis-derived as PAUSED/STOPPED (never GC'd, wrongly offering a
        # Resume control) instead of CRASHED. The setup helper below persists this cleared
        # data to both the host record and the host's data.json, mirroring mngr_lima's restart.
        restored_host_data = host_record.certified_host_data.model_copy_update(
            to_update(host_record.certified_host_data.field_ref().stop_reason, None),
        )

        # Set up SSH and create host object using shared helper
        restored_host, ssh_host, ssh_port, host_public_key = self._setup_sandbox_ssh_and_create_host(
            sandbox=new_sandbox,
            host_id=host_id,
            host_name=host_name,
            user_tags=user_tags,
            config=config,
            host_data=restored_host_data,
        )

        # Cache the new online host
        self._evict_cached_host(host_id, replacement=restored_host)

        return restored_host

    @handle_modal_auth_error
    def destroy_host(self, host: HostInterface | HostId) -> None:
        """Destroy a Modal sandbox permanently.

        Snapshot records are intentionally preserved so that gc_snapshots can
        age-gate their deletion (keeping them around for recovery via
        ``mngr create --snapshot``).  The host is marked DESTROYED via
        stop_reason so the state derivation returns DESTROYED even when
        snapshot records still exist.

        Best-effort: each teardown step is attempted, and a real failure (a
        resource that exists but could not be removed) is recorded and raised as a
        ``CleanupFailedGroup`` rather than aborting or being silently swallowed. A
        resource that was already gone (``ModalProxyNotFoundError``) is benign. See
        specs/cleanup-error-aggregation.md.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        with collecting_cleanup_failures() as failures:
            # Terminate the sandbox (without creating a snapshot since we're destroying).
            # An already-gone sandbox is benign; any other Modal error leaves it behind.
            try:
                self.stop_host(host, create_snapshot=False)
            except ModalProxyNotFoundError:
                # Sandbox already gone -- benign.
                pass
            except (ModalProxyError, ModalMngrError) as e:
                # ModalProxyInvalidError / ModalProxyInternalError and any other Modal
                # failure mean the resource may still exist. stop_host now wraps a failed
                # terminate in a ModalMngrError (rather than swallowing it) so a billing
                # orphan is recorded here instead of being reported as a successful destroy.
                logger.warning("Failed to terminate sandbox for host {}: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                        message=f"failed to terminate sandbox for host {host_id}: {e}",
                        host_id=host_id,
                    )
                )

            # Remove the agent records from the state volume. A missing record is
            # benign; any other Modal error leaves the records behind.
            try:
                self._destroy_agents_on_host(host_id)
            except ModalProxyNotFoundError:
                pass
            except ModalProxyError as e:
                logger.warning("Failed to remove agent records for host {}: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                        message=f"failed to remove agent records for host {host_id}: {e}",
                        host_id=host_id,
                    )
                )

            # Mark the host record DESTROYED. A failure here leaves the record inconsistent.
            try:
                self._mark_host_destroyed(host_id)
            except (ModalProxyError, MngrError) as e:
                logger.warning("Failed to mark host {} destroyed: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.OTHER,
                        message=f"failed to mark host {host_id} destroyed: {e}",
                        host_id=host_id,
                    )
                )

            # FOLLOWUP: once Modal enables deleting Images, this will be the place to do it
            if self.config.is_host_volume_created:
                try:
                    self._delete_host_volume(host_id)
                except CleanupFailedGroup as group:
                    collect_cleanup_failures(failures, group)

    @handle_modal_auth_error
    def delete_host(self, host: HostInterface) -> None:
        self._destroy_agents_on_host(host.id)
        self._delete_host_record(host.id)
        # Forget the host's pins (dead-endpoint GC) and its per-host keypairs;
        # both are useless once the host is permanently deleted. Benign local
        # cleanup past the point of no return (the record is gone), so an OS
        # error must not fail the deletion or abort the GC sweep.
        if has_host_key_store(self._known_hosts_path):
            try:
                remove_host_key_record(self._known_hosts_path, host.id)
            except OSError as e:
                logger.trace("Failed to clean up host-key store for {}: {}", self._known_hosts_path, e)
        shutil.rmtree(per_host_key_dir(self._keys_dir, host.id), ignore_errors=True)
        if self.config.is_host_volume_created:
            # delete_host returns None per the interface; a volume that could not be removed
            # is surfaced through destroy_host, not here (GC calls delete_host after the grace
            # period and must not abort the sweep). Log and swallow the CleanupFailedGroup.
            try:
                self._delete_host_volume(host.id)
            except CleanupFailedGroup as group:
                logger.warning("Cleanup left resources behind while deleting host {}: {}", host.id, group)

    def _delete_host_volume(self, host_id: HostId) -> None:
        """Delete the persistent host volume.

        A real cleanup failure (a volume that exists but could not be deleted) is
        raised as a ``CleanupFailedGroup``. An already-deleted volume is benign and
        produces no failure. See specs/cleanup-error-aggregation.md.
        """
        host_volume_name = self._get_host_volume_name(host_id)
        with collecting_cleanup_failures() as failures:
            try:
                self._modal_interface.volume_delete(host_volume_name, environment_name=self.environment_name)
                logger.debug("Deleted host volume: {}", host_volume_name)
            except ModalProxyNotFoundError:
                logger.trace("Host volume {} already deleted", host_volume_name)
            except (ModalProxyInvalidError, ModalProxyTransientError) as e:
                logger.warning("Failed to delete host volume {}: {}", host_volume_name, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                        message=f"failed to delete host volume {host_volume_name}: {e}",
                        host_id=host_id,
                    )
                )

    def on_connection_error(self, host_id: HostId) -> None:
        """Remove all caches if we notice a connection to the host fail"""
        host_record = self._host_record_cache_by_id.get(host_id)
        if host_record is not None:
            host_name = HostName(host_record.certified_host_data.host_name)
            self._sandbox_cache_by_name.pop(host_name, None)
        self._sandbox_cache_by_id.pop(host_id, None)
        self._evict_cached_host(host_id)
        self._host_record_cache_by_id.pop(host_id, None)

    # Discovery Methods

    def to_offline_host(self, host_id: HostId) -> OfflineHost:
        host_record = self._read_host_record(host_id)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        return self._create_host_from_host_record(host_record)

    @handle_modal_auth_error
    def get_host(
        self,
        host: HostId | HostName,
    ) -> HostInterface:
        return self._get_host(host)

    def _get_host(
        self,
        host: HostId | HostName,
        host_record: HostRecord | None = None,
    ) -> HostInterface:
        """Get a host by ID or name.

        First tries to find a running sandbox. If not found, falls back to
        the host record on the volume (for stopped hosts).

        Allows you to pass in the HostRecord if you know if (an optimization so that it doesnt need to be loaded again)
        """
        if isinstance(host, HostId) and host in self._host_by_id_cache:
            return self._host_by_id_cache[host]

        host_obj: HostInterface | None = None
        if isinstance(host, HostId):
            # Try to find a running sandbox first
            with trace_span("Finding sandbox for {}", host, _is_trace_span_enabled=False):
                sandbox = self._find_sandbox_by_host_id(host)
            if sandbox is not None:
                with trace_span("Creating host object from sandbox for {}", host, _is_trace_span_enabled=False):
                    host_obj = self._create_host_from_sandbox(sandbox, host_record)

            if host_obj is None:
                # No sandbox or couldn't connect - try host record (for stopped hosts)
                host_record = self._read_host_record(host)
                if host_record is not None:
                    host_obj = self._create_host_from_host_record(host_record)
        else:
            # If it's a HostName, search by name
            sandbox = self._find_sandbox_by_name(host)
            if sandbox is not None:
                host_obj = self._create_host_from_sandbox(sandbox)

            # No sandbox or couldn't connect - search host records by name (for stopped hosts)
            if host_obj is None:
                for host_record in self._list_all_host_records(cg=self.mngr_ctx.concurrency_group):
                    if host_record.certified_host_data.host_name == str(host):
                        host_obj = self._create_host_from_host_record(host_record)

        # finally save to the cache and return
        if host_obj is not None:
            self._evict_cached_host(host_obj.id, replacement=host_obj)
            return host_obj
        # or raise:
        else:
            raise HostNotFoundError(self.name, host)

    @handle_modal_auth_error
    def discover_hosts(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> list[DiscoveredHost]:
        """Discover all Modal sandbox hosts, including stopped ones.

        Returns hosts in three states:
        - RUNNING: has an active sandbox
        - STOPPED: no sandbox but has snapshots (can be restarted)
        - DESTROYED: no sandbox and no snapshots (only if include_destroyed=True)

        If a ConcurrencyGroup is provided, it will be used for parallel fetching of
        sandboxes and host records, which is safer for concurrent operations.
        """

        hosts: list[HostInterface] = []
        # Track the host state determined during discovery so we don't need to
        # call h.get_state() (which would SSH into the host) at the end.
        discovery_state: dict[HostId, HostState] = {}
        # Track host names from records / sandbox tags so we don't need to call
        # h.get_name() (which would SSH into the host to read certified data) at the end.
        host_name_by_id: dict[HostId, HostName] = {}
        # The size each record answers, so the DiscoveredHost carries it without a
        # second read of the record.
        size_by_host_id: dict[HostId, DiscoveredHostSize] = {}
        processed_host_ids: set[HostId] = set()

        # Fetch sandboxes and host records in parallel since they are independent.
        # This reduces discover_hosts latency by ~1.5s by overlapping the network calls.
        try:
            with mngr_executor(parent_cg=cg, name=f"modal_discover_hosts_{self.name}", max_workers=2) as executor:
                sandboxes_future = executor.submit(self._list_sandboxes)
                host_records_future = executor.submit(self._list_all_host_records, cg)

            sandboxes = sandboxes_future.result()
            all_host_records = host_records_future.result()
        except ModalProxyAuthError as e:
            raise ModalAuthError(self.name) from e

        # Map running sandboxes by host_id
        running_sandbox_by_host_id: dict[HostId, SandboxInterface] = {}
        for sandbox in sandboxes:
            try:
                tags = sandbox.get_tags()
                host_id = HostId(tags[TAG_HOST_ID])
                running_sandbox_by_host_id[host_id] = sandbox
                if TAG_HOST_NAME in tags:
                    host_name_by_id[host_id] = HostName(tags[TAG_HOST_NAME])
            except (KeyError, ValueError) as e:
                logger.warning("Skipped sandbox with invalid tags: {}", e)
                continue

        host_futures_with_records: list[Future[tuple[HostInterface | None, HostState | None]]] = []
        with mngr_executor(
            parent_cg=cg, name=f"modal_discover_hosts_{self.name}_missing_records", max_workers=2
        ) as executor:
            # First, process host records (includes both running and stopped hosts)
            for host_record in all_host_records:
                host_id = HostId(host_record.certified_host_data.host_id)
                processed_host_ids.add(host_id)
                # Records always carry the canonical mngr-assigned name; prefer
                # this over sandbox tags (which can be stale) when both exist.
                host_name_by_id[host_id] = HostName(host_record.certified_host_data.host_name)
                size = discovered_host_size_from_resources(self._recorded_resources(host_record))
                if size is not None:
                    size_by_host_id[host_id] = size
                host_futures_with_records.append(
                    executor.submit(
                        self._construct_host_from_record_for_discovery,
                        host_id,
                        host_record,
                        running_sandbox_by_host_id,
                        include_destroyed,
                    )
                )

        for future in host_futures_with_records:
            host_obj, state = future.result()
            if host_obj is not None:
                hosts.append(host_obj)
                if state is not None:
                    discovery_state[host_obj.id] = state

        # Second, include any running sandboxes that don't have host records yet
        # (handles eventual consistency of volume or legacy sandboxes)
        other_host_futures: list[tuple[HostId, Future[Host | None]]] = []
        with mngr_executor(
            parent_cg=cg, name=f"modal_discover_hosts_{self.name}_missing_records", max_workers=2
        ) as executor:
            for host_id, sandbox in running_sandbox_by_host_id.items():
                if host_id in processed_host_ids:
                    continue
                other_host_futures.append((host_id, executor.submit(self._create_host_from_sandbox, sandbox)))

        for future_host_id, future in other_host_futures:
            try:
                host_obj = future.result()
                if host_obj is not None:
                    hosts.append(host_obj)
                    discovery_state[host_obj.id] = HostState.RUNNING
            except ModalHostKeyMissingError as e:
                logger.info("No key for sandbox {} on this machine yet; skipping it: {}", future_host_id, e)
                continue
            except (KeyError, ValueError, HostConnectionError) as e:
                if isinstance(e, HostConnectionError):
                    self.on_connection_error(future_host_id)
                logger.warning("Failed to create host from sandbox {}: {}", future_host_id, e)
                continue

        # add these hosts to a cache so we don't need to look them up by name or id again
        for host in hosts:
            self._evict_cached_host(host.id, replacement=host)

        # Use names collected from host records / sandbox tags so building the
        # DiscoveredHost list does not trigger an SSH read of data.json per host.
        return [
            DiscoveredHost(
                host_id=h.id,
                host_name=host_name_by_id.get(h.id) or h.get_name(),
                provider_name=self.name,
                host_state=discovery_state.get(h.id),
                size=size_by_host_id.get(h.id),
            )
            for h in hosts
        ]

    def _construct_host_from_record_for_discovery(
        self,
        host_id: HostId,
        host_record: HostRecord,
        running_sandbox_by_host_id: dict[HostId, SandboxInterface],
        include_destroyed: bool,
    ) -> tuple[HostInterface | None, HostState | None]:
        """Build a host from a record, returning (host, discovery_state).

        The discovery_state is the host's lifecycle state as determined from
        the discovery information (sandbox presence, snapshots, failure_reason)
        without needing to connect to the host.
        """
        host_obj: HostInterface | None = None
        if host_id in running_sandbox_by_host_id:
            # Host has a running sandbox - create from sandbox
            sandbox = running_sandbox_by_host_id[host_id]
            try:
                host_obj = self._create_host_from_sandbox(sandbox, host_record=host_record)
                if host_obj is not None:
                    return host_obj, HostState.RUNNING
            except ModalHostKeyMissingError as e:
                # Expected while a sandbox created elsewhere has no access material
                # here yet, so not a warning on every poll; the record still lists it.
                logger.info("No key for sandbox {} on this machine yet; surfacing it from its record: {}", host_id, e)
            except (KeyError, ValueError, HostConnectionError) as e:
                if isinstance(e, HostConnectionError):
                    # must call on_connection_error when there is a connection error (to properly clear the cache)
                    self.on_connection_error(host_id)
                logger.warning("Failed to create host from sandbox {}: {}", host_id, e)
                return None, None
        if host_id not in running_sandbox_by_host_id or host_obj is None:
            # Host has no running sandbox - derive state from certified data
            state = derive_offline_host_state(
                certified_data=host_record.certified_host_data,
                supports_shutdown_hosts=self.supports_shutdown_hosts,
                supports_snapshots=self.supports_snapshots,
                has_snapshots=len(host_record.certified_host_data.snapshots) > 0,
            )

            if state == HostState.DESTROYED and not include_destroyed:
                return None, None

            try:
                return self._create_host_from_host_record(host_record), state
            except (OSError, IOError, ValueError, KeyError) as e:
                logger.warning("Failed to create host from host record {}: {}", host_id, e)
                return None, None
        return None, None

    def _list_running_host_ids(self, cg: ConcurrencyGroup) -> set[HostId]:
        """List host IDs of all running sandboxes, fetching tags in parallel.

        Lists all sandboxes for this app, then fetches tags for each sandbox
        concurrently to determine which hosts are running.
        """
        with log_span("Listing running sandbox host IDs for app={}", self.app_name):
            app = self._get_modal_app()
            with log_span("Listing sandboxes from Modal API (app_id={})", app.get_app_id()):
                sandboxes = self._list_all_sandboxes_for_app(app)
            logger.debug("Found {} sandbox(es) for app={}", len(sandboxes), self.app_name)

            if not sandboxes:
                return set()

            # Fetch tags for all sandboxes in parallel
            with log_span("Fetching tags for {} sandbox(es)", len(sandboxes)):
                tag_futures: list[Future[dict[str, str]]] = []
                with mngr_executor(parent_cg=cg, name="fetch_sandbox_tags", max_workers=32) as executor:
                    for sandbox in sandboxes:
                        tag_futures.append(executor.submit(sandbox.get_tags))

            running_host_ids: set[HostId] = set()
            for sandbox, future in zip(sandboxes, tag_futures, strict=True):
                try:
                    tags = future.result()
                    if TAG_HOST_ID in tags:
                        host_id = HostId(tags[TAG_HOST_ID])
                        running_host_ids.add(host_id)
                        # Populate sandbox caches so subsequent get_host_tags()
                        # calls avoid redundant sandbox_list() API calls
                        self._sandbox_cache_by_id[host_id] = sandbox
                        if TAG_HOST_NAME in tags:
                            self._sandbox_cache_by_name[HostName(tags[TAG_HOST_NAME])] = sandbox
                except (KeyError, ValueError) as e:
                    logger.warning("Skipped sandbox with invalid tags: {}", e)

            logger.debug("Found {} running host ID(s) for app={}", len(running_host_ids), self.app_name)
            return running_host_ids

    @property
    def supports_incremental_host_discovery(self) -> bool:
        # Hosts are read in one batched pass, so one host cannot be re-read on its own.
        return False

    @handle_modal_auth_error
    def discover_hosts_and_agents_within_timeouts(
        self,
        cg: ConcurrencyGroup,
        host_discovery_timeout_seconds: float,
        agent_discovery_timeout_seconds: float,
        include_destroyed: bool = False,
        registry: HostDiscoveryReadRegistry | None = None,
    ) -> BoundedProviderDiscoveryResult:
        """Delegate to the batch discovery path; bounded only by the provider-level error timeout.

        Modal reads all host/agent state from the state volume in one batched pass,
        so individual host reads cannot be bounded; nothing is marked UNKNOWN here.
        ``registry`` is accepted for interface compatibility but unused: this path
        spawns no per-host reads to de-duplicate across polls.
        """
        agents_by_host = self.discover_hosts_and_agents(cg=cg, include_destroyed=include_destroyed)
        # Surface each running host's SSH endpoint and published endpoints (read from the host object
        # the batch discovery just cached) so the streaming poller re-emits them as HOST_SSH_INFO.
        return bounded_result_from_cached_hosts(self, agents_by_host)

    @handle_modal_auth_error
    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        """Load hosts and agent references entirely from the state volume and sandbox list.

        Optimized implementation that avoids SSH connections by reading all data
        from the Modal state volume in parallel with listing running sandboxes.

        Three operations run in parallel:
        1. List running sandbox host IDs (with tags fetched in parallel)
        2. Read all host records from the state volume
        3. Read all agent data from the state volume (for all hosts)
        """
        with log_span("Modal discover_hosts_and_agents for provider={}", self.name):
            try:
                with log_span("Parallel fetch: sandbox IDs + host/agent records"):
                    with mngr_executor(
                        parent_cg=cg, name=f"modal_discover_hosts_and_agents_{self.name}", max_workers=3
                    ) as executor:
                        running_ids_future = executor.submit(self._list_running_host_ids, cg)
                        host_and_agent_future = executor.submit(self._list_all_host_and_agent_records, cg)

                    running_host_ids = running_ids_future.result()
                    all_host_records, agent_data_by_host_id = host_and_agent_future.result()
            except ModalProxyAuthError as e:
                raise ModalAuthError(self.name) from e
            logger.debug(
                "Modal discovery: {} running host(s), {} host record(s), {} host(s) with agent data",
                len(running_host_ids),
                len(all_host_records),
                len(agent_data_by_host_id),
            )

        # Build DiscoveredHost -> [DiscoveredAgent] mapping from host records
        result: dict[DiscoveredHost, list[DiscoveredAgent]] = {}

        for host_record in all_host_records:
            host_id = HostId(host_record.certified_host_data.host_id)
            host_name = HostName(host_record.certified_host_data.host_name)

            is_running = host_id in running_host_ids
            has_snapshots = len(host_record.certified_host_data.snapshots) > 0
            is_failed = host_record.certified_host_data.failure_reason is not None

            if not is_running and not is_failed and not has_snapshots and not include_destroyed:
                continue

            if is_running:
                host_state: HostState = HostState.RUNNING
            else:
                host_state = derive_offline_host_state(
                    certified_data=host_record.certified_host_data,
                    supports_shutdown_hosts=self.supports_shutdown_hosts,
                    supports_snapshots=self.supports_snapshots,
                    has_snapshots=has_snapshots,
                )

            host_ref = DiscoveredHost(
                host_id=host_id,
                host_name=host_name,
                provider_name=self.name,
                host_state=host_state,
            )

            # A RUNNING host's agents are read LIVE off the sandbox; only offline
            # hosts fall back to the state volume. See _discover_agent_refs_for_host.
            result[host_ref] = self._discover_agent_refs_for_host(
                host_id, host_record, is_running, agent_data_by_host_id.get(host_id, [])
            )

        return result

    def _discover_agent_refs_for_host(
        self,
        host_id: HostId,
        host_record: HostRecord,
        is_running: bool,
        volume_agent_data: list[dict[str, Any]],
    ) -> list[DiscoveredAgent]:
        """Resolve a host's agent refs: LIVE for running hosts, the state volume otherwise.

        A running host's agents must be read live off the sandbox: agents created
        in-sandbox (e.g. the user's workspace agent) are never written to the state
        volume -- only host-side agents like ``system-services`` are. Reading the
        volume only made ``mngr destroy`` / ``mngr start`` unable to resolve a live
        in-sandbox agent (it was absent from the volume), so teardown spun forever.
        This mirrors the VPS providers, which read running hosts live and fall back
        to the persisted store only when the host is offline (or the live read fails).
        """
        if is_running:
            try:
                host = self._get_host(host_id, host_record)
                if isinstance(host, Host):
                    return list(host.discover_agents())
            except (HostConnectionError, MngrError) as e:
                logger.debug(
                    "Live agent read failed for running Modal host {}; falling back to volume records: {}",
                    host_id,
                    e,
                )
        return self._agent_refs_from_volume_data(host_id, volume_agent_data)

    def _agent_refs_from_volume_data(
        self, host_id: HostId, volume_agent_data: list[dict[str, Any]]
    ) -> list[DiscoveredAgent]:
        """Build agent refs from persisted state-volume records (the offline-host path)."""
        agent_refs: list[DiscoveredAgent] = []
        for agent_data in volume_agent_data:
            ref = validate_and_create_discovered_agent(agent_data, host_id, self.name)
            if ref is not None:
                agent_refs.append(ref)
        return agent_refs

    def get_host_resources(self, host: HostInterface) -> HostResources:
        """Get resource information for a Modal sandbox."""
        host_record = self._read_host_record(host.id)
        resources = None if host_record is None else self._recorded_resources(host_record)
        if resources is None:
            # No config available (e.g., failed host that never started)
            return HostResources(
                cpu=CpuResources(count=1, frequency_ghz=None),
                memory_gb=1.0,
                disk_gb=None,
                gpu=None,
            )
        return resources

    def _recorded_resources(self, host_record: HostRecord) -> HostResources | None:
        """The size a host record's sandbox config describes, or None for a record without one."""
        if host_record.config is None:
            return None
        return HostResources(
            # Modal allows fractional CPUs (e.g., 0.5), but count must be at least 1.
            # All Modal sandboxes run on the same CPU at ~1.85 GHz.
            cpu=CpuResources(count=max(1, int(host_record.config.cpu)), frequency_ghz=1.85),
            memory_gb=host_record.config.memory,
            disk_gb=None,
            gpu=None,
        )

    # Optimized Listing

    def get_host_and_agent_details(
        self,
        host_ref: DiscoveredHost,
        agent_refs: Sequence[DiscoveredAgent],
        field_generators: Mapping[str, Mapping[str, Callable[[AgentInterface, OnlineHostInterface], Any]]]
        | None = None,
        offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]]
        | None = None,
        on_error: Callable[[DiscoveredAgent | DiscoveredHost, BaseException], None] | None = None,
    ) -> tuple[HostDetails, list[AgentDetails]]:
        """Build HostDetails and AgentDetails via a single SSH command."""
        with trace_span("Building host listing data for {}", host_ref.host_id, _is_trace_span_enabled=False):
            with trace_span("Reading host record for {}", host_ref.host_id, _is_trace_span_enabled=False):
                host_record = self._read_host_record(host_ref.host_id)

            host: HostInterface | None = None
            try:
                with trace_span("Getting host for {}", host_ref.host_id, _is_trace_span_enabled=False):
                    host = self._get_host(host_ref.host_id, host_record)

                # For offline hosts, fall back to the default per-field collection
                if not isinstance(host, Host):
                    return super().get_host_and_agent_details(
                        host_ref,
                        agent_refs,
                        field_generators=field_generators,
                        offline_field_generators=offline_field_generators,
                        on_error=on_error,
                    )

                # Collect all data in one SSH command
                with trace_span("Collecting listing data for {}", host_ref.host_id, _is_trace_span_enabled=False):
                    try:
                        raw = self._collect_all_listing_data_via_ssh(host)
                    except HostConnectionError:
                        # Connection failures must reach the outer
                        # ``except HostConnectionError`` handler so the per-host
                        # connection cache is cleared and we fall back to the
                        # default listing. (HostConnectionError is a MngrError
                        # subclass, so without this it would be swallowed here.)
                        raise
                    except MngrError as e:
                        if on_error:
                            on_error(host_ref, e)
                        else:
                            raise
            except HostConnectionError as e:
                # must call on_connection_error when there is a connection error (to properly clear the cache)
                self.on_connection_error(host_ref.host_id)
                logger.debug(
                    "Host {} unreachable during optimized listing, falling back to default: {}",
                    host_ref.host_id,
                    e,
                )
                return super().get_host_and_agent_details(
                    host_ref,
                    agent_refs,
                    field_generators=field_generators,
                    offline_field_generators=offline_field_generators,
                    on_error=on_error,
                )
            finally:
                if host is not None:
                    host.disconnect()

            # Build HostDetails from cached host record + SSH-collected data
            with trace_span("Assembling host details for {}", host_ref.host_id, _is_trace_span_enabled=False):
                host_details = self._build_host_details_from_raw(host, host_ref, host_record, raw)

            # Build AgentDetails for each agent
            with trace_span("Assembling agent details for {}", host_ref.host_id, _is_trace_span_enabled=False):
                certified_data = host_record.certified_host_data if host_record is not None else None
                agent_details_list = self._build_agent_details_from_raw(host_details, certified_data, raw)

            return host_details, agent_details_list

    def _collect_all_listing_data_via_ssh(self, host: Host) -> dict[str, Any]:
        """Execute a single SSH command to collect all data needed for listing."""
        host_dir = str(self.host_dir)
        prefix = self.mngr_ctx.config.prefix

        # Build a shell script that collects everything we need
        script = build_listing_collection_script(host_dir, prefix, self.mngr_ctx.config.tmux.primary_window_name)

        with log_span("Collecting listing data via single SSH command", host_id=str(host.id)):
            result = host.execute_idempotent_command(script, timeout_seconds=30.0)

        if not result.success:
            try:
                test_result = host.execute_idempotent_command("echo hello", timeout_seconds=30.0)
            except HostConnectionError as e:
                self.on_connection_error(host.id)
                logger.debug(
                    "Host {} unreachable during SSH connection test after listing collection failure: {}",
                    host.id,
                    e,
                )
                raise HostConnectionError(f"Host {host.id} is unreachable") from e
            else:
                if not test_result.success:
                    logger.debug(
                        "Host {} SSH connection test failed after listing collection failure: stdout={}, stderr={}",
                        host.id,
                        test_result.stdout,
                        test_result.stderr,
                    )
                    raise HostConnectionError(f"Host {host.id} is unreachable (SSH test command failed)")
                else:
                    raise MngrError(
                        f"Failed to collect listing data from host {host.id}: {result.stdout}\n{result.stderr}"
                    )

        return parse_listing_collection_output(result.stdout)

    def _build_host_details_from_raw(
        self,
        host: Host,
        host_ref: DiscoveredHost,
        host_record: HostRecord | None,
        raw: dict[str, Any],
    ) -> HostDetails:
        """Construct HostDetails from cached host record and SSH-collected data."""
        # SSH info from host connector (local data, no SSH needed)
        ssh_info: SSHInfo | None = None
        ssh_connection = host.get_ssh_connection_info()
        if ssh_connection is not None:
            user, hostname, port, key_path = ssh_connection
            known_hosts_path = host.get_ssh_known_hosts_path()
            ssh_info = SSHInfo(
                user=user,
                host=hostname,
                port=port,
                key_path=key_path,
                known_hosts_path=known_hosts_path,
                command=build_ssh_connect_command(user, hostname, port, key_path, known_hosts_path),
            )

        # Boot time and uptime from SSH-collected data
        boot_time = timestamp_to_datetime(raw.get("btime"))
        uptime_seconds = raw.get("uptime_seconds")

        # Resources from cached host record (no remote call)
        resource = self.get_host_resources(host)

        # Lock status from SSH-collected data. The lock file persists after release
        # (its inode must stay stable across local and remote holders), so its mtime
        # alone does not indicate "held"; use the real flock held-probe.
        lock_mtime = raw.get("lock_mtime")
        is_locked = bool(raw.get("is_lock_held"))
        locked_time = (
            datetime.fromtimestamp(lock_mtime, tz=timezone.utc) if is_locked and lock_mtime is not None else None
        )

        # Certified data from SSH-collected data (parsed from data.json)
        certified_data: CertifiedHostData | None = None
        certified_data_dict = raw.get("certified_data")
        if certified_data_dict is not None:
            try:
                certified_data = CertifiedHostData.model_validate(certified_data_dict)
            except (ValueError, KeyError) as e:
                logger.warning("Failed to validate host data.json from SSH output, falling back to volume: {}", e)
        if certified_data is None and host_record is not None:
            certified_data = host_record.certified_host_data
        elif certified_data is None:
            now = datetime.now(timezone.utc)
            certified_data = CertifiedHostData(
                host_id=str(host.id),
                host_name=str(host_ref.host_name),
                created_at=now,
                updated_at=now,
            )
        else:
            pass

        host_name = certified_data.host_name
        host_plugin_data = certified_data.plugin

        # Tags from cached host record (no Modal API call)
        tags = dict(certified_data.user_tags)

        # SSH activity from SSH-collected data
        ssh_activity_mtime = raw.get("ssh_activity_mtime")
        ssh_activity = (
            datetime.fromtimestamp(ssh_activity_mtime, tz=timezone.utc) if ssh_activity_mtime is not None else None
        )

        # Snapshots from cached host record
        snapshots = self.list_snapshots(host)

        return HostDetails(
            id=host.id,
            name=host_name,
            provider_name=host_ref.provider_name,
            state=HostState.RUNNING,
            image=certified_data.image,
            tags=tags,
            boot_time=boot_time,
            uptime_seconds=uptime_seconds,
            resource=resource,
            ssh=ssh_info,
            snapshots=snapshots,
            is_locked=is_locked,
            locked_time=locked_time,
            plugin=host_plugin_data,
            ssh_activity_time=ssh_activity,
            failure_reason=certified_data.failure_reason,
        )

    def _build_agent_details_from_raw(
        self,
        host_details: HostDetails,
        certified_host_data: CertifiedHostData | None,
        raw: dict[str, Any],
    ) -> list[AgentDetails]:
        """Build AgentDetails objects from SSH-collected agent data."""
        # Activity config from certified data
        if certified_host_data is not None:
            idle_timeout_seconds = certified_host_data.idle_timeout_seconds
            activity_sources = certified_host_data.activity_sources
            idle_mode = certified_host_data.idle_mode
        else:
            idle_timeout_seconds = 3600
            activity_sources = ()
            idle_mode = IdleMode.IO

        ssh_activity = timestamp_to_datetime(raw.get("ssh_activity_mtime"))
        ps_output = raw.get("ps_output", "")

        agent_details_list: list[AgentDetails] = []
        for agent_raw in raw.get("agents", []):
            try:
                agent_details = self._build_single_agent_details(
                    agent_raw=agent_raw,
                    host_details=host_details,
                    ssh_activity=ssh_activity,
                    ps_output=ps_output,
                    idle_timeout_seconds=idle_timeout_seconds,
                    activity_sources=activity_sources,
                    idle_mode=idle_mode,
                )
                if agent_details is not None:
                    agent_details_list.append(agent_details)
            except (ValueError, KeyError, TypeError) as e:
                agent_id = agent_raw.get("data", {}).get("id", "unknown")
                logger.warning("Failed to build listing info for agent {}: {}", agent_id, e)

        return agent_details_list

    def _build_single_agent_details(
        self,
        agent_raw: dict[str, Any],
        host_details: HostDetails,
        ssh_activity: datetime | None,
        ps_output: str,
        idle_timeout_seconds: int,
        activity_sources: tuple[ActivitySource, ...],
        idle_mode: IdleMode,
    ) -> AgentDetails | None:
        """Build a single AgentDetails from raw SSH-collected data."""
        agent_data = agent_raw.get("data", {})
        agent_id_str = agent_data.get("id")
        agent_name_str = agent_data.get("name")
        if not agent_id_str or not agent_name_str:
            logger.warning("Skipped agent with missing id or name in listing data: {}", agent_data)
            return None

        agent_type = str(agent_data.get("type", "unknown"))
        command = CommandString(agent_data.get("command", "bash"))
        create_time_str = agent_data.get("create_time")
        try:
            create_time = (
                datetime.fromisoformat(create_time_str)
                if create_time_str
                else datetime(1970, 1, 1, tzinfo=timezone.utc)
            )
        except (ValueError, TypeError) as e:
            logger.warning("Failed to parse create_time for agent {}: {}", agent_id_str, e)
            create_time = datetime(1970, 1, 1, tzinfo=timezone.utc)

        # Activity times and derived values
        user_activity = timestamp_to_datetime(agent_raw.get("user_activity_mtime"))
        agent_activity = timestamp_to_datetime(agent_raw.get("agent_activity_mtime"))
        start_time = timestamp_to_datetime(agent_raw.get("start_activity_mtime"))
        now = datetime.now(timezone.utc)
        runtime_seconds = (now - start_time).total_seconds() if start_time else None
        idle_seconds = compute_idle_seconds(user_activity, agent_activity, ssh_activity)

        # Lifecycle state from tmux info
        expected_process_name = resolve_expected_process_name(agent_type, command, self.mngr_ctx.config)
        is_type_known = check_agent_type_known(agent_type, self.mngr_ctx.config)
        lifecycle = determine_agent_probe_result(
            tmux_info=agent_raw.get("tmux_info"),
            reading=build_lifecycle_probe_reading(agent_raw),
            # This listing stats marker files by fixed name and has no agent to ask, so a
            # blocked agent reads RUNNING here.
            is_blocked_on_dialog=False,
            expected_process_name=expected_process_name,
            ps_output=ps_output,
            is_agent_type_known=is_type_known,
            alternate_process_name_prefixes=resolve_alternate_process_name_prefixes(agent_type, self.mngr_ctx.config),
        )

        return AgentDetails(
            id=AgentId(agent_id_str),
            name=AgentName(agent_name_str),
            type=agent_type,
            command=command,
            work_dir=Path(agent_data.get("work_dir", "/")),
            initial_branch=read_checked_out_branch(agent_data),
            create_time=create_time,
            start_on_boot=agent_data.get("start_on_boot", False),
            state=lifecycle.state,
            background_tasks=lifecycle.background_tasks,
            turn_end=lifecycle.turn_end,
            pid=lifecycle.pid,
            url=agent_raw.get("url"),
            session_title=agent_raw.get("session_title"),
            start_time=start_time,
            runtime_seconds=runtime_seconds,
            user_activity_time=user_activity,
            agent_activity_time=agent_activity,
            idle_seconds=idle_seconds,
            idle_mode=idle_mode.value,
            idle_timeout_seconds=idle_timeout_seconds,
            activity_sources=tuple(s.value for s in activity_sources),
            labels=agent_data.get("labels", {}),
            host=host_details,
            plugin={},
        )

    # Snapshot Methods

    def _record_snapshot(
        self,
        sandbox: SandboxInterface,
        host: HostInterface,
        name: SnapshotName,
    ) -> SnapshotId:
        """Create a filesystem snapshot and record it in the host record.

        This is the core snapshot logic used by both _create_initial_snapshot
        and create_snapshot. It reads the host record from the volume, creates
        a filesystem snapshot via Modal, records the snapshot metadata in the
        host record, and writes the updated host record back to the volume.

        The caller's own host records the snapshot, over a connection established
        before the snapshot runs. A snapshot can leave the sandbox's tunnel unable to
        complete *new* SSH handshakes, while a connection opened beforehand keeps
        working straight through it, so recording the snapshot must not need a new one.
        """
        host_id = host.id
        # Read existing host record from volume
        host_record = self._read_host_record(host_id, use_cache=False)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        host.connect()

        # Create the filesystem snapshot
        with log_span("Creating filesystem snapshot", name=str(name)):
            # note that this can sometimes take quite a while kind of randomly, and it's sorta Modal's fault
            # I've observed > 60-second delays even without tons of files (or large files)
            # when there are lots of files (or the files are large), it can take even longer
            # this is just a best-effort compromise between waiting forever and giving up too early - in practice, if it takes more than 5 minutes, something has probably gone pretty wrong
            modal_image = sandbox.snapshot_filesystem(timeout=120)
        # Use the Modal image ID directly as the snapshot ID
        snapshot_id = SnapshotId(modal_image.get_object_id())
        created_at = datetime.now(timezone.utc)

        new_snapshot = SnapshotRecord(
            id=str(snapshot_id),
            name=str(name),
            created_at=created_at.isoformat(),
        )

        # Update host record with new snapshot and write to volume
        updated_certified_data = host_record.certified_host_data.model_copy_update(
            to_update(
                host_record.certified_host_data.field_ref().snapshots,
                list(host_record.certified_host_data.snapshots) + [new_snapshot],
            ),
        )
        host.set_certified_data(updated_certified_data)
        logger.debug(
            "Created snapshot: id={}, name={}",
            snapshot_id,
            name,
        )

        return snapshot_id

    def _create_initial_snapshot(
        self,
        sandbox: SandboxInterface,
        host: HostInterface,
    ) -> SnapshotId:
        """Create an initial snapshot of a newly created host.

        This is called during host creation when is_snapshotted_after_create
        is True, ensuring the host can be restarted after being stopped.
        The initial state after SSH setup is captured as the "initial" snapshot.
        """
        return self._record_snapshot(sandbox, host, SnapshotName("initial"))

    @handle_modal_auth_error
    def create_snapshot(
        self,
        host: HostInterface | HostId,
        name: SnapshotName | None = None,
    ) -> SnapshotId:
        """Create a snapshot of a Modal sandbox's filesystem.

        Uses Modal's sandbox.snapshot_filesystem() to create an incremental snapshot.
        Snapshot metadata is stored on the Modal Volume for persistence across
        sandbox termination and sharing between mngr instances.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is None:
            raise HostNotFoundError(self.name, host_id)

        # Resolve the host before the snapshot, so a caller that passed only an id
        # still records the snapshot over a connection that predates it.
        snapshot_host = host if isinstance(host, HostInterface) else self._get_host(host_id)

        # Generate snapshot name if not provided
        if name is None:
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S")
            name = SnapshotName(f"snapshot-{timestamp}")

        with log_span("Creating snapshot for Modal sandbox", host_id=str(host_id)):
            snapshot_id = self._record_snapshot(sandbox, snapshot_host, name)
        logger.info("Created snapshot: id={}, name={}", snapshot_id, name)
        return snapshot_id

    def list_snapshots(
        self,
        host: HostInterface | HostId,
    ) -> list[SnapshotInfo]:
        """List all snapshots for a Modal sandbox.

        Reads snapshot metadata from the Modal Volume, which persists even
        after the sandbox has been terminated.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        host_record = self._read_host_record(host_id, use_cache=False)
        if host_record is None:
            return []

        # Convert to SnapshotInfo objects, sorted by created_at (newest first)
        snapshots: list[SnapshotInfo] = []
        sorted_snapshots = sorted(host_record.certified_host_data.snapshots, key=lambda s: s.created_at, reverse=True)
        for idx, snap_record in enumerate(sorted_snapshots):
            created_at_str = snap_record.created_at
            created_at = datetime.fromisoformat(created_at_str) if created_at_str else datetime.now(timezone.utc)
            snapshots.append(
                SnapshotInfo(
                    id=SnapshotId(snap_record.id),
                    name=SnapshotName(snap_record.name),
                    created_at=created_at,
                    size_bytes=None,
                    recency_idx=idx,
                )
            )

        return snapshots

    def delete_snapshot(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId,
    ) -> None:
        """Delete a snapshot from a Modal sandbox.

        Removes the snapshot metadata from the Modal Volume. Note that the
        underlying Modal image is not deleted since Modal doesn't yet provide
        a way to delete images via their API; they will be garbage-collected
        by Modal when no longer referenced.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        with log_span("Deleting snapshot from Modal sandbox", snapshot_id=str(snapshot_id), host_id=str(host_id)):
            # Read host record from volume
            host_record = self._read_host_record(host_id, use_cache=False)
            if host_record is None:
                raise HostNotFoundError(self.name, host_id)

            # Find and remove the snapshot
            snapshot_id_str = str(snapshot_id)
            updated_snapshots = [s for s in host_record.certified_host_data.snapshots if s.id != snapshot_id_str]

            if len(updated_snapshots) == len(host_record.certified_host_data.snapshots):
                raise SnapshotNotFoundError(self.name, snapshot_id)

            # Update host record on volume
            updated_certified_data = host_record.certified_host_data.model_copy_update(
                to_update(host_record.certified_host_data.field_ref().snapshots, updated_snapshots),
            )
            self.get_host(host_id).set_certified_data(updated_certified_data)

        logger.info("Deleted snapshot", snapshot_id=str(snapshot_id))

    # Volume Methods

    @staticmethod
    def _volume_id_for_name(modal_volume_name: str) -> VolumeId:
        """Derive a deterministic VolumeId from a Modal volume name.

        Uses uuid5 with a fixed namespace to produce a valid VolumeId
        (vol-<32hex>) from any Modal volume name string.
        """
        derived = uuid.uuid5(_MODAL_VOLUME_ID_NAMESPACE, modal_volume_name)
        return VolumeId(f"vol-{derived.hex}")

    @handle_modal_auth_error
    def list_volumes(self) -> list[VolumeInfo]:
        """List all mngr-managed host volumes on Modal.

        Returns volumes whose names start with this instance's host volume prefix.
        """
        prefix = self._host_volume_prefix
        results: list[VolumeInfo] = []
        for vol_iface in self._modal_interface.volume_list(environment_name=self.environment_name):
            vol_name = vol_iface.get_name()
            if vol_name is not None and vol_name.startswith(prefix):
                host_hex = vol_name[len(prefix) :]
                host_id = None
                try:
                    host_id = HostId(f"host-{host_hex}")
                except ValueError:
                    pass
                results.append(
                    VolumeInfo(
                        volume_id=self._volume_id_for_name(vol_name),
                        name=vol_name,
                        size_bytes=0,
                        created_at=vol_iface.get_created_at(),
                        host_id=host_id,
                    )
                )
        return results

    @handle_modal_auth_error
    def delete_volume(self, volume_id: VolumeId) -> None:
        """Delete a Modal host volume.

        Finds the Modal volume whose derived VolumeId matches, then deletes
        it by its Modal name.
        """
        for vol_iface in self._modal_interface.volume_list(environment_name=self.environment_name):
            vol_name = vol_iface.get_name()
            if vol_name is not None and self._volume_id_for_name(vol_name) == volume_id:
                try:
                    self._modal_interface.volume_delete(vol_name, environment_name=self.environment_name)
                    logger.debug("Deleted Modal volume: {}", vol_name)
                except ModalProxyNotFoundError:
                    pass
                return
        raise MngrError(f"Volume {volume_id} not found")

    # Host Mutation Methods

    def get_host_tags(
        self,
        host: HostInterface | HostId,
    ) -> dict[str, str]:
        """Get user-defined tags for a host (excludes internal mngr tags)."""
        host_id = host.id if isinstance(host, HostInterface) else host

        # try getting live sandbox tags
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None:
            tags = sandbox.get_tags()
            user_tags: dict[str, str] = {}
            for key, value in tags.items():
                if key.startswith(TAG_USER_PREFIX):
                    user_key = key[len(TAG_USER_PREFIX) :]
                    user_tags[user_key] = value
            return user_tags

        # Try to read from volume (maybe it's offline)
        host_record = self._read_host_record(host_id)
        if host_record is not None:
            return dict(host_record.certified_host_data.user_tags)

        raise HostNotFoundError(self.name, host_id)

    def set_host_tags(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        """Replace all user-defined tags on a host.

        Updates both sandbox tags (for quick access) and volume (for persistence).
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        # Update sandbox tags if sandbox is running
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None:
            current_tags = sandbox.get_tags()
            new_tags: dict[str, str] = {}
            for key, value in current_tags.items():
                if not key.startswith(TAG_USER_PREFIX):
                    new_tags[key] = value
            for key, value in tags.items():
                new_tags[TAG_USER_PREFIX + key] = value
            sandbox.set_tags(new_tags)

        # Update volume record
        host_obj = self.get_host(host_id)
        certified_data = host_obj.get_certified_data()
        updated_certified_data = certified_data.model_copy_update(
            to_update(certified_data.field_ref().user_tags, dict(tags)),
        )
        host_obj.set_certified_data(updated_certified_data)

    def add_tags_to_host(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        """Add or update tags on a host.

        Updates both sandbox tags (for quick access) and volume (for persistence).
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        # Update sandbox tags if sandbox is running
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None:
            current_tags = sandbox.get_tags()
            new_tags = dict(current_tags)
            for key, value in tags.items():
                new_tags[TAG_USER_PREFIX + key] = value
            sandbox.set_tags(new_tags)

        # Update volume record
        host_obj = self.get_host(host_id)
        certified_data = host_obj.get_certified_data()
        merged_tags = dict(certified_data.user_tags)
        merged_tags.update(tags)
        updated_certified_data = certified_data.model_copy_update(
            to_update(certified_data.field_ref().user_tags, merged_tags),
        )
        host_obj.set_certified_data(updated_certified_data)

    def remove_tags_from_host(
        self,
        host: HostInterface | HostId,
        keys: Sequence[str],
    ) -> None:
        """Remove tags from a host by key.

        Updates both sandbox tags (for quick access) and volume (for persistence).
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        # Update sandbox tags if sandbox is running
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None:
            current_tags = sandbox.get_tags()
            new_tags: dict[str, str] = {}
            keys_to_remove = {TAG_USER_PREFIX + k for k in keys}
            for key, value in current_tags.items():
                if key not in keys_to_remove:
                    new_tags[key] = value
            sandbox.set_tags(new_tags)

        # Update volume record
        host_obj = self.get_host(host_id)
        certified_data = host_obj.get_certified_data()
        updated_tags = {k: v for k, v in certified_data.user_tags.items() if k not in keys}
        updated_certified_data = certified_data.model_copy_update(
            to_update(certified_data.field_ref().user_tags, updated_tags),
        )
        host_obj.set_certified_data(updated_certified_data)

    def rename_host(
        self,
        host: HostInterface | HostId,
        name: HostName,
    ) -> HostInterface:
        """Rename a host.

        Updates both sandbox tags (for quick access) and volume (for persistence).
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        # Update sandbox tags if sandbox is running
        sandbox = self._find_sandbox_by_host_id(host_id)
        if sandbox is not None:
            current_tags = sandbox.get_tags()
            current_tags[TAG_HOST_NAME] = str(name)
            sandbox.set_tags(current_tags)

        # Update volume record
        host_obj = self.get_host(host_id)
        certified_data = host_obj.get_certified_data()
        updated_certified_data = certified_data.model_copy_update(
            to_update(certified_data.field_ref().host_name, str(name)),
        )
        host_obj.set_certified_data(updated_certified_data)

        return host_obj

    # Connector Method

    def get_connector(
        self,
        host: HostInterface | HostId,
    ) -> PyinfraHost:
        """Get a pyinfra connector for the host."""
        host_id = host.id if isinstance(host, HostInterface) else host

        # Read host record from volume
        host_record = self._read_host_record(host_id)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        # Failed hosts don't have SSH info and can't be connected to
        if host_record.ssh_host is None or host_record.ssh_port is None or host_record.ssh_host_public_key is None:
            raise MngrError(f"Cannot get connector for host {host_id}: host has no SSH info (likely a failed host)")

        # Add the host key to known_hosts so SSH connections will work
        add_host_to_known_hosts(
            self._known_hosts_path,
            host_record.ssh_host,
            host_record.ssh_port,
            host_record.ssh_host_public_key,
            host_id=host_id,
        )

        private_key_path, _ = self._get_ssh_keypair(host_id)
        return self._create_pyinfra_host(
            host_record.ssh_host,
            host_record.ssh_port,
            private_key_path,
        )

    # Lifecycle Methods

    def close(self) -> None:
        """Clean up the Modal app context.

        Exits the app.run() context manager if one was created for this app_name.
        This makes the app ephemeral and prevents accumulation.
        """
        self.modal_app.close()


def _build_modal_secrets_from_env(
    env_var_names: Sequence[str],
    modal_interface: ModalInterface,
) -> list[SecretInterface]:
    """Build Modal secrets from environment variable names.

    Reads the values of the specified environment variables from the current
    environment and creates a Modal secret containing them. This allows
    Dockerfiles to access secrets during build via --mount=type=secret.

    Raises MngrError if any specified environment variable is not set.
    """
    if not env_var_names:
        return []

    secret_dict: dict[str, str | None] = {}
    missing_vars: list[str] = []

    for var_name in env_var_names:
        value = os.environ.get(var_name)
        if value is None:
            missing_vars.append(var_name)
        else:
            secret_dict[var_name] = value

    if missing_vars:
        raise MngrError(
            f"Environment variable(s) not set for secrets: {', '.join(missing_vars)}. "
            "Set these environment variables before building."
        )

    with log_span("Creating Modal secrets from environment variables", count=len(secret_dict)):
        return [modal_interface.secret_from_dict(secret_dict)]


@pure
def _parse_dockerfile_build_args(dockerfile_contents: str, build_args: Sequence[str]) -> dict[str, str]:
    """Parse KEY=VALUE build args into the mapping Modal's builder takes.

    Each key must be declared by an ARG instruction in the Dockerfile, since Docker
    ignores a build arg no stage declares and the override would silently do nothing.

    Raises MngrError if a build arg is not in KEY=VALUE format or if the ARG is not
    found in the Dockerfile.
    """
    build_args_by_key: dict[str, str] = {}
    for arg_spec in build_args:
        if "=" not in arg_spec:
            raise MngrError(f"Docker build arg must be in KEY=VALUE format, got: {arg_spec}")
        key, value = arg_spec.split("=", 1)
        if not re.search(rf"^ARG\s+{re.escape(key)}\b", dockerfile_contents, flags=re.MULTILINE):
            raise MngrError(
                f"Docker build arg {key!r} not found as an ARG instruction in the Dockerfile. "
                "Ensure the Dockerfile contains a matching ARG instruction."
            )
        build_args_by_key[key] = value
    return build_args_by_key


@pure
def _batch_dockerfile_instructions(instructions: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """Group parsed Dockerfile instructions into one batch per cached layer.

    Each batch ends at the ``_FILESYSTEM_INSTRUCTIONS`` member that makes it worth
    caching, so a failed build re-runs from that step rather than from the start, or at
    the end of the Dockerfile for whatever trails the last of them.

    Modal applies a batch as its own build stage -- ``FROM <previous layer>`` followed by
    the batch -- and Docker scopes an ``ARG`` to the stage that declares it. Each ``ARG``
    is therefore repeated at the head of every later batch, so that a build arg stays in
    scope for the rest of the build. ``ENV`` needs no such repetition: it is image config,
    which the next stage inherits.
    """
    batches: list[list[str]] = []
    carried_args: list[str] = []
    current: list[Mapping[str, Any]] = []
    for instr in instructions:
        if instr["instruction"] == "COMMENT":
            continue
        current.append(instr)
        if instr["instruction"] in _FILESYSTEM_INSTRUCTIONS:
            batches.append([*carried_args, *(x["content"] for x in current)])
            carried_args = [*carried_args, *(x["content"] for x in current if x["instruction"] == "ARG")]
            current = []
    # A trailing run of nothing but ARGs has no instruction left to supply.
    if any(x["instruction"] != "ARG" for x in current):
        batches.append([*carried_args, *(x["content"] for x in current)])
    return batches


def _parse_single_stage_dockerfile(
    dockerfile_contents: str,
    build_args: Mapping[str, str],
    # The image the last FROM names (None when there is no FROM) and the instructions after it
) -> tuple[str | None, list[Mapping[str, Any]]]:
    # DockerfileParser writes to a file, so use a temp directory to avoid conflicts
    with tempfile.TemporaryDirectory() as tmpdir:
        dfp = DockerfileParser(str(Path(tmpdir) / "Dockerfile"), build_args=dict(build_args))
        dfp.content = dockerfile_contents

        assert not dfp.is_multistage, "Multistage Dockerfiles are not supported yet"

        structure = list(dfp.structure)
        from_indexes = [i for i, instr in enumerate(structure) if instr["instruction"] == "FROM"]
        if not from_indexes:
            return None, structure
        return dfp.baseimage, structure[from_indexes[-1] + 1 :]


def plan_dockerfile_layers(dockerfile_contents: str) -> DockerfileLayerPlan:
    """Split a single-stage Dockerfile into its base image and the instruction batches applied as one Modal layer each.

    These are the layers ``_build_image_from_dockerfile_contents`` builds for the same Dockerfile
    when it caches each layer.

    Raises MngrError if the Dockerfile has no FROM instruction.
    """
    base_image_name, instructions = _parse_single_stage_dockerfile(dockerfile_contents, build_args={})
    if base_image_name is None:
        raise MngrError("Dockerfile must have a FROM instruction")
    return DockerfileLayerPlan(
        base_image=ImageReference(base_image_name),
        instruction_batches=tuple(tuple(batch) for batch in _batch_dockerfile_instructions(instructions)),
    )


def _build_image_from_dockerfile_contents(
    dockerfile_contents: str,
    *,
    modal_interface: ModalInterface,
    # build context directory for COPY/ADD instructions
    context_dir: Path | None = None,
    # starting image; if not provided, uses FROM instruction in the dockerfile
    initial_image: ImageInterface | None = None,
    # if True, apply the instructions in batches for per-layer caching; if False, apply
    # all instructions at once (faster but no intermediate caching on failure)
    is_each_layer_cached: bool = True,
    # Secrets to make available during Dockerfile RUN commands
    secrets: Sequence[SecretInterface] = (),
    # Values for the Dockerfile's ARG instructions, as docker build --build-arg supplies them
    build_args: Mapping[str, str] = {},
) -> ImageInterface:
    """Build a Modal image from Dockerfile contents with optional per-layer caching.

    When is_each_layer_cached=True (the default), the instructions are applied in the
    batches ``_batch_dockerfile_instructions`` groups them into, allowing Modal to cache
    intermediate layers. This means a failed build re-runs from the batch that failed
    rather than from the start. Multistage dockerfiles are not supported.

    Secrets are passed to dockerfile_commands and are available during RUN commands
    via --mount=type=secret,id=<env_var_name>.

    The build_args go to every batch, since Docker ignores a build arg the batch does not
    declare and an ARG in scope can be declared by any of them. They also go to the parser,
    which is what resolves an ARG the ``FROM`` line interpolates: that one selects the base
    image rather than appearing in any batch.
    """
    base_image_name, instructions = _parse_single_stage_dockerfile(dockerfile_contents, build_args)

    if initial_image is None:
        assert base_image_name is not None, "Dockerfile must have a FROM instruction"
        modal_image = modal_interface.image_from_registry(base_image_name)
    else:
        assert base_image_name is None, "If initial_image is provided, Dockerfile cannot have a FROM instruction"
        modal_image = initial_image

    if len(instructions) > 0:
        secrets_list = list(secrets)
        expanded_context_dir = context_dir.expanduser() if context_dir is not None else None
        if is_each_layer_cached:
            for batch in _batch_dockerfile_instructions(instructions):
                modal_image = modal_image.dockerfile_commands(
                    batch,
                    context_dir=expanded_context_dir,
                    secrets=secrets_list,
                    build_args=build_args,
                )
        else:
            # The downside of doing them all at once is that if any one fails,
            # Modal will re-run all of them
            modal_image = modal_image.dockerfile_commands(
                [x["content"] for x in instructions if x["instruction"] != "COMMENT"],
                context_dir=expanded_context_dir,
                secrets=secrets_list,
                build_args=build_args,
            )

    return modal_image


def _set_result(future: Future, func: Callable[[], str]) -> None:
    try:
        result = func()
    except Exception as e:
        future.set_exception(e)
    else:
        future.set_result(result)


def await_snapshot_endpoint_url(
    snapshot_url_future: Future[str],
    app_name: str,
    *,
    slow_wait_seconds: float = SNAPSHOT_ENDPOINT_SLOW_WAIT_SECONDS,
    timeout_seconds: float = DEPLOY_MAX_DURATION_SECONDS,
) -> str:
    """The snapshot endpoint's URL, reporting the wait once it stops being instant.

    The endpoint is deployed once per Modal app, not once per host, so a create
    can wait here for minutes for a reason that has nothing to do with the host
    it is building: on an app that carries no deploy yet, every concurrent
    create deploys at once and they queue behind Modal's per-app deploy lock.

    Past ``slow_wait_seconds`` it is named at info level, so a queued create
    cannot be mistaken for a stalled sshd probe -- the step before it, and the
    only other one that speaks.
    """
    # Carved out of the budget rather than added to it, so that a budget below
    # the reporting threshold cannot make this outlast what it says it spends.
    quiet_wait_seconds = min(slow_wait_seconds, timeout_seconds)
    try:
        return snapshot_url_future.result(quiet_wait_seconds)
    except TimeoutError:
        pass
    logger.info("Waiting for app {}'s Modal snapshot endpoint to finish deploying ...", app_name)
    started_waiting_at = time.monotonic()
    try:
        snapshot_url = snapshot_url_future.result(timeout_seconds - quiet_wait_seconds)
    except TimeoutError as e:
        raise ModalSnapshotEndpointTimeoutMngrError(app_name, timeout_seconds) from e
    logger.warning(
        "Waited {:.0f}s of a {}s budget for app {}'s Modal snapshot endpoint to deploy",
        quiet_wait_seconds + time.monotonic() - started_waiting_at,
        timeout_seconds,
        app_name,
    )
    return snapshot_url
