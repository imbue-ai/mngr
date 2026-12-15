import gc
import itertools
import json
import os
import shutil
import tempfile
import traceback
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from functools import cached_property
from pathlib import Path
from typing import Any
from typing import Final
from typing import Mapping
from typing import Sequence
from urllib.parse import urlparse
from uuid import uuid4

import docker
import docker.api.client
import docker.context
import docker.errors
import docker.models.containers
import docker.models.images
import requests.exceptions
from docker.transport import SSHHTTPAdapter
from loguru import logger
from paramiko import ProxyCommand
from paramiko import SSHClient
from paramiko import SSHException
from pydantic import Field
from pydantic import PrivateAttr
from pyinfra.api import Host as PyinfraHost

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessError
from imbue.concurrency_group.errors import ProcessTimeoutError
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import HostDataSchemaError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import HostRecordUnreadableError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.errors import SnapshotNotFoundError
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.host import parse_certified_host_data
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.hosts.offline_host import make_readable_offline_host
from imbue.mngr.hosts.outer_host import OuterHost
from imbue.mngr.hosts.outer_host import close_paramiko_client_releasing_its_proxy_command
from imbue.mngr.hosts.outer_host import create_local_pyinfra_host
from imbue.mngr.hosts.outer_host import create_ssh_pyinfra_host_using_user_config
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.cleanup_failures import collect_cleanup_failures
from imbue.mngr.interfaces.cleanup_failures import collecting_cleanup_failures
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CleanupFailure
from imbue.mngr.interfaces.data_types import CleanupFailureCategory
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import HostLifecycleOptions
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.interfaces.data_types import SnapshotRecord
from imbue.mngr.interfaces.data_types import VolumeInfo
from imbue.mngr.interfaces.data_types import discovered_host_size_from_resources
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.volume import HostVolume
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import CreatePhase
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import DockerBuilder
from imbue.mngr.primitives import DockerCpuCount
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import LogLevel
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import VolumeId
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.providers.host_access_manifest import host_access_key_dir
from imbue.mngr.providers.host_key_store import has_host_key_store
from imbue.mngr.providers.host_key_store import remove_host_key_record
from imbue.mngr.providers.published_ports import reject_sshd_port_declarations
from imbue.mngr.providers.ssh_host_setup import REQUIRED_HOST_PACKAGES
from imbue.mngr.providers.ssh_host_setup import build_add_authorized_keys_command
from imbue.mngr.providers.ssh_host_setup import build_add_known_hosts_command
from imbue.mngr.providers.ssh_host_setup import build_check_and_install_packages_command
from imbue.mngr.providers.ssh_host_setup import build_configure_ssh_command
from imbue.mngr.providers.ssh_host_setup import build_self_healing_host_entrypoint_command
from imbue.mngr.providers.ssh_host_setup import build_start_activity_watcher_command
from imbue.mngr.providers.ssh_host_setup import build_start_sshd_command
from imbue.mngr.providers.ssh_host_setup import log_client_key_configuration
from imbue.mngr.providers.ssh_host_setup import parse_warnings_from_output
from imbue.mngr.providers.ssh_host_setup import resolve_host_log_dir
from imbue.mngr.providers.ssh_utils import add_host_to_known_hosts
from imbue.mngr.providers.ssh_utils import create_pyinfra_host
from imbue.mngr.providers.ssh_utils import load_or_create_per_host_client_keypair
from imbue.mngr.providers.ssh_utils import load_or_create_per_host_host_keypair
from imbue.mngr.providers.ssh_utils import per_host_key_dir
from imbue.mngr.providers.ssh_utils import resolve_per_host_client_keypair
from imbue.mngr.providers.ssh_utils import resolve_per_host_host_keypair
from imbue.mngr.providers.ssh_utils import wait_for_sshd
from imbue.mngr.utils.docker_build_progress import DockerBuildProgressParser
from imbue.mngr_docker.config import DockerProviderConfig
from imbue.mngr_docker.config import LOCAL_DOCKER_SSH_HOST
from imbue.mngr_docker.config import format_docker_publish_address
from imbue.mngr_docker.config import is_docker_daemon_local
from imbue.mngr_docker.config import ssh_host_for_docker_daemon
from imbue.mngr_docker.config import verify_ssh_bind_address_reachable
from imbue.mngr_docker.constants import DOCKER_HOST_ACCESS_MANIFEST
from imbue.mngr_docker.constants import DOCKER_HOST_KEY_NAME
from imbue.mngr_docker.constants import DOCKER_KNOWN_HOSTS_NAME
from imbue.mngr_docker.constants import DOCKER_SSH_KEY_NAME
from imbue.mngr_docker.data_types import ContainerSize
from imbue.mngr_docker.data_types import ContainerSizeRequest
from imbue.mngr_docker.data_types import DockerDaemonTotals
from imbue.mngr_docker.errors import DockerBuildTimeoutError
from imbue.mngr_docker.errors import DockerGvisorEphemeralRootfsError
from imbue.mngr_docker.errors import DockerRuntimeNotRegisteredError
from imbue.mngr_docker.host_store import ContainerConfig
from imbue.mngr_docker.host_store import DockerHostStore
from imbue.mngr_docker.host_store import HostRecord
from imbue.mngr_docker.published_ports import build_published_port_publish_specs
from imbue.mngr_docker.published_ports import choose_host_ports_for_shared_guest_ports
from imbue.mngr_docker.published_ports import read_published_endpoints_from_port_bindings
from imbue.mngr_docker.sizing import apply_size_request
from imbue.mngr_docker.sizing import clamp_cpus_to_daemon
from imbue.mngr_docker.sizing import docker_update_args
from imbue.mngr_docker.sizing import host_resources_for_container
from imbue.mngr_docker.sizing import parse_container_size
from imbue.mngr_docker.sizing import render_size_start_args
from imbue.mngr_docker.sizing import swap_cap_for_caller_memory
from imbue.mngr_docker.volume import DockerVolume
from imbue.mngr_docker.volume import LABEL_PREFIX
from imbue.mngr_docker.volume import LABEL_PROVIDER
from imbue.mngr_docker.volume import STATE_CONTAINER_TYPE_LABEL
from imbue.mngr_docker.volume import STATE_CONTAINER_TYPE_VALUE
from imbue.mngr_docker.volume import STATE_VOLUME_MOUNT_PATH
from imbue.mngr_docker.volume import ensure_state_container
from imbue.mngr_docker.volume import host_container_name
from imbue.mngr_docker.volume import state_container_name
from imbue.mngr_docker.volume import state_volume_name

# PID-1 entrypoint for host containers. Unlike the idle state-container
# entrypoint, once mngr has provisioned the host it restarts sshd and runs the
# image's start hook on every (re)start, so the container recovers from an
# out-of-band restart without waiting for `mngr start`.
HOST_CONTAINER_ENTRYPOINT_CMD: Final[str] = build_self_healing_host_entrypoint_command()

# Container entrypoint as SDK-style command tuple (used by tests)
CONTAINER_ENTRYPOINT: Final[tuple[str, ...]] = ("sh", "-c", HOST_CONTAINER_ENTRYPOINT_CMD)

# Fallback base image when no image is specified by the user or provider config.
DEFAULT_IMAGE: Final[str] = "debian:bookworm-slim"


def _build_default_dockerfile() -> str:
    """Build the default Dockerfile contents from REQUIRED_HOST_PACKAGES."""
    packages = " \\\n    ".join(sorted(pkg.package for pkg in REQUIRED_HOST_PACKAGES))
    return f"""\
FROM {DEFAULT_IMAGE}

RUN apt-get update && apt-get install -y --no-install-recommends \\
    {packages} \\
    && rm -rf /var/lib/apt/lists/*
"""


# Minimal Dockerfile that pre-installs the packages mngr requires at runtime.
# Using this as the default avoids slow runtime installs on every host create.
# Derived from REQUIRED_HOST_PACKAGES so the two stay in sync.
DEFAULT_DOCKERFILE_CONTENTS: Final[str] = _build_default_dockerfile()

# Docker label keys (LABEL_PREFIX and LABEL_PROVIDER are imported from volume.py)
LABEL_HOST_ID: Final[str] = f"{LABEL_PREFIX}host-id"
LABEL_HOST_NAME: Final[str] = f"{LABEL_PREFIX}host-name"
LABEL_TAGS: Final[str] = f"{LABEL_PREFIX}tags"

# Path where the full state volume is mounted inside host containers in legacy
# (shared) mode -- i.e. when `isolate_host_volumes` is False or None. In that
# mode host_dir (e.g. /mngr) is symlinked to <this>/volumes/<host_id> so all
# data persists on the volume. In isolated mode (`isolate_host_volumes=True`)
# the per-host sub-folder is bound directly at host_dir via
# `--mount ... volume-subpath=...` and this path is not used inside the host
# container. The state container always mounts the full volume here.
HOST_VOLUME_MOUNT_PATH: Final[str] = STATE_VOLUME_MOUNT_PATH

# SSH constants
CONTAINER_SSH_PORT: Final[int] = 22
SSH_CONNECT_TIMEOUT: Final[float] = 60

# Substring of Docker's native error when `docker run --runtime <name>` names a
# runtime the daemon has not registered (e.g. `runsc`/gVisor not installed).
# Stable across Docker versions: "unknown or invalid runtime name: <name>".
_UNKNOWN_RUNTIME_ERROR_MARKER: Final[str] = "unknown or invalid runtime name"

# gVisor (`runsc`) keeps each container's root filesystem in a per-sandbox overlay that
# is discarded on every (re)start unless the runtime is registered with this flag, which
# writes the root layer through to the persistent Docker layer. Without it, mngr's SSH
# provisioning (written to the rootfs at create time) is silently lost on the first
# restart, leaving the host running but unreachable. See DockerGvisorEphemeralRootfsError.
_GVISOR_RUNSC_BINARY_NAME: Final[str] = "runsc"
_GVISOR_PERSISTENT_OVERLAY_RUNTIME_ARG: Final[str] = "--overlay2=none"
# The local Docker daemon config file, whose `runtimes` block records each runtime's
# registration (path + runtimeArgs). This is the only readable source of the effective
# `--overlay2` setting: `docker info` does not expose runtimeArgs, and `runsc features`
# reports the compiled default regardless of the registered flag.
_DOCKER_DAEMON_CONFIG_PATH: Final[Path] = Path("/etc/docker/daemon.json")


# Minimum Docker Engine version that supports `--mount ... volume-subpath=...`.
# `volume-subpath` was added in Docker Engine 25.0 (released January 2024).
_MIN_ENGINE_VERSION_FOR_VOLUME_SUBPATH: Final[tuple[int, int]] = (25, 0)


def verify_engine_version_supports_volume_subpath(engine_version: str) -> None:
    """Raise MngrError if `engine_version` is older than Docker Engine 25.0.

    Engine version strings look like ``"25.0.3"`` or ``"24.0.7-rc.1"``; we
    parse the leading major and minor numbers and reject anything below 25.0.
    """
    version_parts = engine_version.split(".")
    try:
        major = int(version_parts[0])
        minor = int(version_parts[1].split("-")[0]) if len(version_parts) > 1 else 0
    except (ValueError, IndexError) as e:
        raise MngrError(f"Cannot parse Docker daemon version {engine_version!r}: {e}") from e

    if (major, minor) < _MIN_ENGINE_VERSION_FOR_VOLUME_SUBPATH:
        required_major, required_minor = _MIN_ENGINE_VERSION_FOR_VOLUME_SUBPATH
        raise MngrError(
            f"isolate_host_volumes=True requires Docker Engine "
            f"{required_major}.{required_minor}+ for the `--mount ... volume-subpath=...` option "
            f"(your daemon reports version {engine_version}). "
            f"Upgrade your Docker daemon, or set isolate_host_volumes=false "
            f"to use the legacy shared-volume mode."
        )


def build_container_labels(
    host_id: HostId,
    name: HostName,
    provider_name: str,
    user_tags: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build Docker container labels for discovery and metadata."""
    labels: dict[str, str] = {
        LABEL_HOST_ID: str(host_id),
        LABEL_HOST_NAME: str(name),
        LABEL_PROVIDER: provider_name,
        LABEL_TAGS: json.dumps(dict(user_tags) if user_tags else {}),
    }
    return labels


def parse_container_labels(
    labels: dict[str, str],
) -> tuple[HostId, HostName, str, dict[str, str]]:
    """Parse Docker container labels into structured data.

    Returns (host_id, host_name, provider_name, user_tags).
    """
    host_id = HostId(labels[LABEL_HOST_ID])
    host_name = HostName(labels[LABEL_HOST_NAME])
    provider_name = labels[LABEL_PROVIDER]

    tags_json = labels.get(LABEL_TAGS, "{}")
    try:
        user_tags = json.loads(tags_json)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Invalid JSON in container tags label: {}", tags_json)
        user_tags = {}

    return host_id, host_name, provider_name, user_tags


@pure
def build_ssh_publish_spec(config: DockerProviderConfig) -> str:
    """Build the `docker run -p` spec that publishes the container's sshd on a random host port.

    An explicit `ssh_bind_address` wins. Otherwise a local daemon binds loopback only
    (nothing needs LAN reachability, since mngr itself connects to 127.0.0.1) and a
    remote daemon binds all interfaces, since mngr reaches it via the daemon's hostname.
    """
    if config.ssh_bind_address is not None:
        return f"{format_docker_publish_address(config.ssh_bind_address)}::{CONTAINER_SSH_PORT}"
    if is_docker_daemon_local(config.host):
        return f"{LOCAL_DOCKER_SSH_HOST}::{CONTAINER_SSH_PORT}"
    return f":{CONTAINER_SSH_PORT}"


@pure
def ssh_host_for_docker_config(config: DockerProviderConfig) -> str:
    """Return the hostname mngr SSHes to for containers created under `config`.

    Mirrors `build_ssh_publish_spec`: a local daemon publishes sshd on this machine, so
    mngr connects to the interface it is bound to -- the explicit `ssh_bind_address` when it
    names one, else loopback (which also reaches a wildcard bind). A remote daemon's bind is
    an address on the daemon's machine, so mngr connects via the daemon's hostname regardless.
    """
    if (
        config.ssh_bind_address is not None
        and not config.ssh_bind_address.is_unspecified
        and is_docker_daemon_local(config.host)
    ):
        return str(config.ssh_bind_address)
    return ssh_host_for_docker_daemon(config.host)


def _get_docker_context_host() -> str | None:
    """Read the Docker endpoint from the active Docker context.

    Returns the ``Host`` URL (e.g. ``unix:///Users/x/.docker/run/docker.sock``)
    if a non-default context is active, or ``None`` if the context cannot be
    read or the default context is selected (in which case ``docker.from_env``
    already does the right thing).
    """
    try:
        ctx = docker.context.ContextAPI.get_current_context()
    except Exception as e:
        # The Docker SDK raises bare ``Exception`` when context metadata is
        # corrupted, so we must catch broadly here.  This is a best-effort
        # lookup; any failure falls back to ``docker.from_env()``.
        logger.debug("Failed to read Docker context (falling back to default): {}", e)
        return None

    if ctx is None or ctx.Name == "default":
        return None

    host: str | None = ctx.Host
    return host if host else None


def create_docker_client() -> docker.DockerClient:
    """Create a Docker client using the same resolution order as the Docker CLI.

    1. ``DOCKER_HOST`` environment variable (via ``docker.from_env()``).
    2. The active Docker context (read from ``~/.docker/config.json``).
    3. Platform default (via ``docker.from_env()``).

    Use this instead of ``docker.from_env()`` directly to avoid connection
    failures on macOS Docker Desktop, where the default socket path
    (``/var/run/docker.sock``) may not exist but the Docker context points
    to the correct socket.
    """
    if not os.environ.get("DOCKER_HOST"):
        context_host = _get_docker_context_host()
        if context_host is not None:
            return docker.DockerClient(base_url=context_host)
    return docker.from_env()


def _close_docker_client_releasing_its_ssh_proxy_command(client: docker.DockerClient) -> None:
    """Close a Docker client, first freeing the pipes and child of the ProxyCommand its ``ssh://`` connection runs through.

    docker-py's own close only signals that child, leaving it and its pipes to a full
    garbage collection (see ``close_paramiko_client_releasing_its_proxy_command``).
    """
    ssh_client = _ssh_client_of(client)
    if ssh_client is not None:
        close_paramiko_client_releasing_its_proxy_command(ssh_client)
    client.close()


def _ssh_client_of(client: docker.DockerClient) -> SSHClient | None:
    """The paramiko client a docker-py client talks to an ``ssh://`` daemon through, or None for any other daemon."""
    adapter = client.api.get_adapter(client.api.base_url)
    if isinstance(adapter, SSHHTTPAdapter):
        return adapter.ssh_client
    return None


def _log_ssh_connection_state_before_close(provider_name: ProviderInstanceName, ssh_client: SSHClient) -> None:
    """Log whether an ``ssh://`` Docker client's connection was still up when its provider started closing it.

    An inactive or missing transport here means the connection ended before the
    close, which is logged at info. A ProxyCommand transport whose child died can still read as
    active: paramiko never sees the EOF on the child's stdout, so the transport only
    stops once a write to the child fails. The child's own exit status is not read:
    polling it would reap it while the transport thread can still signal its pid.
    """
    transport = ssh_client.get_transport()
    is_active = transport is not None and transport.is_active()
    logger.log(
        "DEBUG" if is_active else "INFO",
        "Closing Docker provider {}'s ssh:// client; SSH transport: {}; through a ProxyCommand: {}",
        provider_name,
        "none" if transport is None else ("active" if is_active else "inactive"),
        transport is not None and isinstance(transport.sock, ProxyCommand),
    )


def _every_exception_in_chain(error: BaseException) -> Iterator[BaseException]:
    """Yield the error and every error behind it through ``__cause__`` or ``__context__``, suppressed or not."""
    seen_error_ids: set[int] = set()
    pending_errors = [error]
    while pending_errors:
        link = pending_errors.pop()
        if id(link) in seen_error_ids:
            continue
        seen_error_ids.add(id(link))
        yield link
        pending_errors.extend(behind for behind in (link.__cause__, link.__context__) if behind is not None)


def _release_ssh_connection_abandoned_by_failed_client_build(error: BaseException) -> None:
    """Free the ProxyCommand child and pipes of the SSH connection a failed docker-py ``ssh://`` client build dropped.

    docker-py connects while it builds the client and drops the connection when that
    fails, so nothing is left to close it. Its paramiko transport is a reference cycle
    only a full collection frees, and the error's tracebacks reach it through
    paramiko's frames, so they are dropped first; the errors keep their types and
    messages.
    """
    for link in _every_exception_in_chain(error):
        link.__traceback__ = None
    gc.collect()


# Read at import so that a docker-py upgrade renaming the method fails loudly here, not
# inside the client-build error handler that consults it.
_API_VERSION_NEGOTIATION_CODE: Final = docker.api.client.APIClient._retrieve_server_version.__code__

_unreleased_failed_ssh_client_build_numbers: Iterator[int] = itertools.count(1)


def _is_raised_during_api_version_negotiation(error: BaseException) -> bool:
    """Whether docker-py raised the error while asking the daemon for its API version.

    docker-py negotiates the version only after its adapter is built, which for an
    ``ssh://`` daemon means after the SSH connect succeeded.
    """
    return any(
        frame.f_code is _API_VERSION_NEGOTIATION_CODE
        for link in _every_exception_in_chain(error)
        for frame, _ in traceback.walk_tb(link.__traceback__)
    )


def _log_failed_ssh_client_build(
    provider_name: ProviderInstanceName,
    error: BaseException,
    is_after_connect: bool,
    is_connection_released: bool,
    unreleased_build_numbers: Iterator[int],
) -> None:
    """Log a failed ``ssh://`` client build, numbering the ones that left a live connection unreleased.

    Discovery rebuilds a provider whose build failed on every poll, so an unreleased
    build is logged at info only the first time and at every doubling after that.
    """
    if not (is_after_connect and not is_connection_released):
        logger.debug(
            "Building Docker provider {}'s client for its ssh:// daemon raised {}; failed during API version "
            "negotiation, after the SSH connect: {}; connection released: {}",
            provider_name,
            type(error).__name__,
            is_after_connect,
            is_connection_released,
        )
        return
    build_number = next(unreleased_build_numbers)
    is_power_of_two = build_number & (build_number - 1) == 0
    logger.log(
        "INFO" if is_power_of_two else "DEBUG",
        "Building Docker provider {}'s client for its ssh:// daemon raised {} during API version negotiation, "
        "after the SSH connect, leaving the connection unreleased; failed builds in this process that left "
        "their connection unreleased: {}",
        provider_name,
        type(error).__name__,
        build_number,
    )


@pure
def _is_gvisor_runtime_rootfs_ephemeral(
    runtime_name: str,
    runtime_spec_by_name: Mapping[str, Mapping[str, object]],
) -> bool:
    """Whether the named Docker runtime is gVisor (`runsc`) registered WITHOUT `--overlay2=none`.

    Returns False for a runtime that is not registered here (a truly-missing runtime surfaces
    via Docker's own "unknown runtime" error at `docker run`) and for a non-gVisor runtime
    (whose overlay semantics we cannot reason about).
    """
    runtime_spec = runtime_spec_by_name.get(runtime_name)
    if runtime_spec is None:
        return False
    if Path(str(runtime_spec.get("path", ""))).name != _GVISOR_RUNSC_BINARY_NAME:
        return False
    runtime_args = runtime_spec.get("runtimeArgs")
    # A gVisor runtime with missing or malformed runtimeArgs cannot carry the persistence
    # flag, so it is ephemeral.
    if not isinstance(runtime_args, (list, tuple)):
        return True
    return _GVISOR_PERSISTENT_OVERLAY_RUNTIME_ARG not in runtime_args


def _read_local_docker_runtime_spec_by_name() -> dict[str, Mapping[str, object]]:
    """Read the local Docker daemon's runtime registrations from its config file.

    Returns an empty mapping when the config is absent or cannot be read/parsed -- in those
    cases the runtime cannot be verified from here and host creation proceeds (a genuinely
    unregistered runtime still surfaces Docker's own error at `docker run`).
    """
    if not _DOCKER_DAEMON_CONFIG_PATH.exists():
        return {}
    try:
        raw_config = json.loads(_DOCKER_DAEMON_CONFIG_PATH.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read Docker daemon config at {}: {}", _DOCKER_DAEMON_CONFIG_PATH, e)
        return {}
    runtimes = raw_config.get("runtimes") if isinstance(raw_config, dict) else None
    if not isinstance(runtimes, dict):
        return {}
    return {name: spec for name, spec in runtimes.items() if isinstance(spec, dict)}


def _recorded_host_dir_override(host_record: HostRecord) -> Path | None:
    """Return the host_dir this host was created with, or None for legacy records.

    Hosts must be read at the host_dir recorded at creation time -- the provider
    config resolved in the current context (e.g. `mngr list` run outside the repo
    whose settings customized host_dir) can disagree with it.
    """
    if host_record.config is None or host_record.config.host_dir is None:
        return None
    return Path(host_record.config.host_dir)


_DOCKER_BUILD_STEP: Final[ProgressStepId] = ProgressStepId("docker.build")


class _LoggedBuildOutput(MutableModel):
    """The docker subprocess output callback: logs each line, then hands it to the build watcher when one is set."""

    log_line: Callable[[str, bool], None] = Field(frozen=True, description="Logs the line at BUILD level")
    watch_line: Callable[[str], None] | None = Field(
        default=None, frozen=True, description="Parses the line for stage progress, when a build is being watched"
    )

    def __call__(self, line: str, is_stdout: bool) -> None:
        self.log_line(line, is_stdout)
        if self.watch_line is not None:
            self.watch_line(line)


class DockerProviderInstance(BaseProviderInstance):
    """Provider instance for managing Docker containers as hosts.

    Each container runs sshd and is accessed via pyinfra's SSH connector.
    Containers have a long-running PID 1 process and can be stopped/started
    natively (unlike Modal which must terminate and recreate from snapshots).

    Host metadata (SSH info, config, snapshots) is stored on a Docker named
    volume via a singleton state container, allowing multiple mngr clients
    to share state. Container labels are used for discovery and immutable tags.
    """

    config: DockerProviderConfig = Field(frozen=True, description="Docker provider configuration")

    # Instance-level caches
    _container_cache_by_id: dict[HostId, docker.models.containers.Container] = PrivateAttr(default_factory=dict)
    # Cached result of the Docker-daemon version preflight for isolated mounts.
    # Set to True after a successful check so subsequent host creations on the
    # same provider instance skip the version query.
    _is_isolation_check_passed: bool = PrivateAttr(default=False)

    @property
    def supports_snapshots(self) -> bool:
        return True

    @property
    def supports_shutdown_hosts(self) -> bool:
        return True

    @property
    def supports_volumes(self) -> bool:
        return True

    @property
    def supports_mutable_tags(self) -> bool:
        return False

    def _daemon_unreachable_error(self, reason: str) -> ProviderUnavailableError:
        """The error for a Docker daemon this provider cannot reach, naming the fix."""
        remediation = (
            "start Docker" if is_docker_daemon_local(self.config.host) else f"start Docker on {self.config.host}"
        )
        return ProviderUnavailableError(self.name, reason, short_remediation=remediation)

    @cached_property
    def _docker_client(self) -> docker.DockerClient:
        """Lazily create a Docker client.

        When ``self.config.host`` is set, connects to that explicit URL.
        Otherwise delegates to ``create_docker_client()`` which resolves
        via DOCKER_HOST, then the active Docker context, then the platform
        default.

        Raises ProviderUnavailableError (a MngrError subclass) instead of
        DockerException when the daemon is unreachable, so callers that catch
        MngrError handle the failure gracefully. For an ``ssh://`` daemon,
        docker-py connects over paramiko while it builds the client and lets
        paramiko's ``SSHException`` or ``OSError`` through unwrapped, so those
        are converted too, after the connection the failed build dropped is
        released.
        """
        try:
            if self.config.host:
                return docker.DockerClient(base_url=self.config.host)
            return create_docker_client()
        except (docker.errors.DockerException, SSHException, OSError) as e:
            # Classified before the release below, which drops the tracebacks this reads.
            is_after_connect = _is_raised_during_api_version_negotiation(e)
            is_connection_released = any(isinstance(link, SSHException) for link in _every_exception_in_chain(e))
            if is_connection_released:
                _release_ssh_connection_abandoned_by_failed_client_build(e)
            docker_host = self.config.host or os.environ.get("DOCKER_HOST") or _get_docker_context_host()
            if docker_host is not None and urlparse(docker_host).scheme == "ssh":
                _log_failed_ssh_client_build(
                    self.name, e, is_after_connect, is_connection_released, _unreleased_failed_ssh_client_build_numbers
                )
            raise self._daemon_unreachable_error(str(e)) from e

    @cached_property
    def _daemon_totals(self) -> DockerDaemonTotals:
        """The CPU count and memory of the daemon's machine, read once per provider instance.

        This is the ceiling an uncapped container can use, so it is what
        ``get_host_resources`` reports for a dimension no cap was recorded for.
        Read through the daemon's own endpoint (a local socket for a local
        daemon), never through the container.
        """
        try:
            info: dict[str, Any] = self._docker_client.info()
        except docker.errors.DockerException as e:
            raise self._daemon_unreachable_error(f"Cannot read Docker daemon info: {e}") from e
        return DockerDaemonTotals(cpu_count=int(info["NCPU"]), memory_bytes=int(info["MemTotal"]))

    def _default_size_start_args(self) -> tuple[str, ...]:
        """The ``docker run`` caps the provider config asks for on every new container.

        Docker refuses a CPU cap above the daemon's CPU count, so a configured
        default that exceeds it is clamped rather than failing every create on a
        smaller machine.
        """
        if self.config.default_cpus is None and self.config.default_memory is None:
            return ()
        return render_size_start_args(
            ContainerSizeRequest(cpus=self._clamped_default_cpus(), memory=self.config.default_memory)
        )

    def _clamped_default_cpus(self) -> DockerCpuCount | None:
        """The configured default CPU cap, lowered to the daemon's CPU count with a warning when it exceeds it."""
        if self.config.default_cpus is None:
            return None
        clamped_cpus = clamp_cpus_to_daemon(self.config.default_cpus, self._daemon_totals)
        if clamped_cpus != self.config.default_cpus:
            logger.warning(
                "Clamped the default CPU cap from {} to {}: the Docker daemon has only {} CPUs",
                self.config.default_cpus,
                clamped_cpus,
                self._daemon_totals.cpu_count,
            )
        return clamped_cpus

    @cached_property
    def _state_volume(self) -> DockerVolume:
        """Get the state volume backed by the singleton state container."""
        user_id = str(self.mngr_ctx.get_profile_user_id())
        prefix = self.mngr_ctx.config.prefix
        state_container = ensure_state_container(self._docker_client, prefix, user_id, provider_name=str(self.name))
        return DockerVolume(container=state_container)

    @cached_property
    def _state_volume_name(self) -> str:
        """Get the Docker named volume name for the state volume."""
        user_id = str(self.mngr_ctx.get_profile_user_id())
        prefix = self.mngr_ctx.config.prefix
        return state_volume_name(prefix, user_id)

    def ensure_state_container_exists(self) -> None:
        """Create the singleton state container if it does not already exist.

        Used by the backend's ``bootstrap_for_host_creation`` on the
        ``mngr create`` path so the subsequent read-only ``build_provider_instance``
        passes its emptiness guard. Idempotent: backed by the cached
        ``_state_volume`` property, which calls ``ensure_state_container``.
        """
        # Accessing the cached property forces ensure_state_container() to run.
        _ = self._state_volume

    def has_state_container(self) -> bool:
        """Whether the singleton state container already exists, without creating it.

        Used by the backend to decide whether read-only construction should
        treat this provider as empty (mirrors the Modal backend's environment
        existence check). Raises ProviderUnavailableError if the Docker daemon is
        unreachable -- both when the client cannot be created (via _docker_client)
        and when the existence lookup itself fails -- so the provider loader skips
        the provider instead of crashing the command with a raw DockerException.
        """
        user_id = str(self.mngr_ctx.get_profile_user_id())
        prefix = self.mngr_ctx.config.prefix
        try:
            self._docker_client.containers.get(state_container_name(prefix, user_id))
        except docker.errors.NotFound:
            return False
        except docker.errors.DockerException as e:
            raise self._daemon_unreachable_error(str(e)) from e
        return True

    @cached_property
    def _host_store(self) -> DockerHostStore:
        """Get the host record store backed by the state volume."""
        return DockerHostStore(
            volume=self._state_volume,
            is_strict_parsing=self.mngr_ctx.config.strict_host_record_parsing,
        )

    @property
    def _keys_dir(self) -> Path:
        """Get the directory for SSH keys (profile-specific)."""
        instance_dir = self.mngr_ctx.profile_dir / "providers" / "docker" / str(self.name)
        return host_access_key_dir(instance_dir, DOCKER_HOST_ACCESS_MANIFEST)

    @property
    def _known_hosts_path(self) -> Path:
        """Get the path to the known_hosts file for this provider instance."""
        return self._keys_dir / DOCKER_KNOWN_HOSTS_NAME

    def _build_volume_mount_args(
        self,
        host_id: HostId,
        is_isolated: bool,
        volume_mount_path: str | None,
        host_dir: str,
    ) -> list[str]:
        """Build the docker CLI args for the host's volume mount.

        Returns an empty list when host volumes are disabled. In isolated mode
        the per-host sub-folder of the shared state volume is bound directly at
        ``host_dir`` (or at ``volume_mount_path`` when set, with host_dir living
        inside it) via `--mount ... volume-subpath=...` (Docker Engine >= 25.0),
        so the container cannot see sibling hosts' sub-folders. ``host_dir`` is
        the host's *effective* host_dir (the recorded per-host value on replay
        paths), so a restored container mounts the volume where the host's data
        actually lives. In shared mode the entire state volume is mounted at
        HOST_VOLUME_MOUNT_PATH and the caller is expected to symlink host_dir
        into it.
        """
        if not self.config.is_host_volume_created:
            return []
        if is_isolated:
            volume_id = self._volume_id_for_host(host_id)
            mount_target = volume_mount_path if volume_mount_path is not None else host_dir
            spec = (
                f"type=volume,source={self._state_volume_name},"
                f"target={mount_target},volume-subpath=volumes/{volume_id}"
            )
            return ["--mount", spec]
        return ["-v", f"{self._state_volume_name}:{HOST_VOLUME_MOUNT_PATH}:rw"]

    def _configured_volume_mount_path_str(self) -> str | None:
        return str(self.config.volume_mount_path) if self.config.volume_mount_path is not None else None

    def _effective_host_dir_str(self, config: ContainerConfig) -> str:
        """The host_dir this host's containers must be provisioned against.

        The recorded per-host value when present; legacy records (written before
        host_dir was persisted) fall back to the provider config's host_dir,
        which is what those hosts were actually created with.
        """
        return config.host_dir if config.host_dir is not None else str(self.host_dir)

    def _host_log_dir_str(self, host_dir: str) -> str:
        """Directory for plain-text service logs (shutdown, activity watcher) on hosts.

        Takes the host's effective host_dir so the ``<host_dir>/logs`` default
        lands next to the data the host actually uses, not wherever the current
        context's provider config points.
        """
        return resolve_host_log_dir(host_dir, self.config.host_log_dir)

    def _get_host_volume_symlink_target(self, host_id: HostId, is_isolated: bool) -> str | None:
        """Get the path inside a container that host_dir should symlink to.

        Returns None when host volumes are disabled or when the host uses the
        isolated mount (since the volume is bound at host_dir directly and no
        symlink is needed). Otherwise returns the per-host sub-folder of the
        shared volume mount, e.g. /mngr-state/volumes/vol-<host_hex>.
        """
        if not self.config.is_host_volume_created or is_isolated:
            return None
        volume_id = self._volume_id_for_host(host_id)
        return f"{HOST_VOLUME_MOUNT_PATH}/volumes/{volume_id}"

    def _resolve_isolation_for_new_host(self) -> bool:
        """Resolve the effective isolation flag for a newly-created host.

        The provider config field is a tri-state: True means "use the new
        isolated volume-subpath mount"; False or None means "use the legacy
        shared-volume mount". The None case has already produced its
        one-shot deprecation warning at config load time.
        """
        return self.config.isolate_host_volumes is True

    def _check_isolation_supported(self) -> None:
        """Verify the Docker daemon supports `--mount ... volume-subpath=...`.

        The `volume-subpath` option was added in Docker Engine 25.0 (January 2024).
        Hosts with `is_isolated_host_volume=True` cannot be created or started
        against an older daemon. Result is cached on the provider instance so
        repeated host creations don't re-query the daemon.
        """
        if self._is_isolation_check_passed:
            return
        try:
            version_info = self._docker_client.version()
        except docker.errors.DockerException as e:
            raise MngrError(f"Cannot determine Docker daemon version: {e}") from e

        engine_version = version_info.get("Version")
        if not engine_version:
            raise MngrError("Docker daemon did not report a `Version` field; cannot verify volume-subpath support")

        verify_engine_version_supports_volume_subpath(engine_version)
        self._is_isolation_check_passed = True

    def _get_ssh_keypair(self, host_id: HostId) -> tuple[Path, str]:
        """Resolve the client keypair that opens this host: per-host first, legacy shared as fallback.

        Hosts created before per-host client keys existed only authorize the
        legacy shared ``docker_ssh_key``, so it wins for them; new hosts get a
        per-host pair minted at create time. A per-host key dir carries a
        ``known_hosts`` symlink so key-sibling consumers (the forward SSH
        tunnel) keep finding the pinned host keys.
        """
        return resolve_per_host_client_keypair(self._keys_dir, host_id, DOCKER_SSH_KEY_NAME, DOCKER_KNOWN_HOSTS_NAME)

    def _get_host_keypair(self, host_id: HostId) -> tuple[Path, str]:
        """Resolve the sshd host keypair for this host's container: per-host first, legacy fallback.

        Restart/restore paths re-inject whatever this resolves, so a legacy
        host keeps serving the shared key already pinned for it while new
        hosts serve their own per-host key.
        """
        return resolve_per_host_host_keypair(self._keys_dir, host_id, DOCKER_HOST_KEY_NAME)

    def _get_ssh_host(self) -> str:
        """Get the SSH-reachable hostname for containers."""
        return ssh_host_for_docker_config(self.config)

    # Docker Exec Helpers

    def _exec_in_container(
        self,
        container: docker.models.containers.Container,
        command: str,
        detach: bool = False,
    ) -> tuple[int, str]:
        """Execute a command in a Docker container via docker exec.

        Forces ``workdir="/"`` so the exec succeeds regardless of whether
        the image's declared ``WORKDIR`` exists at exec time. Mngr's
        first container exec is its own sshd setup -- which runs *before*
        any ``post_host_create_command`` hook -- so a ``WORKDIR`` like
        ``/mngr/code/`` that the image expects to be populated by a
        first-boot seed step won't be on disk yet. None of mngr's
        automated setup commands depend on the image's WORKDIR; they
        all use absolute paths.

        Returns (exit_code, output). For detached commands, returns (0, "").
        """
        if detach:
            container.exec_run(["sh", "-c", command], detach=True, workdir="/")
            return 0, ""

        exit_code, output = container.exec_run(["sh", "-c", command], workdir="/")
        output_str = output.decode("utf-8") if isinstance(output, bytes) else str(output)
        return exit_code, output_str

    def _check_and_install_packages(
        self,
        container: docker.models.containers.Container,
        host_dir: str,
        host_volume_mount_path: str | None = None,
    ) -> None:
        """Check for required packages and install if missing, with warnings.

        When host_volume_mount_path is provided, host_dir is set up as a symlink
        to the volume path so data persists on the shared Docker volume.
        """
        check_install_cmd = build_check_and_install_packages_command(
            host_dir,
            host_volume_mount_path=host_volume_mount_path,
        )
        exit_code, output = self._exec_in_container(container, check_install_cmd)
        if exit_code != 0:
            raise MngrError(f"Failed to install required packages (exit code {exit_code}): {output}")
        warnings = parse_warnings_from_output(output)
        for warning in warnings:
            logger.warning(warning)

    def _start_sshd_in_container(
        self,
        container: docker.models.containers.Container,
        client_public_key: str,
        host_private_key: str,
        host_public_key: str,
        host_dir: str,
        ssh_user: str = "root",
        known_hosts: Sequence[str] | None = None,
        authorized_keys: Sequence[str] | None = None,
        host_volume_mount_path: str | None = None,
    ) -> None:
        """Set up SSH access and start sshd in the container."""
        self._check_and_install_packages(container, host_dir=host_dir, host_volume_mount_path=host_volume_mount_path)

        with log_span("Configuring SSH keys in container", ssh_user=ssh_user):
            configure_ssh_cmd = build_configure_ssh_command(
                user=ssh_user,
                client_public_key=client_public_key,
                host_private_key=host_private_key,
                host_public_key=host_public_key,
            )
            exit_code, output = self._exec_in_container(container, configure_ssh_cmd)
            if exit_code != 0:
                raise MngrError(f"Failed to configure SSH (exit code {exit_code}): {output}")

        if known_hosts:
            add_known_hosts_cmd = build_add_known_hosts_command(ssh_user, tuple(known_hosts))
            if add_known_hosts_cmd is not None:
                with log_span("Adding {} known_hosts entries to container", len(known_hosts)):
                    self._exec_in_container(container, add_known_hosts_cmd)

        if authorized_keys:
            add_authorized_keys_cmd = build_add_authorized_keys_command(ssh_user, tuple(authorized_keys))
            if add_authorized_keys_cmd is not None:
                with log_span("Adding {} authorized_keys entries to container", len(authorized_keys)):
                    self._exec_in_container(container, add_authorized_keys_cmd)

        with log_span("Starting sshd in container"):
            self._exec_in_container(container, build_start_sshd_command(), detach=True)

    def _get_container_ssh_port(self, container: docker.models.containers.Container) -> int:
        """Get the host-mapped SSH port for a container."""
        container.reload()
        return self._read_container_ssh_port(container)

    @staticmethod
    def _read_container_ssh_port(container: docker.models.containers.Container) -> int:
        """Read the host-mapped SSH port from the container's already-loaded attributes.

        Callers that have just reloaded the container (e.g. via
        ``_is_container_running``) can use this instead of
        ``_get_container_ssh_port`` to avoid a second Docker API round-trip.
        """
        ssh_bindings = container.ports.get(f"{CONTAINER_SSH_PORT}/tcp")
        if not ssh_bindings:
            raise MngrError(f"Container {container.id} has no SSH port mapping")
        return int(ssh_bindings[0]["HostPort"])

    def _wait_for_sshd(self, hostname: str, port: int, timeout_seconds: float = SSH_CONNECT_TIMEOUT) -> None:
        """Wait for sshd to be ready to accept connections."""
        wait_for_sshd(hostname, port, timeout_seconds)

    def _create_pyinfra_host(self, hostname: str, port: int, private_key_path: Path) -> PyinfraHost:
        """Create a pyinfra host with SSH connector."""
        return create_pyinfra_host(hostname, port, private_key_path, self._known_hosts_path)

    # Container Setup and Host Creation Helpers

    def _setup_container_ssh_and_create_host(
        self,
        container: docker.models.containers.Container,
        host_id: HostId,
        host_name: HostName,
        user_tags: Mapping[str, str] | None,
        config: ContainerConfig,
        host_data: CertifiedHostData,
        known_hosts: Sequence[str] | None = None,
        authorized_keys: Sequence[str] | None = None,
    ) -> tuple[Host, str, int, str]:
        """Set up SSH in a container and create a Host object.

        Returns (Host, ssh_host, ssh_port, host_public_key).
        """
        private_key_path, client_public_key = self._get_ssh_keypair(host_id)
        host_key_path, host_public_key = self._get_host_keypair(host_id)
        host_private_key = host_key_path.read_text()

        # Provision against the host_dir this host was created with (recorded in
        # its config), not the current context's -- start/restore can run from a
        # context whose provider config resolves a different host_dir.
        host_dir_str = self._effective_host_dir_str(config)
        host_volume_symlink_target = self._get_host_volume_symlink_target(
            host_id, is_isolated=config.is_isolated_host_volume
        )
        log_client_key_configuration(
            host_id, self.name, self.mngr_ctx.get_profile_user_id(), client_public_key, tuple(authorized_keys or ())
        )
        self._start_sshd_in_container(
            container,
            client_public_key,
            host_private_key,
            host_public_key,
            host_dir=host_dir_str,
            known_hosts=known_hosts,
            authorized_keys=authorized_keys,
            host_volume_mount_path=host_volume_symlink_target,
        )

        ssh_host = self._get_ssh_host()
        ssh_port = self._get_container_ssh_port(container)
        logger.trace("Found SSH endpoint available", ssh_host=ssh_host, ssh_port=ssh_port)

        with log_span("Adding host to known_hosts", ssh_host=ssh_host, ssh_port=ssh_port):
            add_host_to_known_hosts(self._known_hosts_path, ssh_host, ssh_port, host_public_key, host_id=host_id)

        with (
            self.mngr_ctx.progress_reporter.step(
                ProgressStepId("docker.wait_ssh"), "Waiting for the container's SSH", CreatePhase.CREATING_HOST.step_id
            ),
            log_span("Waiting for sshd to be ready..."),
        ):
            self._wait_for_sshd(ssh_host, ssh_port)

        pyinfra_host = self._create_pyinfra_host(ssh_host, ssh_port, private_key_path)
        connector = PyinfraConnector(pyinfra_host)

        host_record = HostRecord(
            ssh_host=ssh_host,
            last_discovered_ssh_port=ssh_port,
            ssh_host_public_key=host_public_key,
            config=config,
            certified_host_data=host_data,
            container_id=container.id,
        )
        self._host_store.write_host_record(host_record)

        host = Host(
            id=host_id,
            host_name=host_name,
            connector=connector,
            provider_instance=self,
            mngr_ctx=self.mngr_ctx,
            host_dir_override=Path(config.host_dir) if config.host_dir is not None else None,
            on_updated_host_data=lambda callback_host_id, certified_data: self._on_certified_host_data_updated(
                callback_host_id, certified_data
            ),
        )

        host.record_activity(ActivitySource.BOOT)
        host.set_certified_data(self._with_generated_dirs_kept_from_the_container(host, host_data))

        self._create_shutdown_script(host)

        with log_span("Starting activity watcher in container"):
            start_activity_watcher_cmd = build_start_activity_watcher_command(
                host_dir_str, host_log_dir=self._host_log_dir_str(host_dir_str)
            )
            self._exec_in_container(container, start_activity_watcher_cmd)

        return host, ssh_host, ssh_port, host_public_key

    def _with_generated_dirs_kept_from_the_container(
        self, host: Host, host_data: CertifiedHostData
    ) -> CertifiedHostData:
        """The host data built from the record, with the generated dirs taken from the container's own data.json.

        An mngr running inside the container records the dirs it generates only in that file, so the
        record lacks them, and can still list dirs that mngr has since cleaned up. A file another host
        wrote (in the image a new host was created from) is not this host's, so the record's are kept.
        """
        # Not host.get_certified_data(), which reads a missing file as one with no generated dirs.
        data_path = host.host_dir / "data.json"
        try:
            container_host_data = parse_certified_host_data(data_path, host.read_text_file(data_path))
        except FileNotFoundError:
            logger.trace("No data.json in {}'s container, so its record's generated dirs are kept", host.id)
            return host_data
        except (HostDataSchemaError, json.JSONDecodeError) as e:
            logger.warning(
                "Failed to read the generated dirs from {}'s data.json, so its record's are kept: {}", host.id, e
            )
            return host_data
        if container_host_data.host_id != host_data.host_id:
            return host_data
        return host_data.model_copy_update(
            to_update(host_data.field_ref().generated_work_dirs, container_host_data.generated_work_dirs),
            to_update(host_data.field_ref().generated_source_dirs, container_host_data.generated_source_dirs),
        )

    def _set_certified_data_built_from_the_record(self, host_id: HostId, host_data: CertifiedHostData) -> None:
        """Write certified data built from the host record, keeping a running container's own generated dirs.

        A stopped host's data is written to the record alone, so there is no container file to keep them from.
        """
        host = self.get_host(host_id)
        host.set_certified_data(
            self._with_generated_dirs_kept_from_the_container(host, host_data) if isinstance(host, Host) else host_data
        )

    def _create_shutdown_script(self, host: Host) -> None:
        """Create the shutdown.sh script on the host.

        For Docker, the shutdown script kills PID 1 to stop the container.
        """
        log_dir_str = self._host_log_dir_str(str(host.host_dir))

        script_content = f'''#!/bin/bash
# Auto-generated shutdown script for mngr Docker host
# Kills PID 1 to stop the container

LOG_FILE="{log_dir_str}/shutdown.log"
mkdir -p "$(dirname "$LOG_FILE")"

log() {{
    echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG_FILE"
    echo "$*"
}}

log "=== Shutdown script started ==="
log "STOP_REASON: ${{1:-PAUSED}}"

# Kill PID 1 to stop the container
# The entrypoint traps SIGTERM and exits cleanly
kill -TERM 1
'''

        commands_dir = host.host_dir / "commands"
        script_path = commands_dir / "shutdown.sh"

        with log_span("Creating shutdown script at {}", script_path):
            host.write_text_file(script_path, script_content, mode="755")

    def _on_certified_host_data_updated(self, host_id: HostId, certified_data: CertifiedHostData) -> None:
        """Update the certified host data in the host record."""
        with log_span("Updating certified host data", host_id=str(host_id)):
            host_record = self._host_store.read_host_record(host_id, use_cache=False)
            if host_record is None:
                raise HostNotFoundError(self.name, host_id)
            updated_host_record = host_record.model_copy_update(
                to_update(host_record.field_ref().certified_host_data, certified_data),
            )
            self._host_store.write_host_record(updated_host_record)

    def _mark_host_destroyed(self, host_id: HostId) -> None:
        """Set stop_reason to DESTROYED on the host record.

        Marks the host as DESTROYED for state derivation while preserving
        snapshot records so gc_snapshots can age-gate their deletion.
        """
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            return

        updated_certified_data = host_record.certified_host_data.model_copy_update(
            to_update(host_record.certified_host_data.field_ref().stop_reason, HostState.DESTROYED.value),
            to_update(host_record.certified_host_data.field_ref().updated_at, datetime.now(timezone.utc)),
        )
        self._host_store.write_host_record(
            host_record.model_copy_update(
                to_update(host_record.field_ref().certified_host_data, updated_certified_data),
            )
        )
        logger.debug("Marked host as DESTROYED: {}", host_id)

    def _save_failed_host_record(
        self,
        host_id: HostId,
        host_name: HostName,
        tags: Mapping[str, str] | None,
        failure_reason: str,
        build_log: str,
    ) -> None:
        """Save a host record for a host that failed during creation."""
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
        host_record = HostRecord(certified_host_data=host_data)
        with log_span("Saving failed host record for host_id={}", host_id):
            self._host_store.write_host_record(host_record)

    # Docker CLI Subprocess Helpers

    def _docker_env(self) -> dict[str, str]:
        """Build environment variables for docker subprocess calls."""
        env = dict(os.environ)
        if self.config.host:
            env["DOCKER_HOST"] = self.config.host
        # BuildKit's default progress mode emits ANSI cursor/color escapes that
        # show up as garbage in the BUILD log channel. `plain` produces clean
        # line-oriented output. The env form is preferred over `--progress=plain`
        # because it is silently ignored by the legacy builder, so mngr does not
        # require buildx to be installed.
        env.setdefault("BUILDKIT_PROGRESS", "plain")
        return env

    def _run_docker_creation_command(
        self,
        args: list[str],
        timeout: float = 300,
        executable: DockerBuilder = DockerBuilder.DOCKER,
        on_build_line: Callable[[str], None] | None = None,
    ) -> FinishedProcess:
        """Run a docker-compatible CLI command and return the result.

        `executable` defaults to DOCKER; pass DEPOT to use the depot.dev remote
        builder (only valid for build subcommands). ``on_build_line`` sees every
        output line after it is logged, so a build can be watched for progress.
        """

        # Defer the success/timeout/non-zero distinction to FinishedProcess.check(), which
        # raises ProcessTimeoutError on timeout instead of a generic ProcessError.
        result = self.mngr_ctx.concurrency_group.run_process_to_completion(
            [executable.value.lower()] + args,
            timeout=timeout,
            env=self._docker_env(),
            on_output=_LoggedBuildOutput(log_line=self._log_docker_creation_command_output, watch_line=on_build_line),
            is_checked_after=False,
        )
        result.check()
        return result

    def _log_docker_creation_command_output(self, line: str, is_stdout: bool) -> None:
        """Log output from docker subprocess calls, prefixing with [DOCKER]."""
        line = line.strip()
        if line:
            logger.log(LogLevel.BUILD.value, "{}", line.rstrip(), source="docker")

    @staticmethod
    def _build_image_tag(host_id: HostId) -> str:
        """The deterministic tag for the image built for a host in create_host."""
        return f"mngr-build-{host_id}"

    def _remove_build_image(self, host_id: HostId) -> None:
        """Drop mngr's per-host build image tag (`mngr-build-<host_id>`).

        No-op when the tag is absent. Callers remove the host's container
        first, so `force=True` deletes the now-unreferenced image; if anything
        else still references it -- another container, or a snapshot committed
        from this host's container (which shares the build image's layers) --
        `force` drops only mngr's tag and Docker keeps the underlying layers, so
        snapshot restore is unaffected.
        """
        tag = self._build_image_tag(host_id)
        if not self._docker_client.images.list(name=tag):
            logger.trace("No build image to remove for host {}", host_id)
            return
        self._docker_client.images.remove(tag, force=True)

    def _build_image(self, build_args: Sequence[str], tag: str) -> str:
        """Build a Docker image using the configured builder (docker or depot)."""
        builder = self.config.builder
        # depot requires --load to import the resulting image into the local daemon.
        extra_args = ["--load"] if builder is DockerBuilder.DEPOT else []
        args = ["build", *extra_args, "-t", tag, *build_args]
        timeout_seconds = self.config.build_timeout_seconds
        stage_parser = DockerBuildProgressParser(reporter=self.mngr_ctx.progress_reporter, step_id=_DOCKER_BUILD_STEP)
        with log_span("Running {} build with {} args", builder.value.lower(), len(build_args)):
            try:
                self._run_docker_creation_command(
                    args, timeout=timeout_seconds, executable=builder, on_build_line=stage_parser.feed_line
                )
            except ProcessTimeoutError as e:
                raise DockerBuildTimeoutError(provider_name=self.name, timeout_seconds=timeout_seconds) from e
        return tag

    def _build_default_image(self, tag: str) -> str:
        """Build a Docker image from the mngr default Dockerfile."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dockerfile_path = Path(tmpdir) / "Dockerfile"
            dockerfile_path.write_text(DEFAULT_DOCKERFILE_CONTENTS)
            # FIXME: this should not be using tmpdir as the build dir, but rather, the current project source
            #  which, to be fair, is kind of hard to access from here... but we do kinda want it here so that we can properly include it...
            return self._build_image(["--file", str(dockerfile_path), tmpdir], tag)

    def _pull_image(self, image_name: str) -> str:
        """Pull a Docker image if not already present locally."""
        with log_span("Pulling Docker image: {}", image_name):
            try:
                self._docker_client.images.pull(image_name)
            except docker.errors.ImageNotFound as e:
                raise MngrError(f"Docker image not found: {image_name}") from e
            except docker.errors.APIError as e:
                raise MngrError(f"Docker API error pulling image: {e}") from e
        return image_name

    def _build_docker_run_command(
        self,
        *,
        image: str,
        container_name: str,
        labels: dict[str, str],
        start_args: Sequence[str],
        volume_mount_args: Sequence[str] = (),
        publish_specs: Sequence[str] = (),
    ) -> list[str]:
        """Build a docker run command with mandatory flags + user passthrough args.

        `volume_mount_args` is a list of literal docker CLI tokens (typically
        either `["-v", "<spec>"]` for the legacy shared mount or
        `["--mount", "<spec>"]` for the isolated subpath mount). Empty when
        the host has no persistent volume. `publish_specs` are the `-p` values
        for the host's published ports, beside the one that publishes sshd.
        """
        cmd = ["run", "-d", "--name", container_name, "-p", build_ssh_publish_spec(self.config)]
        for publish_spec in publish_specs:
            cmd.extend(["-p", publish_spec])

        # Select a non-default container runtime (e.g. 'runsc' for gVisor) when configured.
        # The named runtime must be registered with the Docker daemon, otherwise this run
        # fails with Docker's native "unknown runtime" error (no silent fallback).
        if self.config.docker_runtime is not None:
            cmd.extend(["--runtime", self.config.docker_runtime])

        for key, value in labels.items():
            cmd.extend(["--label", f"{key}={value}"])

        cmd.extend(volume_mount_args)

        cmd.extend(list(start_args))
        cmd.extend(["--entrypoint", "sh", image, "-c", HOST_CONTAINER_ENTRYPOINT_CMD])
        return cmd

    def _run_container(
        self,
        *,
        image: str,
        container_name: str,
        labels: dict[str, str],
        start_args: Sequence[str],
        volume_mount_args: Sequence[str] = (),
        publish_specs: Sequence[str] = (),
    ) -> docker.models.containers.Container:
        """Create and start a container via docker run subprocess.

        Returns the SDK container object for subsequent management.
        """
        cmd = self._build_docker_run_command(
            image=image,
            container_name=container_name,
            labels=labels,
            start_args=start_args,
            volume_mount_args=volume_mount_args,
            publish_specs=publish_specs,
        )
        try:
            result = self._run_docker_creation_command(cmd)
        except ProcessError as e:
            # When a non-default runtime is configured but not registered with the
            # daemon, `docker run --runtime <name>` fails with Docker's native
            # "unknown or invalid runtime name" error. Re-raise it as a typed,
            # actionable error so callers (e.g. minds' create UI) surface a clean
            # message instead of the raw `docker run` command dump.
            runtime_error = self._runtime_not_registered_error_or_none(e)
            if runtime_error is not None:
                raise runtime_error from e
            raise

        container_id = result.stdout.strip()
        return self._docker_client.containers.get(container_id)

    def _publish_specs_for_new_container(self, declarations: Sequence[PublishedPortDeclaration]) -> list[str]:
        """The `-p` specs for a container about to be run, choosing shared host ports afresh each time."""
        return build_published_port_publish_specs(
            self.config, declarations, choose_host_ports_for_shared_guest_ports(self.config, declarations)
        )

    def _read_published_endpoints(
        self, container: docker.models.containers.Container, declarations: Sequence[PublishedPortDeclaration]
    ) -> list[PublishedEndpoint]:
        """Where the container's published ports are reachable now, read from its live port bindings."""
        if not declarations:
            return []
        container.reload()
        return read_published_endpoints_from_port_bindings(container.ports, declarations, self._get_ssh_host())

    def _read_published_endpoints_or_remove_container(
        self, container: docker.models.containers.Container, declarations: Sequence[PublishedPortDeclaration]
    ) -> list[PublishedEndpoint]:
        """Read a just-run container's published endpoints, removing the container when the read fails.

        The container exists from this point on, so a declared port with no binding (most often a
        container whose command exited at once) must not leave it behind the failed host record.
        """
        try:
            return self._read_published_endpoints(container, declarations)
        except MngrError as e:
            logger.warning("Reading the published ports of the new container failed, removing it: {}", e)
            try:
                container.remove(force=True)
            except docker.errors.DockerException as remove_error:
                logger.warning("Could not remove container {}: {}", container.short_id, remove_error)
            raise

    def _runtime_not_registered_error_or_none(self, error: ProcessError) -> DockerRuntimeNotRegisteredError | None:
        """Map a `docker run` `ProcessError` to a typed runtime error, when applicable.

        Returns a :class:`DockerRuntimeNotRegisteredError` when a non-default
        `docker_runtime` is configured and the failure output carries Docker's
        "unknown or invalid runtime name" marker; otherwise ``None`` so the
        caller re-raises the original `ProcessError` unchanged.
        """
        runtime = self.config.docker_runtime
        if runtime is not None and _UNKNOWN_RUNTIME_ERROR_MARKER in (error.stdout + error.stderr):
            return DockerRuntimeNotRegisteredError(self.name, runtime)
        return None

    def _verify_gvisor_overlay_persistent_or_raise(self) -> None:
        """Raise when the configured gVisor runtime would give containers an ephemeral root fs.

        gVisor's default root overlay discards all root-filesystem writes on restart, so a
        runsc runtime registered without `--overlay2=none` would silently lose mngr's SSH
        provisioning the first time a host restarts. mngr cannot register the runtime itself
        (that needs root on the Docker host), so refuse to create such a host with an
        actionable :class:`DockerGvisorEphemeralRootfsError` instead.

        Only the local daemon's runtime registration is readable here; for a remote daemon the
        registration cannot be introspected, so a warning is emitted rather than a hard failure.
        """
        runtime = self.config.docker_runtime
        if runtime is None:
            return
        if self.config.host:
            logger.warning(
                "Cannot verify that remote Docker runtime '{}' persists container root filesystems; "
                "if it is gVisor (runsc) registered without {}, hosts will become unreachable after a "
                "restart.",
                runtime,
                _GVISOR_PERSISTENT_OVERLAY_RUNTIME_ARG,
            )
            return
        if _is_gvisor_runtime_rootfs_ephemeral(runtime, _read_local_docker_runtime_spec_by_name()):
            raise DockerGvisorEphemeralRootfsError(self.name, runtime)

    # Container Discovery Helpers

    def _find_container_by_host_id(self, host_id: HostId) -> docker.models.containers.Container | None:
        """Find a Docker container by host_id label."""
        if host_id in self._container_cache_by_id:
            container = self._container_cache_by_id[host_id]
            try:
                container.reload()
                return container
            except docker.errors.NotFound:
                self._container_cache_by_id.pop(host_id, None)

        try:
            containers = self._docker_client.containers.list(
                all=True,
                filters={"label": [f"{LABEL_HOST_ID}={host_id}", f"{LABEL_PROVIDER}={self.name}"]},
            )
        except docker.errors.DockerException as e:
            raise MngrError(f"Cannot connect to Docker daemon: {e}") from e

        if containers:
            container = containers[0]
            self._container_cache_by_id[host_id] = container
            return container
        return None

    def _find_container_by_name(self, name: HostName) -> docker.models.containers.Container | None:
        """Find this environment's Docker container for host ``name``.

        The host-name and provider labels carry no environment discriminator:
        two mngr environments with different ``MNGR_PREFIX`` values (e.g. two
        minds envs) both label their containers ``provider=docker`` +
        ``host_name=<name>``, so a label-only lookup can match another
        environment's container. Require the container's actual name to be the
        one ``host_container_name`` assigns, which scopes the match to this
        environment (the same prefix filter ``_list_containers`` applies to
        discovery). Containers are never renamed after creation -- ``mngr
        rename`` updates only the host record -- so name and label stay in
        lockstep.
        """
        try:
            containers = self._docker_client.containers.list(
                all=True,
                filters={"label": [f"{LABEL_HOST_NAME}={name}", f"{LABEL_PROVIDER}={self.name}"]},
            )
        except docker.errors.DockerException as e:
            raise MngrError(f"Cannot connect to Docker daemon: {e}") from e

        expected_container_name = host_container_name(self.mngr_ctx.config.prefix, name)
        for container in containers:
            if container.name == expected_container_name:
                return container
        return None

    def _list_containers(self) -> list[docker.models.containers.Container]:
        """List all Docker containers managed by this provider instance.

        Filters by LABEL_PROVIDER and also by the MNGR prefix in the container
        name.  The prefix filter prevents stale containers from other
        environments (e.g. interrupted test runs) from polluting discovery.
        """
        try:
            containers = self._docker_client.containers.list(
                all=True,
                filters={"label": [f"{LABEL_PROVIDER}={self.name}"]},
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            # Only a transport failure means the daemon is unreachable. A
            # docker.errors.APIError (the daemon answered with an error) is a
            # real fault and must propagate, not be mislabeled as unavailable.
            raise self._daemon_unreachable_error(f"Cannot connect to Docker daemon: {e}") from e

        prefix = self.mngr_ctx.config.prefix
        filtered: list[docker.models.containers.Container] = []
        for container in containers:
            name = container.name or ""
            if name.startswith(prefix):
                filtered.append(container)
            else:
                logger.trace("Ignoring container {} (prefix mismatch: expected {})", name, prefix)
        return filtered

    def _is_container_running(self, container: docker.models.containers.Container) -> bool:
        """Check if a container is running."""
        container.reload()
        return container.status == "running"

    def _raise_if_state_container_stopped(self, containers: list[docker.models.containers.Container]) -> None:
        """Raise ProviderUnavailableError if the singleton state container is present but stopped.

        ``containers`` comes from :meth:`_list_containers` (``all=True``), so the
        state container (which carries ``LABEL_PROVIDER`` + the type label) is
        included with a freshly-listed status -- reliable even for a long-lived
        cached provider instance whose ``_state_volume`` handle predates an
        external stop. A stopped state container makes every host-record read
        fail, which ``list_all_host_records`` masks as an empty list; treating it
        as unavailable keeps discovery from misreporting "zero hosts". An absent
        state container is left alone (the read-only emptiness guard / lazy
        create handles that); only the present-but-stopped case raises here.

        Requires the container's actual name to be the one
        ``state_container_name`` assigns to *this* environment. The type label
        carries no environment discriminator, and ``_list_containers``' prefix
        filter is a plain ``startswith``, so one environment's list also
        contains the state containers of every environment whose prefix extends
        its own (``minds-`` matches ``minds-staging-``). Matching the first
        labelled container in that list therefore let a sibling environment's
        stopped state container mark this provider unavailable -- Docker returns
        newest-created first, so quitting a newer env (which stops its state
        container) wedged an older env's discovery until that container was
        started again.
        """
        expected_container_name = state_container_name(
            self.mngr_ctx.config.prefix, str(self.mngr_ctx.get_profile_user_id())
        )
        for container in containers:
            labels = container.labels or {}
            if labels.get(STATE_CONTAINER_TYPE_LABEL) != STATE_CONTAINER_TYPE_VALUE:
                continue
            if container.name != expected_container_name:
                continue
            if container.status != "running":
                raise ProviderUnavailableError(
                    self.name,
                    "Docker state container is stopped; host records are unreachable",
                )
            return

    def _reconcile_recorded_ssh_port(
        self,
        container: docker.models.containers.Container,
        host_record: HostRecord,
        recorded_ssh_port: int,
    ) -> int:
        """Reconcile the recorded SSH port with the container's live port mapping.

        Docker assigns randomly-published host ports at container start and does
        not preserve them across a daemon restart (a reboot can even reshuffle
        ports between containers), so the port persisted at create time is only
        a hint. The container is ground truth: when the live mapping differs,
        the record is rewritten with the live port so later connections target
        the container instead of a dead (or wrong) port. Returns the effective
        port to connect to.

        Reads the port from the container's already-loaded attributes, so the
        happy path (port unchanged) costs no extra Docker API call.
        """
        try:
            live_ssh_port = self._read_container_ssh_port(container)
        except MngrError as e:
            # Reconciliation is best-effort healing: a container whose port
            # mapping cannot be read right now (e.g. it stopped in the window
            # since the caller's status check) must not break paths that
            # previously worked, so keep the recorded port.
            logger.warning(
                "Could not read live SSH port for host {} (keeping recorded port {}; container status {}; "
                "published container ports: {}): {}",
                host_record.certified_host_data.host_id,
                recorded_ssh_port,
                container.status,
                ", ".join(sorted(port for port, bindings in (container.ports or {}).items() if bindings)) or "none",
                e,
            )
            return recorded_ssh_port

        if live_ssh_port == recorded_ssh_port:
            return recorded_ssh_port

        logger.info(
            "SSH port for host {} changed from {} to {} (Docker reassigns published ports when the daemon "
            "restarts); updating host record",
            host_record.certified_host_data.host_id,
            recorded_ssh_port,
            live_ssh_port,
        )
        updated_record = host_record.model_copy_update(
            to_update(host_record.field_ref().last_discovered_ssh_port, live_ssh_port),
        )
        self._host_store.write_host_record(updated_record)
        return live_ssh_port

    def _create_host_from_container(
        self,
        container: docker.models.containers.Container,
    ) -> Host | None:
        """Create a Host object from a running Docker container.

        Returns None if the host record doesn't exist.

        The recorded SSH port is reconciled with the container's live port
        mapping first (healing records that went stale across a Docker daemon
        restart), so both connection setup and discovery converge on the live
        port.

        If a cached Host already exists for this host_id and the SSH
        connection details (host, port, key) have not changed, the cached
        Host is returned as-is to preserve the existing SSH connection.
        """
        labels = container.labels or {}
        host_id, name, provider_name, user_tags = parse_container_labels(labels)

        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            logger.warning("Skipped container {}: no host record", container.short_id)
            return None

        if (
            host_record.ssh_host is None
            or host_record.last_discovered_ssh_port is None
            or host_record.ssh_host_public_key is None
        ):
            logger.warning("Skipped container {}: missing SSH info (likely failed host)", container.short_id)
            return None

        ssh_host = host_record.ssh_host
        ssh_host_public_key = host_record.ssh_host_public_key
        ssh_port = self._reconcile_recorded_ssh_port(container, host_record, host_record.last_discovered_ssh_port)

        # Reuse the cached Host if the SSH details have not changed. A cached
        # Host still holding a stale pre-reconciliation port fails this check
        # and is replaced (the caller's cache eviction disconnects it).
        # This avoids creating a new pyinfra connector (and eventually a
        # new SSH connection) on every discovery poll when the underlying
        # container is the same.
        cached = self._host_by_id_cache.get(host_id)
        if isinstance(cached, Host):
            cached_name = cached.connector.name
            cached_port = cached.connector.host.data.get("ssh_port")
            if cached_name == ssh_host and cached_port == ssh_port:
                return cached

        # known_hosts entries are keyed by [host]:port, and a daemon restart can
        # hand this host a port that previously belonged to a different
        # container -- add_host_to_known_hosts replaces such a stale entry (same
        # key type) with this host's recorded key rather than failing
        # verification against it.
        add_host_to_known_hosts(
            self._known_hosts_path,
            ssh_host,
            ssh_port,
            ssh_host_public_key,
            host_id=host_id,
        )

        private_key_path, _ = self._get_ssh_keypair(host_id)
        pyinfra_host = self._create_pyinfra_host(
            ssh_host,
            ssh_port,
            private_key_path,
        )
        connector = PyinfraConnector(pyinfra_host)

        return Host(
            id=host_id,
            host_name=name,
            connector=connector,
            provider_instance=self,
            mngr_ctx=self.mngr_ctx,
            host_dir_override=_recorded_host_dir_override(host_record),
            on_updated_host_data=lambda callback_host_id, certified_data: self._on_certified_host_data_updated(
                callback_host_id, certified_data
            ),
        )

    def _create_host_from_host_record(
        self,
        host_record: HostRecord,
    ) -> OfflineHost:
        """Create an OfflineHost from a host record (for stopped/destroyed hosts).

        Wrapped so the offline host is readable (file reads served from its
        persisted volume) whether it is reached via ``get_host`` or
        ``to_offline_host``; the volume is resolved lazily, so this is free.
        """
        host_id = HostId(host_record.certified_host_data.host_id)
        return make_readable_offline_host(
            OfflineHost(
                id=host_id,
                certified_host_data=host_record.certified_host_data,
                provider_instance=self,
                mngr_ctx=self.mngr_ctx,
                host_dir_override=_recorded_host_dir_override(host_record),
                on_updated_host_data=lambda callback_host_id, certified_data: self._on_certified_host_data_updated(
                    callback_host_id, certified_data
                ),
            )
        )

    # Core Lifecycle Methods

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
        """Create a new Docker container host.

        Build args are passed through to 'docker build' (if provided).
        Start args are passed through to 'docker run' for resource limits,
        volumes, ports, network, etc. Published ports become `-p` specs beside
        the one for sshd, and their host-side endpoints are read back from the
        container once it runs.
        """
        declarations = tuple(published_ports or ())
        reject_sshd_port_declarations(self.name, declarations, CONTAINER_SSH_PORT)
        host_id = HostId.generate()
        logger.info("Creating host {} in {} ...", name, self.name)

        # Refuse up front (before the expensive image build) to create a host whose
        # configured gVisor runtime would give it an ephemeral root filesystem, which
        # would lose SSH provisioning on the first restart.
        self._verify_gvisor_overlay_persistent_or_raise()
        verify_ssh_bind_address_reachable(self.config)

        # Fail fast if a container with this name already exists, before the
        # expensive image build step.
        container_name = host_container_name(self.mngr_ctx.config.prefix, name)
        existing = self._find_container_by_name(name)
        if existing is not None:
            raise MngrError(
                f"A container named '{container_name}' already exists (id: {existing.short_id}). "
                f"Remove it with 'mngr destroy {name}' or 'docker rm -f {container_name}' first."
            )

        base_image = str(image) if image else (self.config.default_image or DEFAULT_IMAGE)
        # Docker keeps the last spelling of a repeated flag, so the configured
        # size caps go first and any explicit start arg overrides them.
        effective_start_args = (
            self._default_size_start_args()
            + tuple(self.config.default_start_args)
            + tuple(start_args or ())
            + swap_cap_for_caller_memory(start_args or ())
        )

        # Detect whether we're falling through to the default with no user customization
        is_using_default = not image and not build_args and not self.config.default_image
        if is_using_default:
            logger.warning(
                "No image or Dockerfile specified -- building from mngr default Dockerfile. "
                "Consider using your own Dockerfile (-b --file=<path> -b .) to include "
                "your project's dependencies for faster startup.",
            )

        progress = self.mngr_ctx.progress_reporter
        creating_host = CreatePhase.CREATING_HOST.step_id
        try:
            if build_args:
                # Build image from user-provided build args / Dockerfile
                build_tag = self._build_image_tag(host_id)
                with progress.step(_DOCKER_BUILD_STEP, "Building the image", creating_host):
                    image_name = self._build_image(build_args, build_tag)
            elif is_using_default:
                # Build from the mngr default Dockerfile so packages are pre-installed
                build_tag = self._build_image_tag(host_id)
                with progress.step(_DOCKER_BUILD_STEP, "Building the image", creating_host):
                    image_name = self._build_default_image(build_tag)
            else:
                # User specified an image (via --image or config default_image); pull it
                with progress.step(ProgressStepId("docker.pull"), "Pulling the image", creating_host):
                    image_name = self._pull_image(base_image)

            labels = build_container_labels(host_id, name, str(self.name), tags)

            is_isolated = self._resolve_isolation_for_new_host()
            # Fail fast (before doing any container work) if the user opted into
            # isolation but the daemon is too old to honor it.
            if is_isolated:
                self._check_isolation_supported()

            # Create the per-host volume directory before starting the container.
            # Required in both modes: the legacy mount needs it as the symlink
            # target, and the isolated mount needs it because `volume-subpath`
            # fails to bind if the path doesn't already exist inside the volume.
            if self.config.is_host_volume_created:
                self._ensure_host_volume_dir(host_id)

            with (
                progress.step(ProgressStepId("docker.start_container"), "Starting the container", creating_host),
                log_span("Creating Docker container", container_name=container_name),
            ):
                container = self._run_container(
                    image=image_name,
                    container_name=container_name,
                    labels=labels,
                    start_args=effective_start_args,
                    volume_mount_args=self._build_volume_mount_args(
                        host_id,
                        is_isolated=is_isolated,
                        volume_mount_path=self._configured_volume_mount_path_str(),
                        host_dir=str(self.host_dir),
                    ),
                    publish_specs=self._publish_specs_for_new_container(declarations),
                )
                published_endpoints = self._read_published_endpoints_or_remove_container(container, declarations)

        except docker.errors.APIError as e:
            failure_reason = str(e)
            logger.error("Host creation failed: {}", failure_reason)
            self._save_failed_host_record(
                host_id=host_id,
                host_name=name,
                tags=tags,
                failure_reason=failure_reason,
                build_log="",
            )
            raise MngrError(f"Failed to create Docker container: {e}") from e
        except MngrError as e:
            self._save_failed_host_record(
                host_id=host_id,
                host_name=name,
                tags=tags,
                failure_reason=str(e),
                build_log="",
            )
            raise

        self._container_cache_by_id[host_id] = container
        config = ContainerConfig(
            start_args=effective_start_args,
            published_ports=declarations,
            image=base_image,
            is_isolated_host_volume=is_isolated,
            volume_mount_path=self._configured_volume_mount_path_str(),
            host_dir=str(self.host_dir),
        )

        lifecycle_options = lifecycle if lifecycle is not None else HostLifecycleOptions()
        activity_config = lifecycle_options.to_activity_config(
            default_idle_timeout_seconds=self.config.default_idle_timeout,
            default_idle_mode=self.config.default_idle_mode,
            default_activity_sources=self.config.default_activity_sources,
        )

        now = datetime.now(timezone.utc)
        host_data = CertifiedHostData(
            idle_timeout_seconds=activity_config.idle_timeout_seconds,
            activity_sources=activity_config.activity_sources,
            host_id=str(host_id),
            host_name=str(name),
            user_tags=dict(tags) if tags else {},
            snapshots=[],
            tmux_session_prefix=self.mngr_ctx.config.prefix,
            created_at=now,
            updated_at=now,
            published_endpoints=tuple(published_endpoints),
        )

        # Mint this host's own client + host keypairs up front so the setup
        # helper's per-host resolution uses them for the new container instead
        # of falling back to a legacy shared pair from older hosts.
        load_or_create_per_host_client_keypair(self._keys_dir, host_id, DOCKER_SSH_KEY_NAME, DOCKER_KNOWN_HOSTS_NAME)
        load_or_create_per_host_host_keypair(self._keys_dir, host_id, DOCKER_HOST_KEY_NAME)

        try:
            host, ssh_host, ssh_port, host_public_key = self._setup_container_ssh_and_create_host(
                container=container,
                host_id=host_id,
                host_name=name,
                user_tags=tags,
                config=config,
                host_data=host_data,
                known_hosts=known_hosts,
                authorized_keys=authorized_keys,
            )
        except (MngrError, docker.errors.DockerException, OSError) as e:
            # Clean up the container on SSH setup failure to avoid orphans
            logger.warning("SSH setup failed, removing container: {}", e)
            try:
                container.remove(force=True)
            except docker.errors.DockerException:
                pass
            self._container_cache_by_id.pop(host_id, None)
            self._save_failed_host_record(
                host_id=host_id,
                host_name=name,
                tags=tags,
                failure_reason=str(e),
                build_log="",
            )
            raise MngrError(f"SSH setup failed for container {host_id}: {e}") from e

        return host

    def stop_host(
        self,
        host: HostInterface | HostId,
        create_snapshot: bool = True,
        timeout_seconds: float = 60.0,
    ) -> None:
        """Stop a Docker container.

        Unlike Modal, Docker supports native stop/start, so the container is
        stopped (not removed) and can be started again.
        """
        host_id = host.id if isinstance(host, HostInterface) else host
        logger.info("Stopping Docker container: {}", host_id)

        # Disconnect SSH before stopping (also disconnect the passed-in host
        # in case it is a different instance than the cached one).
        if isinstance(host, Host):
            host.disconnect()
        self._evict_cached_host(host_id)

        container = self._find_container_by_host_id(host_id)
        if container is not None:
            if create_snapshot and self._is_container_running(container):
                try:
                    with log_span("Creating snapshot before stop", host_id=str(host_id)):
                        self.create_snapshot(host_id, SnapshotName(f"stop-{uuid4().hex}"))
                except (MngrError, docker.errors.DockerException) as e:
                    logger.warning("Failed to create snapshot before stop: {}", e)

            try:
                container.stop(timeout=int(timeout_seconds))
            except docker.errors.DockerException as e:
                logger.warning("Error stopping container: {}", e)
        else:
            logger.debug("Container not found (may already be stopped)", host_id=str(host_id))

        # Update host record with stop reason
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is not None:
            updated_certified_data = host_record.certified_host_data.model_copy_update(
                to_update(host_record.certified_host_data.field_ref().stop_reason, HostState.STOPPED.value),
            )
            self._host_store.write_host_record(
                host_record.model_copy_update(
                    to_update(host_record.field_ref().certified_host_data, updated_certified_data),
                )
            )

        self._container_cache_by_id.pop(host_id, None)

    def start_host(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId | None = None,
    ) -> Host:
        """Start a stopped Docker container, optionally from a snapshot.

        If the container is already running, returns the existing host.
        If snapshot_id is provided, creates a new container from the snapshot image.
        Otherwise, restarts the stopped container (preserving filesystem state).
        """
        # A (re)started gVisor container comes up with a fresh root filesystem and
        # re-runs provisioning, so refuse to start one whose runtime would discard
        # those writes again on the next restart.
        self._verify_gvisor_overlay_persistent_or_raise()

        host_id = host.id if isinstance(host, HostInterface) else host

        container = self._find_container_by_host_id(host_id)

        # If container is running, return existing host
        if container is not None and self._is_container_running(container):
            host_obj = self._create_host_from_container(container)
            if host_obj is not None:
                if snapshot_id is not None:
                    logger.warning(
                        "Container {} is already running; ignoring snapshot_id. "
                        "Stop the host first to restore from a snapshot.",
                        host_id,
                    )
                # Install the (possibly freshly reconciled) Host in the cache so
                # a stale cached Host on a dead port is disconnected instead of
                # being served by later get_host calls (mirrors get_host and
                # discover_hosts).
                self._evict_cached_host(host_id, replacement=host_obj)
                return host_obj

        # Check for failed host
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is not None and host_record.certified_host_data.failure_reason is not None:
            raise MngrError(
                f"Host {host_id} failed during creation and cannot be started. "
                f"Reason: {host_record.certified_host_data.failure_reason}"
            )

        if snapshot_id is not None:
            # Create a new container from the snapshot image
            return self._start_from_snapshot(host_id, snapshot_id, host_record)

        # Native restart: just start the stopped container
        if container is not None:
            if host_record is None:
                raise HostNotFoundError(self.name, host_id)

            config = host_record.config
            if config is None:
                raise MngrError(f"Host {host_id} has no configuration and cannot be started.")

            # The record is the source of truth for the container's size (a
            # resize rewrites it), so re-apply it before the container comes up.
            self._apply_recorded_size(container, parse_container_size(config.start_args))
            with log_span("Starting stopped container", host_id=str(host_id)):
                container.start()

            self._container_cache_by_id[host_id] = container
            self._evict_cached_host(host_id)

            host_name = HostName(host_record.certified_host_data.host_name)
            user_tags = host_record.certified_host_data.user_tags

            restored_host, _, _, _ = self._setup_container_ssh_and_create_host(
                container=container,
                host_id=host_id,
                host_name=host_name,
                user_tags=user_tags,
                config=config,
                host_data=self._with_live_published_endpoints(host_record.certified_host_data, container, config),
            )

            self._evict_cached_host(host_id, replacement=restored_host)
            return restored_host

        # No container found, try snapshot restore
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        if not host_record.certified_host_data.snapshots:
            raise MngrError(
                f"Docker container {host_id} is not found and has no snapshots. "
                "Cannot restart. Create a new host instead."
            )

        # Use most recent snapshot
        sorted_snapshots = sorted(host_record.certified_host_data.snapshots, key=lambda s: s.created_at, reverse=True)
        return self._start_from_snapshot(host_id, SnapshotId(sorted_snapshots[0].id), host_record)

    def _with_live_published_endpoints(
        self,
        host_data: CertifiedHostData,
        container: docker.models.containers.Container,
        config: ContainerConfig,
    ) -> CertifiedHostData:
        """The host's certified data with its published endpoints re-read from the container that just started."""
        if not config.published_ports:
            return host_data
        return host_data.model_copy_update(
            to_update(
                host_data.field_ref().published_endpoints,
                tuple(self._read_published_endpoints(container, config.published_ports)),
            ),
        )

    def _start_from_snapshot(
        self,
        host_id: HostId,
        snapshot_id: SnapshotId,
        host_record: HostRecord | None,
    ) -> Host:
        """Start a host from a snapshot image."""
        verify_ssh_bind_address_reachable(self.config)
        if host_record is None:
            host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        snapshot_data: SnapshotRecord | None = None
        for snap in host_record.certified_host_data.snapshots:
            if snap.id == str(snapshot_id):
                snapshot_data = snap
                break

        if snapshot_data is None:
            raise SnapshotNotFoundError(self.name, snapshot_id)

        config = host_record.config
        if config is None:
            raise MngrError(f"Host {host_id} has no configuration.")

        host_name = HostName(host_record.certified_host_data.host_name)
        user_tags = host_record.certified_host_data.user_tags

        # Remove old container if it exists
        old_container = self._find_container_by_host_id(host_id)
        if old_container is not None:
            try:
                old_container.remove(force=True)
            except docker.errors.DockerException as e:
                logger.warning("Error removing old container before snapshot restore: {}", e)

        # Create new container from snapshot image
        image_id = snapshot_data.id
        logger.info("Restoring Docker container from snapshot", host_id=str(host_id), snapshot_id=str(snapshot_id))

        labels = build_container_labels(host_id, host_name, str(self.name), user_tags)
        container_name = host_container_name(self.mngr_ctx.config.prefix, host_name)

        effective_start_args = config.start_args

        # Replay the same isolation choice the host was created with.
        # Re-verify daemon support up front so a later daemon downgrade does
        # not surface as a confusing docker run failure.
        if config.is_isolated_host_volume:
            self._check_isolation_supported()

        try:
            new_container = self._run_container(
                image=image_id,
                container_name=container_name,
                labels=labels,
                start_args=effective_start_args,
                volume_mount_args=self._build_volume_mount_args(
                    host_id,
                    is_isolated=config.is_isolated_host_volume,
                    volume_mount_path=config.volume_mount_path,
                    host_dir=self._effective_host_dir_str(config),
                ),
                # Replayed from the declarations, not the create's -p specs, so the
                # restored container gets fresh host ports like its sshd does.
                publish_specs=self._publish_specs_for_new_container(config.published_ports),
            )
        except (MngrError, docker.errors.DockerException) as e:
            raise MngrError(f"Failed to create container from snapshot: {e}") from e

        self._container_cache_by_id[host_id] = new_container
        self._evict_cached_host(host_id)

        restored_host, _, _, _ = self._setup_container_ssh_and_create_host(
            container=new_container,
            host_id=host_id,
            host_name=host_name,
            user_tags=user_tags,
            config=config,
            host_data=self._with_live_published_endpoints(host_record.certified_host_data, new_container, config),
        )

        self._evict_cached_host(host_id, replacement=restored_host)
        return restored_host

    def destroy_host(self, host: HostInterface | HostId) -> None:
        """Destroy a Docker container permanently.

        Stops and removes the container, then marks the host record as
        DESTROYED via stop_reason. Snapshot records, snapshot images, and
        the host volume directory are preserved so gc_snapshots can
        age-gate their deletion (and so users can recover via
        ``mngr create --snapshot``). Use ``delete_host`` to permanently
        purge all records.

        Best-effort: each step is attempted, and a real failure (a resource that
        exists but could not be removed) is recorded and raised as a
        ``CleanupFailedGroup`` rather than aborting early or being silently swallowed.
        A resource that was already gone (``docker.errors.NotFound``) is benign. See
        specs/cleanup-error-aggregation.md.
        """
        host_id = host.id if isinstance(host, HostInterface) else host

        with collecting_cleanup_failures() as failures:
            # Stop the host first (without creating a snapshot since we're destroying).
            try:
                self.stop_host(host, create_snapshot=False)
            except docker.errors.NotFound:
                # Container already gone -- benign (defensive: stop_host happens to
                # swallow this today, but that is not part of its contract).
                pass
            except docker.errors.DockerException as e:
                logger.warning("Failed to stop container for host {}: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                        message=f"failed to stop container for host {host_id}: {e}",
                        host_id=host_id,
                    )
                )

            # Remove the container. A missing container is benign; any other Docker error
            # leaves the container behind.
            container = self._find_container_by_host_id(host_id)
            if container is not None:
                try:
                    container.remove(force=True)
                except docker.errors.NotFound:
                    pass
                except docker.errors.DockerException as e:
                    logger.warning("Failed to remove container for host {}: {}", host_id, e)
                    failures.append(
                        CleanupFailure(
                            category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                            message=f"failed to remove container for host {host_id}: {e}",
                            host_id=host_id,
                        )
                    )

            # Remove the per-host build image so built images don't pile up. The
            # container is gone, so force-removing drops mngr's tag.
            # Docker will handle the gc of image if no other references to it.
            try:
                self._remove_build_image(host_id)
            except docker.errors.NotFound:
                # Raced away by a concurrent gc deleting the same host -- benign.
                pass
            except docker.errors.DockerException as e:
                logger.warning("Failed to remove build image for host {}: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                        message=f"failed to remove build image for host {host_id}: {e}",
                        host_id=host_id,
                    )
                )

            # Mark the host record DESTROYED. A failure here leaves the record inconsistent.
            try:
                self._mark_host_destroyed(host_id)
            except MngrError as e:
                logger.warning("Failed to mark host {} destroyed: {}", host_id, e)
                failures.append(
                    CleanupFailure(
                        category=CleanupFailureCategory.OTHER,
                        message=f"failed to mark host {host_id} destroyed: {e}",
                        host_id=host_id,
                    )
                )

            # Cache eviction always runs (inside the `with` so it precedes any raise).
            self._container_cache_by_id.pop(host_id, None)
            self._evict_cached_host(host_id)

    def delete_host(self, host: HostInterface) -> None:
        """Permanently delete all records associated with a (destroyed) host.

        Re-runs ``destroy_host`` to clear any leftover container and build
        image, then removes the host's snapshot images, host volume directory,
        and host record. Called by gc_machines once a destroyed host has aged
        past ``destroyed_host_persisted_seconds``.

        Best-effort: every step is attempted, and a real failure (a resource
        that exists but could not be removed) is recorded and raised as a
        ``CleanupFailedGroup`` rather than aborting the GC sweep with a raw
        provider exception. The host record is deleted (the host forgotten)
        only when cleanup fully succeeds; if anything was left behind the
        record is kept so the next sweep can retry. See
        specs/cleanup-error-aggregation.md.
        """
        host_id = host.id

        with collecting_cleanup_failures() as failures:
            # Re-run destroy_host to clear any runtime resource an earlier
            # destroy left behind (a container it failed to remove, or a
            # FAILED/CRASHED host that was never destroyed). It converges to the
            # same end state on every call (already-gone resources are benign)
            # and removes the container before the build image, so the removal
            # never hits the 409 conflict a leftover container would otherwise
            # cause. Its cleanup failures fold into this sweep.
            try:
                self.destroy_host(host)
            except CleanupFailedGroup as group:
                collect_cleanup_failures(failures, group)

            host_record = self._host_store.read_host_record(host_id, use_cache=False)
            if host_record is not None:
                for snap in host_record.certified_host_data.snapshots:
                    try:
                        self._docker_client.images.remove(snap.id)
                    except docker.errors.NotFound:
                        pass
                    except docker.errors.DockerException as e:
                        logger.warning("Failed to remove snapshot image {} for host {}: {}", snap.id, host_id, e)
                        failures.append(
                            CleanupFailure(
                                category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                                message=f"failed to remove snapshot image {snap.id} for host {host_id}: {e}",
                                host_id=host_id,
                            )
                        )

            if self.config.is_host_volume_created:
                volume_id = self._volume_id_for_host(host_id)
                # remove_directory is idempotent on a missing path (DockerVolume's
                # `rm -rf` and LocalVolume's is_dir() guard both no-op), so an
                # exception here never means "there was no volume" -- it means the
                # volume data still exists and could not be removed. Record it as a
                # leak rather than dismissing it.
                try:
                    self._state_volume.remove_directory(f"volumes/{volume_id}")
                except (OSError, MngrError, docker.errors.DockerException) as e:
                    logger.warning("Failed to remove host volume for host {}: {}", host_id, e)
                    failures.append(
                        CleanupFailure(
                            category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                            message=f"failed to remove host volume for host {host_id}: {e}",
                            host_id=host_id,
                        )
                    )

        # Reached only if the cleanup above had no failures (the `with` raises
        # otherwise), so a failed cleanup keeps the host record for retry.
        self._host_store.delete_host_record(host_id)
        # Forget the host's pins (dead-endpoint GC) and its per-host keypairs;
        # both are useless once the host is permanently deleted. Benign local
        # cleanup past the point of no return (the record is gone), so an OS
        # error must not fail the deletion.
        if has_host_key_store(self._known_hosts_path):
            try:
                remove_host_key_record(self._known_hosts_path, host_id)
            except OSError as e:
                logger.trace("Failed to clean up host-key store for {}: {}", self._known_hosts_path, e)
        shutil.rmtree(per_host_key_dir(self._keys_dir, host_id), ignore_errors=True)
        self._container_cache_by_id.pop(host_id, None)
        self._evict_cached_host(host_id)

    def on_connection_error(self, host_id: HostId) -> None:
        """Clear all caches for a host on connection error."""
        self._container_cache_by_id.pop(host_id, None)
        self._evict_cached_host(host_id)
        self._host_store.clear_cache()

    # Discovery Methods

    def to_offline_host(self, host_id: HostId) -> OfflineHost:
        """Return an offline representation of the given host for use when it is unreachable."""
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        return self._create_host_from_host_record(host_record)

    def get_connection_error_fallback_state(self, host_id: HostId) -> HostState | None:
        """Report a still-running-but-unreadable container as UNKNOWN rather than CRASHED.

        The docker daemon is ground truth for container lifecycle and is
        reachable without inner SSH. When agent enumeration fails with a
        connection error (e.g. the inner sshd died -- "Error reading SSH
        protocol banner") but the daemon still reports the container as running,
        the host is up but we cannot read it from the inside, so mngr does not
        claim to know its state: ``HostState.UNKNOWN``. That keeps consumers such
        as minds' recovery flow from misclassifying a live container as offline
        (CRASHED) and skipping the stop step of a host restart, without asserting
        a positive "up" verdict off a read we could not complete. This follows
        the convention ``mngr_imbue_cloud`` uses for the identical condition (a
        running container whose inner SSH is unreachable; see
        ``derive_host_state_from_raw``), reached here by a different route:
        imbue_cloud reads container state out-of-band on its own listing path,
        whereas docker stays on the generic offline fallback and corrects the
        state through this hook. Returns ``None`` (default offline derivation)
        when no running container backs this host, or when the daemon cannot be
        reached to confirm one -- this hook runs inside the offline fallback,
        which must degrade gracefully rather than propagate.
        """
        try:
            container = self._find_container_by_host_id(host_id)
            if container is not None and self._is_container_running(container):
                return HostState.UNKNOWN
        except (
            docker.errors.DockerException,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            MngrError,
        ) as e:
            # The daemon was reachable during enumeration but dropped before this
            # out-of-band check (e.g. a daemon restart). A transport-level drop
            # surfaces as a requests ConnectionError/Timeout rather than a
            # DockerException (see _list_containers), so both are caught here.
            # Keep the default offline derivation instead of breaking the offline
            # fallback for this host.
            logger.warning("Could not read docker container state for host {} during fallback: {}", host_id, e)
        return None

    def get_host(
        self,
        host: HostId | HostName,
    ) -> HostInterface:
        """Get a host by ID or name."""
        if isinstance(host, HostId) and host in self._host_by_id_cache:
            return self._host_by_id_cache[host]

        host_obj: HostInterface | None = None

        if isinstance(host, HostId):
            container = self._find_container_by_host_id(host)
            if container is not None and self._is_container_running(container):
                host_obj = self._create_host_from_container(container)

            if host_obj is None:
                host_record = self._host_store.read_host_record(host)
                if host_record is not None:
                    host_obj = self._create_host_from_host_record(host_record)
        else:
            # Try this environment's container for that host name first (fast path)
            container = self._find_container_by_name(host)
            if container is not None and self._is_container_running(container):
                host_obj = self._create_host_from_container(container)

            # Fall back to host records (handles renamed hosts where label has old name)
            if host_obj is None:
                for host_record in self._host_store.list_all_host_records():
                    if host_record.certified_host_data.host_name == str(host):
                        record_host_id = HostId(host_record.certified_host_data.host_id)
                        # Check if the container is running (rename only changes the record, not labels)
                        record_container = self._find_container_by_host_id(record_host_id)
                        if record_container is not None and self._is_container_running(record_container):
                            host_obj = self._create_host_from_container(record_container)
                        else:
                            host_obj = self._create_host_from_host_record(host_record)
                        break

        if host_obj is not None:
            self._evict_cached_host(host_obj.id, replacement=host_obj)
            return host_obj

        raise HostNotFoundError(self.name, host)

    def discover_hosts(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> list[DiscoveredHost]:
        """Discover all Docker container hosts."""
        processed_host_ids: set[HostId] = set()

        # Never swallow a failure into an empty list: GC treats an empty host
        # list as "every volume is orphaned" and would delete every live host's
        # data. Raise ProviderUnavailableError on a transport failure so an empty
        # list always means "genuinely zero hosts". A docker.errors.APIError (the
        # daemon answered with an error) is a real fault and propagates instead.
        try:
            containers = self._list_containers()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            raise self._daemon_unreachable_error(f"Cannot list Docker hosts: {e}") from e

        # A present-but-stopped state container means host records are
        # unreachable: every read exec's into a stopped container, and
        # ``list_all_host_records`` swallows that into an empty list -- which
        # discovery would publish as "zero hosts", dropping every host (and, for
        # a long-lived cached provider instance, the read never restarts it).
        # Surface it as ProviderUnavailableError so an empty list still means
        # "genuinely zero hosts" and the retain-on-error path keeps last-known
        # hosts instead. Read-only discovery must not start it; the owning app
        # restarts it on launch.
        self._raise_if_state_container_stopped(containers)

        try:
            all_host_records = self._host_store.list_all_host_records()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            raise self._daemon_unreachable_error(f"Cannot list Docker hosts: {e}") from e
        record_by_host_id = {HostId(record.certified_host_data.host_id): record for record in all_host_records}

        # Map running containers by host_id, and harvest host names from labels.
        # We use this map below instead of h.get_name() so building DiscoveredHosts
        # does not trigger a per-host SSH read of data.json.
        container_by_host_id: dict[HostId, docker.models.containers.Container] = {}
        host_name_by_id: dict[HostId, HostName] = {}
        for container in containers:
            labels = container.labels or {}
            if LABEL_HOST_ID in labels:
                try:
                    host_id = HostId(labels[LABEL_HOST_ID])
                    container_by_host_id[host_id] = container
                    if LABEL_HOST_NAME in labels:
                        host_name_by_id[host_id] = HostName(labels[LABEL_HOST_NAME])
                except (KeyError, ValueError) as e:
                    logger.warning("Skipped container with invalid labels: {}", e)

        # Track (host, state) pairs so we can populate DiscoveredHost.host_state
        # without calling h.get_state() (which may SSH into the container).
        hosts_with_state: list[tuple[HostInterface, HostState]] = []

        # Process host records
        for host_record in all_host_records:
            host_id = HostId(host_record.certified_host_data.host_id)
            processed_host_ids.add(host_id)
            # Records always carry the canonical mngr-assigned name; prefer
            # this over container labels (which can be stale) when both exist.
            host_name_by_id[host_id] = HostName(host_record.certified_host_data.host_name)

            if host_id in container_by_host_id:
                container = container_by_host_id[host_id]
                if self._is_container_running(container):
                    try:
                        host_obj = self._create_host_from_container(container)
                        if host_obj is not None:
                            hosts_with_state.append((host_obj, HostState.RUNNING))
                            continue
                    except HostRecordUnreadableError:
                        # Strict parsing: a running container with an unreadable
                        # record must fail discovery loudly, not degrade to the
                        # stale offline view below.
                        raise
                    except (KeyError, ValueError, MngrError) as e:
                        logger.warning("Failed to create host from container {}: {}", host_id, e)

            # Not running or failed to create from container
            has_snapshots = len(host_record.certified_host_data.snapshots) > 0
            is_failed = host_record.certified_host_data.failure_reason is not None
            has_container = host_id in container_by_host_id

            should_include = is_failed or has_snapshots or has_container or include_destroyed
            if should_include:
                try:
                    host_obj = self._create_host_from_host_record(host_record)
                    # OfflineHost.get_state() uses certified data only (no SSH),
                    # so it's safe to call here unlike Host.get_state().
                    state = host_obj.get_state()
                    if state == HostState.DESTROYED and not include_destroyed:
                        continue
                    hosts_with_state.append((host_obj, state))
                except (OSError, ValueError, KeyError) as e:
                    logger.warning("Failed to create host from record {}: {}", host_id, e)

        # Include running containers without host records
        for host_id, container in container_by_host_id.items():
            if host_id in processed_host_ids:
                continue
            if self._is_container_running(container):
                try:
                    host_obj = self._create_host_from_container(container)
                    if host_obj is not None:
                        hosts_with_state.append((host_obj, HostState.RUNNING))
                except HostRecordUnreadableError:
                    # Strict parsing: a running container with an unreadable
                    # record must fail discovery loudly, not silently vanish.
                    raise
                except (KeyError, ValueError, MngrError) as e:
                    logger.warning("Failed to create host from container {}: {}", host_id, e)

        for h, _ in hosts_with_state:
            self._evict_cached_host(h.id, replacement=h)

        # Use names collected from records / labels so building the DiscoveredHost
        # list does not trigger an SSH read of data.json per running host; the
        # size likewise comes from the records already in hand.
        return [
            DiscoveredHost(
                host_id=h.id,
                host_name=host_name_by_id.get(h.id) or h.get_name(),
                provider_name=self.name,
                host_state=state,
                size=discovered_host_size_from_resources(self._recorded_resources(record_by_host_id.get(h.id))),
            )
            for h, state in hosts_with_state
        ]

    def get_host_resources(self, host: HostInterface) -> HostResources:
        """The caps recorded in the host's ``docker run`` arguments, filled in from the daemon's totals where uncapped.

        Reads only the host record, and the daemon's cached totals for a
        dimension with no recorded cap, never the container, so it answers the
        same for a stopped host and on the unreachable-host listing fallback.
        """
        return self._recorded_resources(self._host_store.read_host_record(host.id))

    def _recorded_resources(self, host_record: HostRecord | None) -> HostResources:
        """The size a host record's caps describe, with the daemon's totals standing in for an uncapped dimension."""
        if host_record is None or host_record.config is None:
            recorded_size = ContainerSize()
        else:
            recorded_size = parse_container_size(host_record.config.start_args)
        return host_resources_for_container(recorded_size, lambda: self._daemon_totals)

    def _apply_recorded_size(self, container: docker.models.containers.Container, size: ContainerSize) -> None:
        """Set ``size``'s caps on an existing container with ``docker update``; a no-op when nothing is capped.

        Works on a running or a stopped container: docker records the caps in
        the container's config and a stopped one picks them up when it starts.
        Raises MngrError with docker's own message when it refuses a value, or
        naming the timeout when the daemon does not answer.
        """
        update_args = docker_update_args(size)
        if not update_args:
            return
        with log_span("Applying the recorded size to container {}", container.short_id):
            try:
                self._run_docker_creation_command(["update", *update_args, str(container.id)])
            except ProcessTimeoutError as e:
                raise MngrError(f"Docker did not apply the size {list(update_args)} in time: {e}") from e
            except ProcessError as e:
                raise MngrError(f"Docker refused the size {list(update_args)}: {e.stderr.strip()}") from e

    def resize_host(self, host_id: HostId, request: ContainerSizeRequest) -> HostResources:
        """Rewrite the caps in the host's recorded ``docker run`` arguments and apply them to its container.

        The container (running or stopped) is updated first, so a value docker
        refuses leaves the record untouched; a host with no container (destroyed,
        or restorable only from a snapshot) just has its record rewritten, and
        the next start replays it. Returns the host's resulting resources.
        """
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)
        config = host_record.config
        if config is None:
            raise MngrError(f"Host {host_id} has no container configuration and cannot be resized.")

        resized_start_args = apply_size_request(config.start_args, request)
        resized_size = parse_container_size(resized_start_args)

        container = self._find_container_by_host_id(host_id)
        if container is not None:
            self._apply_recorded_size(container, resized_size)

        updated_config = config.model_copy_update(to_update(config.field_ref().start_args, resized_start_args))
        self._host_store.write_host_record(
            host_record.model_copy_update(to_update(host_record.field_ref().config, updated_config))
        )
        logger.debug("Recorded the new size for host {}: {}", host_id, list(resized_start_args))
        return host_resources_for_container(resized_size, lambda: self._daemon_totals)

    # Snapshot Methods

    def create_snapshot(
        self,
        host: HostInterface | HostId,
        name: SnapshotName | None = None,
    ) -> SnapshotId:
        """Create a snapshot of a Docker container via docker commit."""
        host_id = host.id if isinstance(host, HostInterface) else host

        container = self._find_container_by_host_id(host_id)
        if container is None:
            raise HostNotFoundError(self.name, host_id)

        if not self._is_container_running(container):
            raise MngrError(f"Cannot snapshot stopped container {host_id}")

        if name is None:
            name = SnapshotName(f"snapshot-{uuid4().hex}")

        # Warn about volume mounts (they are not captured in snapshots)
        host_record = self._host_store.read_host_record(host_id)
        if host_record is not None and host_record.config is not None:
            volume_args = [a for a in host_record.config.start_args if a.startswith("-v") or a.startswith("--volume")]
            if volume_args:
                logger.warning(
                    "Container has volume mounts that will NOT be captured in the snapshot: {}",
                    volume_args,
                )

        with log_span("Committing Docker container", host_id=str(host_id)):
            committed_image = container.commit(
                repository="mngr-snapshot",
                tag=f"{host_id}-{name}",
            )

        snapshot_id = SnapshotId(committed_image.id)
        created_at = datetime.now(timezone.utc)

        new_snapshot = SnapshotRecord(
            id=str(snapshot_id),
            name=str(name),
            created_at=created_at.isoformat(),
        )

        # Update host record with new snapshot
        host_record = self._host_store.read_host_record(host_id, use_cache=False)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        updated_certified_data = host_record.certified_host_data.model_copy_update(
            to_update(
                host_record.certified_host_data.field_ref().snapshots,
                list(host_record.certified_host_data.snapshots) + [new_snapshot],
            ),
        )
        self._set_certified_data_built_from_the_record(host_id, updated_certified_data)

        logger.info("Created snapshot: id={}, name={}", snapshot_id, name)
        return snapshot_id

    def list_snapshots(
        self,
        host: HostInterface | HostId,
    ) -> list[SnapshotInfo]:
        """List all snapshots for a Docker container."""
        host_id = host.id if isinstance(host, HostInterface) else host

        host_record = self._host_store.read_host_record(host_id)
        if host_record is None:
            return []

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
        """Delete a snapshot from a Docker container."""
        host_id = host.id if isinstance(host, HostInterface) else host

        with log_span("Deleting snapshot", snapshot_id=str(snapshot_id), host_id=str(host_id)):
            host_record = self._host_store.read_host_record(host_id, use_cache=False)
            if host_record is None:
                raise HostNotFoundError(self.name, host_id)

            snapshot_id_str = str(snapshot_id)
            updated_snapshots = [s for s in host_record.certified_host_data.snapshots if s.id != snapshot_id_str]

            if len(updated_snapshots) == len(host_record.certified_host_data.snapshots):
                raise SnapshotNotFoundError(self.name, snapshot_id)

            # Remove Docker image
            try:
                self._docker_client.images.remove(snapshot_id_str)
            except docker.errors.DockerException as e:
                logger.warning("Error removing snapshot image {}: {}", snapshot_id_str, e)

            # Update host record
            updated_certified_data = host_record.certified_host_data.model_copy_update(
                to_update(host_record.certified_host_data.field_ref().snapshots, updated_snapshots),
            )
            self._set_certified_data_built_from_the_record(host_id, updated_certified_data)

        logger.info("Deleted snapshot", snapshot_id=str(snapshot_id))

    # Volume Methods

    @staticmethod
    def _volume_id_for_host(host_id: HostId) -> VolumeId:
        """Derive a VolumeId from a HostId.

        Both IDs share the same 32-char hex suffix (``host-<hex>`` ->
        ``vol-<hex>``), so the mapping is a simple prefix swap.
        """
        return VolumeId(f"vol-{host_id.get_uuid().hex}")

    def list_volumes(self) -> list[VolumeInfo]:
        """List logical volumes stored on the state volume."""
        try:
            entries = self._state_volume.listdir("volumes")
        except (FileNotFoundError, OSError):
            return []

        volumes: list[VolumeInfo] = []
        for entry in entries:
            if entry.file_type == FileType.DIRECTORY:
                vol_name = entry.path.rsplit("/", 1)[-1]
                volume_id = VolumeId(vol_name)
                host_id = HostId(f"host-{volume_id.get_uuid().hex}")
                volumes.append(
                    VolumeInfo(
                        volume_id=volume_id,
                        name=vol_name,
                        size_bytes=0,
                        host_id=host_id,
                    )
                )
        return volumes

    def delete_volume(self, volume_id: VolumeId) -> None:
        """Delete a logical volume from the state volume."""
        self._state_volume.remove_directory(f"volumes/{volume_id}")

    def get_volume_for_host(self, host: HostInterface | HostId) -> HostVolume | None:
        """Get the host volume for a given host.

        Returns a HostVolume backed by a sub-folder of the state volume
        at volumes/vol-<host_hex>/. Returns None when host volumes are disabled.

        The returned volume is rooted at the host's *host_dir* (the HostVolume
        contract): when the host was created with a volume_mount_path above
        host_dir (e.g. the volume mounted at /home/user with host_dir at
        /home/user/.mngr), the volume is scoped down to host_dir's subpath so
        agent state stays addressable at the same relative paths.
        """
        if not self.config.is_host_volume_created:
            return None
        host_id = host.id if isinstance(host, HostInterface) else host
        volume_id = self._volume_id_for_host(host_id)
        scoped_volume = self._state_volume.scoped(f"volumes/{volume_id}")
        host_record = self._host_store.read_host_record(host_id)
        if host_record is not None and host_record.config is not None:
            record_config = host_record.config
            if record_config.volume_mount_path is not None and record_config.host_dir is not None:
                host_dir_in_volume = Path(record_config.host_dir).relative_to(Path(record_config.volume_mount_path))
                if str(host_dir_in_volume) != ".":
                    scoped_volume = scoped_volume.scoped(str(host_dir_in_volume))
        return HostVolume(volume=scoped_volume)

    def _ensure_host_volume_dir(self, host_id: HostId) -> None:
        """Ensure the volume directory for a host exists on the state volume."""
        volume_id = self._volume_id_for_host(host_id)
        self._state_volume.write_files({f"volumes/{volume_id}/.volume": b""})

    # Tag Methods (immutable)

    def get_host_tags(
        self,
        host: HostInterface | HostId,
    ) -> dict[str, str]:
        """Get user-defined tags for a host from container labels."""
        host_id = host.id if isinstance(host, HostInterface) else host

        container = self._find_container_by_host_id(host_id)
        if container is not None:
            labels = container.labels or {}
            tags_json = labels.get(LABEL_TAGS, "{}")
            try:
                return json.loads(tags_json)
            except (json.JSONDecodeError, TypeError):
                logger.warning("Invalid JSON in container tags label: {}", tags_json)
                return {}

        host_record = self._host_store.read_host_record(host_id)
        if host_record is not None:
            return dict(host_record.certified_host_data.user_tags)

        raise HostNotFoundError(self.name, host_id)

    def set_host_tags(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        raise MngrError("Docker provider does not support mutable tags. Tags are set at host creation time.")

    def add_tags_to_host(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        raise MngrError("Docker provider does not support mutable tags. Tags are set at host creation time.")

    def remove_tags_from_host(
        self,
        host: HostInterface | HostId,
        keys: Sequence[str],
    ) -> None:
        raise MngrError("Docker provider does not support mutable tags. Tags are set at host creation time.")

    def rename_host(
        self,
        host: HostInterface | HostId,
        name: HostName,
    ) -> HostInterface:
        """Rename a host (logical name only, container name unchanged)."""
        host_id = host.id if isinstance(host, HostInterface) else host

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

        host_record = self._host_store.read_host_record(host_id)
        if host_record is None:
            raise HostNotFoundError(self.name, host_id)

        if (
            host_record.ssh_host is None
            or host_record.last_discovered_ssh_port is None
            or host_record.ssh_host_public_key is None
        ):
            raise MngrError(f"Cannot get connector for host {host_id}: host has no SSH info (likely a failed host)")

        add_host_to_known_hosts(
            self._known_hosts_path,
            host_record.ssh_host,
            host_record.last_discovered_ssh_port,
            host_record.ssh_host_public_key,
            host_id=host_id,
        )

        private_key_path, _ = self._get_ssh_keypair(host_id)
        return self._create_pyinfra_host(
            host_record.ssh_host,
            host_record.last_discovered_ssh_port,
            private_key_path,
        )

    # Agent Data Persistence

    @property
    def is_agent_data_persistence_supported(self) -> bool:
        return True

    def list_persisted_agent_data_for_host(self, host_id: HostId) -> list[dict[str, Any]]:
        """List persisted agent data for a stopped host."""
        return self._host_store.list_persisted_agent_data_for_host(host_id)

    def persist_agent_data(self, host_id: HostId, agent_data: Mapping[str, object]) -> None:
        """Persist agent data to the local file store."""
        self._host_store.persist_agent_data(host_id, dict(agent_data))

    def remove_persisted_agent_data(self, host_id: HostId, agent_id: AgentId) -> None:
        """Remove persisted agent data."""
        self._host_store.remove_persisted_agent_data(host_id, agent_id)

    # Outer Host Access

    def _outer_machine_id(self) -> str | None:
        """Stable id for the actual outer machine (the docker daemon's host).

        All containers managed by this provider share the same daemon and so
        share the same outer. Returns None when the outer is not accessible
        (e.g. tcp:// daemon).
        """
        url = self.config.host
        if not url or url.startswith("unix://"):
            return "local"
        parsed = urlparse(url)
        if parsed.scheme == "ssh":
            if not parsed.hostname:
                return None
            user = parsed.username or "default"
            port = parsed.port or 22
            return f"ssh:{user}@{parsed.hostname}:{port}"
        return None

    def outer_host_id_for(self, host_id: HostId) -> str | None:
        """Stable id for the outer of `host_id` -- shared across all containers on this daemon."""
        if self._host_store.read_host_record(host_id, use_cache=False) is None:
            raise HostNotFoundError(self.name, host_id)
        machine = self._outer_machine_id()
        if machine is None:
            return None
        return f"outer:{self.name}:{machine}"

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        """Open the outer host (the docker daemon's host machine).

        - Local socket / unix:// → outer = the local machine.
        - ssh://user@host[:port] → outer = the SSH-reachable VM (credentials
          come from the user's ~/.ssh/config + ssh-agent).
        - tcp://... → no accessible outer (returns None).

        Raises HostNotFoundError if host_id is unknown to this provider.
        """
        if self._host_store.read_host_record(host_id, use_cache=False) is None:
            raise HostNotFoundError(self.name, host_id)

        outer = self._build_outer_host(host_id)
        try:
            yield outer
        finally:
            if outer is not None:
                outer.disconnect()

    def _build_outer_host(self, host_id: HostId) -> OuterHostInterface | None:
        """Build an OuterHost (or None) for the docker daemon's host machine."""
        docker_host_url = self.config.host
        if not docker_host_url or docker_host_url.startswith("unix://"):
            pyinfra_host = create_local_pyinfra_host()
            return OuterHost(
                id=host_id,
                connector=PyinfraConnector(pyinfra_host),
                mngr_ctx=self.mngr_ctx,
            )
        parsed = urlparse(docker_host_url)
        if parsed.scheme == "ssh":
            if not parsed.hostname:
                logger.warning("Cannot parse hostname from DOCKER_HOST URL {}", docker_host_url)
                return None
            pyinfra_host = create_ssh_pyinfra_host_using_user_config(
                hostname=parsed.hostname,
                port=parsed.port,
                user=parsed.username,
            )
            return OuterHost(
                id=host_id,
                connector=PyinfraConnector(pyinfra_host),
                mngr_ctx=self.mngr_ctx,
            )
        # tcp://, http://, https://, or anything else: no SSH-accessible outer.
        return None

    # Lifecycle Methods

    def close(self) -> None:
        """Clean up the Docker client connection."""
        if "_docker_client" in self.__dict__:
            try:
                ssh_client = _ssh_client_of(self._docker_client)
                if ssh_client is not None:
                    _log_ssh_connection_state_before_close(self.name, ssh_client)
                _close_docker_client_releasing_its_ssh_proxy_command(self._docker_client)
            except (OSError, docker.errors.DockerException) as e:
                logger.warning("Ignored error closing Docker client: {}", e)
            except SSHException as e:
                logger.info("Closing Docker provider {}'s ssh:// client raised {}", self.name, type(e).__name__)
                raise
