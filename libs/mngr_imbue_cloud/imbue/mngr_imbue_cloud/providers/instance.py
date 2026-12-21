"""ImbueCloudProvider: discover, destroy, delete leased pool hosts.

Lease creation is intentionally NOT done as part of `mngr create --provider
imbue_cloud_<account>`. Users go through `mngr imbue_cloud claim` (which is
the analogue of today's minds LEASED flow consolidated into the plugin).
That command produces a lease, registers the host with the connector, and
runs the rename + label + env-injection sequence in 2 SSH round trips.

This provider's responsibilities are then:
- `discover_hosts` -- list this account's leased hosts via the connector.
- `get_host` -- build a Host pointing at the leased VPS:container_ssh_port.
- `destroy_host` -- wipe the user's data on the leased VPS (container, named
  volumes, per-host btrfs subvolume under ``/mngr-btrfs/``, ``docker system
  prune``, ``/root`` and ``/tmp`` content) and release the lease back to the
  pool. The privacy-first ordering means the agent's data is gone before the
  connector flips the row to ``released`` and destroys the leased slice's VM, so
  the data wipe is belt-and-suspenders.
- `delete_host` -- called by mngr's GC after the destroyed-host grace
  period. Same flow as ``destroy_host``; treated as a no-op when the lease
  has already been released.
- `start_host` -- start the docker container on the VPS (no-op for an
  already-destroyed host; ``destroy_host`` is terminal for imbue_cloud).
- `stop_host` -- stop the docker container on the VPS without releasing
  the lease (use ``mngr stop`` when you intend to resume the workspace
  later on the same VPS).
"""

import json
import shlex
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import closing
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from pathlib import PurePosixPath
from threading import Lock
from threading import RLock
from typing import Any
from typing import Final
from typing import assert_never

import httpx2
import paramiko
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.errors import PublishedPortUnsupportedError
from imbue.mngr.errors import SnapshotsNotSupportedError
from imbue.mngr.hosts.background_tasks import determine_agent_probe_result
from imbue.mngr.hosts.common import check_agent_type_known
from imbue.mngr.hosts.common import resolve_alternate_process_name_prefixes
from imbue.mngr.hosts.common import resolve_expected_process_name
from imbue.mngr.hosts.common import timestamp_to_datetime
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.hosts.offline_host import make_readable_offline_host
from imbue.mngr.hosts.outer_host import OuterHost
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import BoundedHostRead
from imbue.mngr.interfaces.data_types import BoundedProviderDiscoveryResult
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CleanupFailure
from imbue.mngr.interfaces.data_types import CleanupFailureCategory
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostLifecycleOptions
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.interfaces.data_types import VolumeInfo
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import HostDiscoveryReadRegistry
from imbue.mngr.interfaces.provider_instance import build_agent_details_from_offline_ref
from imbue.mngr.interfaces.provider_instance import discover_hosts_within_per_host_timeout
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import CreatePhase
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import VolumeId
from imbue.mngr.primitives import read_checked_out_branch
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.providers.host_access_manifest import host_access_per_host_dir
from imbue.mngr.providers.host_dir_layouts import host_dir_fallbacks
from imbue.mngr.providers.listing_utils import build_lifecycle_probe_reading
from imbue.mngr.providers.listing_utils import build_outer_listing_collection_script
from imbue.mngr.providers.listing_utils import parse_listing_collection_output
from imbue.mngr.providers.ssh_utils import add_host_to_known_hosts
from imbue.mngr.providers.ssh_utils import create_pyinfra_host
from imbue.mngr.providers.ssh_utils import load_or_create_ssh_keypair
from imbue.mngr.providers.ssh_utils import save_ssh_keypair
from imbue.mngr.providers.ssh_utils import wait_for_sshd
from imbue.mngr.utils.activity_time import compute_idle_seconds
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr.utils.file_utils import read_json_dict
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.progress import NestedProgressReporter
from imbue.mngr.utils.ssh import build_ssh_connect_command
from imbue.mngr.utils.thread_cleanup import mngr_executor
from imbue.mngr_imbue_cloud.config import ImbueCloudProviderConfig
from imbue.mngr_imbue_cloud.config import get_provider_data_dir
from imbue.mngr_imbue_cloud.connector.auth_helper import get_active_token
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.data_types import LeaseAttributes
from imbue.mngr_imbue_cloud.data_types import parse_imbue_cloud_build_args
from imbue.mngr_imbue_cloud.errors import FastPathUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudConnectorError
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.errors import ImbueCloudLeaseUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudUnreachableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceHeldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceRetiredError
from imbue.mngr_imbue_cloud.errors import RepoIdentityError
from imbue.mngr_imbue_cloud.errors import UnrecognizedWorkspaceStatusError
from imbue.mngr_imbue_cloud.errors import WORKSPACE_HELD_MESSAGE
from imbue.mngr_imbue_cloud.errors import WORKSPACE_RETIRED_MESSAGE
from imbue.mngr_imbue_cloud.errors import WorkspaceStartFailedError
from imbue.mngr_imbue_cloud.errors import WorkspaceStartTimeoutError
from imbue.mngr_imbue_cloud.errors import WorkspacesEndpointUnavailableError
from imbue.mngr_imbue_cloud.hosts.host import ImbueCloudHost
from imbue.mngr_imbue_cloud.interfaces import LeasePublishedEndpointsInterface
from imbue.mngr_imbue_cloud.primitives import FAST_PATH_ADOPTABLE_START_ARGS
from imbue.mngr_imbue_cloud.primitives import FastMode
from imbue.mngr_imbue_cloud.primitives import IMBUE_CLOUD_CLIENT_KEY_NAME
from imbue.mngr_imbue_cloud.primitives import IMBUE_CLOUD_HOST_ACCESS_MANIFEST
from imbue.mngr_imbue_cloud.primitives import IMBUE_CLOUD_KNOWN_HOSTS_NAME
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import POOL_HOST_SERVICES_AGENT_NAME
from imbue.mngr_imbue_cloud.primitives import WORKSPACE_PRIMARY_AGENT_LABEL
from imbue.mngr_imbue_cloud.providers.adoption import BoundEndpoints
from imbue.mngr_imbue_cloud.providers.adoption import PARAMIKO_CONNECTION_FAILURES
from imbue.mngr_imbue_cloud.providers.adoption import ParamikoSliceVmAccess
from imbue.mngr_imbue_cloud.providers.adoption import SliceAdoptionTarget
from imbue.mngr_imbue_cloud.providers.adoption import ensure_adopted
from imbue.mngr_imbue_cloud.providers.adoption import invalidate_adoption_verification
from imbue.mngr_imbue_cloud.providers.adoption import is_slice_lease
from imbue.mngr_imbue_cloud.providers.adoption import rebind_host_key_pins_to_endpoints
from imbue.mngr_imbue_cloud.providers.adoption import record_bound_endpoints
from imbue.mngr_imbue_cloud.providers.listing import derive_host_state_from_raw
from imbue.mngr_imbue_cloud.providers.listing import derive_offline_note_from_raw
from imbue.mngr_imbue_cloud.providers.listing import host_resources_for_machine
from imbue.mngr_imbue_cloud.providers.rebuild import build_delegated_vps_provider
from imbue.mngr_imbue_cloud.providers.rebuild import build_slice_rebuild_provider
from imbue.mngr_imbue_cloud.providers.slice_provider import read_container_ca_trust_files_from_vm
from imbue.mngr_imbue_cloud.providers.wipe import build_pool_host_wipe_script
from imbue.mngr_imbue_cloud.repo_identity import canonicalize_repo_source
from imbue.mngr_imbue_cloud.slices.published_ports import declarations_missing_from_wire
from imbue.mngr_imbue_cloud.slices.published_ports import published_endpoints_from_wire
from imbue.mngr_imbue_cloud.wire_types import LeaseResult
from imbue.mngr_imbue_cloud.wire_types import LeasedHostInfo
from imbue.mngr_imbue_cloud.wire_types import WorkspaceInfo
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStatus
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStopKind
from imbue.mngr_imbue_cloud.workspace_lifecycle import is_owner_startable
from imbue.mngr_vps.container_setup import docker_inspect_running
from imbue.mngr_vps.container_setup import start_container_sshd
from imbue.mngr_vps.host_setup import apply_host_setup_on_outer
from imbue.mngr_vps.instance import VpsProvider
from imbue.mngr_vps.primitives import VpsInstanceId

_SSH_WAIT_TIMEOUT_SECONDS: Final[float] = 120.0
# A workspace start may restore the VM from object storage onto a fresh box
# (download + boot + container relaunch), so the poll window is generous.
_WORKSPACE_START_TIMEOUT_SECONDS: Final[float] = 1200.0
_WORKSPACE_START_POLL_SECONDS: Final[float] = 5.0
# Provisional: picked with no imbue_cloud-specific data on a safe concurrent-SSH
# ceiling (mngr_vps uses 32 for a different provider; not assumed to transfer).
# Bump once MIND-230 gets an answer from whoever owns the imbue_cloud backend.
_DISCOVERY_MAX_WORKERS: Final[int] = 8


def _resolve_fast_path_attributes(attributes: LeaseAttributes) -> LeaseAttributes:
    """Canonicalize repo_url and require repo_url + repo_branch_or_tag for the fast path.

    The fast path adopts a pre-baked host only when the request's repo and branch
    genuinely match what was baked (decision 6 of the fast-path-matching spec): it
    must never match on a subset. Any failure to establish a sound identity --
    missing repo_url/branch, or a local path with no resolvable ``origin`` --
    raises ``FastPathUnavailableError`` so the caller falls back to the slow path
    (which rebuilds the user's exact spec) rather than adopting the wrong host.
    """
    if not attributes.repo_url or not attributes.repo_branch_or_tag:
        raise FastPathUnavailableError(
            "fast_mode=require needs both a repo_url and a repo_branch_or_tag to match a pool host; "
            f"got repo_url={attributes.repo_url!r}, repo_branch_or_tag={attributes.repo_branch_or_tag!r}"
        )
    try:
        canonical_repo_url = canonicalize_repo_source(attributes.repo_url)
    except RepoIdentityError as exc:
        raise FastPathUnavailableError(
            f"cannot establish a canonical repo identity for fast_mode=require: {exc}"
        ) from exc
    return attributes.model_copy_update(to_update(attributes.field_ref().repo_url, canonical_repo_url))


def _read_sftp_file(sftp: paramiko.SFTPClient, path: str) -> bytes:
    """Read a remote file whole; raises ``FileNotFoundError`` when it is absent."""
    with sftp.open(path, "r") as remote:
        return remote.read()


def _read_first_existing_host_record(
    data_json_paths: Sequence[str],
    read_candidate: Callable[[str], bytes],
    vps_address: str,
) -> tuple[bytes, str]:
    """Return the first candidate's contents and its path; raise if none exist.

    Only a missing file falls through to the next layout -- any other read
    failure propagates, so a permissions or transport problem is never mistaken
    for "this host uses the other layout".
    """
    for candidate_path in data_json_paths:
        try:
            return read_candidate(candidate_path), candidate_path
        except FileNotFoundError:
            continue
    raise MngrError(f"no host record found on leased host {vps_address} at any of: {', '.join(data_json_paths)}")


def _open_strict_root_ssh_client(
    *,
    address: str,
    port: int,
    private_key_path: Path,
    known_hosts_path: Path,
    connect_timeout_seconds: float,
) -> paramiko.SSHClient:
    """Connect as root, refusing any host key not pinned in ``known_hosts_path``.

    Raises ``MngrError`` when the known_hosts file cannot be loaded, and lets
    a connect failure (one of ``PARAMIKO_CONNECTION_FAILURES``) through, the client
    closed, so the caller can decide whether it is worth retrying.
    """
    client = paramiko.SSHClient()
    try:
        client.load_host_keys(str(known_hosts_path))
    except OSError as exc:
        raise MngrError(f"failed to load known_hosts {known_hosts_path}: {exc}") from exc
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        client.connect(
            hostname=address,
            port=port,
            username="root",
            key_filename=str(private_key_path),
            allow_agent=False,
            look_for_keys=False,
            timeout=connect_timeout_seconds,
        )
    except PARAMIKO_CONNECTION_FAILURES:
        client.close()
        raise
    return client


def _connect_to_leased_container(
    *,
    vps_address: str,
    container_ssh_port: int,
    private_key_path: Path,
    known_hosts_path: Path,
    connect_timeout_seconds: float,
    sshd_wait_timeout_seconds: float,
) -> paramiko.SSHClient:
    """Open a strictly host-key-checked root connection to a just-leased container.

    The connector's lease authenticated to this same sshd moments before it
    answered, so the first attempt is expected to succeed and is not preceded
    by a readiness probe; only a failed attempt waits for the sshd and tries
    once more. A refused host key or client key is not a not-yet-ready sshd,
    so it fails at once. Raises ``MngrError`` when the connect fails for good.
    """
    try:
        return _open_strict_root_ssh_client(
            address=vps_address,
            port=container_ssh_port,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            connect_timeout_seconds=connect_timeout_seconds,
        )
    except (paramiko.BadHostKeyException, paramiko.AuthenticationException) as exc:
        raise MngrError(f"SSH connect to leased container {vps_address}:{container_ssh_port} failed: {exc}") from exc
    except PARAMIKO_CONNECTION_FAILURES as exc:
        logger.debug(
            "First SSH connect to leased container {}:{} failed ({}); waiting for its sshd",
            vps_address,
            container_ssh_port,
            exc,
        )
    wait_for_sshd(vps_address, container_ssh_port, sshd_wait_timeout_seconds)
    try:
        return _open_strict_root_ssh_client(
            address=vps_address,
            port=container_ssh_port,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            connect_timeout_seconds=connect_timeout_seconds,
        )
    except PARAMIKO_CONNECTION_FAILURES as exc:
        raise MngrError(f"SSH connect to leased container {vps_address}:{container_ssh_port} failed: {exc}") from exc


def _rewrite_container_host_name(
    *,
    vps_address: str,
    container_ssh_port: int,
    private_key_path: Path,
    known_hosts_path: Path,
    new_host_name: str,
    # Candidate container-internal host-record paths, tried in order. The
    # caller passes its configured layout first, then the other declutter-era
    # layout, so a new-layout client can lease a not-yet-rebaked old-layout
    # pool host and vice versa.
    data_json_paths: Sequence[str],
    connect_timeout_seconds: float = 30.0,
) -> str:
    """Rewrite ``data.json``'s ``host_name`` field on the leased container.

    Returns the host_dir the winning candidate lived in. The caller records it:
    finding the record is the only proof of which layout this pool host was
    baked with, and without it the host object built next addresses the
    configured layout instead -- which for a mismatched client means the
    pre-baked agent's ``data.json`` reads as missing and the adopt fast path
    silently degrades to a full create against an already-provisioned container.

    The pool host's ``<host_dir>/data.json`` was written at bake time with the
    bake's per-bake unique placeholder host name (``pool-<hex>-host``).
    The DEFAULT_WORKSPACE_TEMPLATE bootstrap reads that file to decide what to name the initial
    chat agent (see ``default-workspace-template/system/libs/bootstrap/src/bootstrap/
    manager.py:_read_host_name``). Without this rewrite, every lease would
    end up with a chat agent named after the bake's placeholder instead
    of the user's chosen workspace name.

    Implementation: SFTP download -> mutate the parsed dict -> SFTP upload.
    Avoids the shell-quoting hazards of an inline ``python3 -c`` over
    ``exec_command`` (the host name flows through user input ultimately,
    so single/double-quote escaping has to be 100% airtight).

    Raises ``MngrError`` on any SSH, SFTP, or JSON failure -- a wrong
    ``host_name`` is exactly the bug this exists to prevent, so a silent
    fallback would re-introduce it.
    """
    client = _connect_to_leased_container(
        vps_address=vps_address,
        container_ssh_port=container_ssh_port,
        private_key_path=private_key_path,
        known_hosts_path=known_hosts_path,
        connect_timeout_seconds=connect_timeout_seconds,
        sshd_wait_timeout_seconds=_SSH_WAIT_TIMEOUT_SECONDS,
    )
    try:
        sftp = client.open_sftp()
        try:
            raw, data_json_path = _read_first_existing_host_record(
                data_json_paths, lambda path: _read_sftp_file(sftp, path), vps_address
            )
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise MngrError(f"{data_json_path} on leased host {vps_address} is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise MngrError(f"{data_json_path} on leased host {vps_address} did not parse to an object")
            data["host_name"] = new_host_name
            payload = json.dumps(data, indent=2).encode()
            with sftp.open(data_json_path, "w") as remote:
                remote.write(payload)
            return str(PurePosixPath(data_json_path).parent)
        finally:
            try:
                sftp.close()
            except (paramiko.SSHException, OSError):
                pass
    finally:
        try:
            client.close()
        except (paramiko.SSHException, OSError):
            pass


# How each non-running wire status surfaces as an mngr host state. Every
# status maps to its literal counterpart: a stopping host really is
# mid-stop (its upload is in flight and the connector refuses starts until
# it lands on stopped), so rendering it as an already-startable STOPPED
# would offer an action the server rejects.
WORKSPACE_HOST_STATE_BY_STATUS: Final[dict[WorkspaceStatus, HostState]] = {
    WorkspaceStatus.STOPPING: HostState.STOPPING,
    WorkspaceStatus.STOPPED: HostState.STOPPED,
    WorkspaceStatus.STARTING: HostState.STARTING,
    WorkspaceStatus.CRASHED: HostState.CRASHED,
    # A wire status this client version does not recognize (a newer server):
    # observed but not actionable, and never treated as absent.
    WorkspaceStatus.UNKNOWN: HostState.UNKNOWN,
}


@pure
def _includes_services_agent(agent_refs: Sequence[DiscoveredAgent]) -> bool:
    return any(str(ref.agent_name) == POOL_HOST_SERVICES_AGENT_NAME for ref in agent_refs)


@pure
def _find_lease_for_host(leases: Iterable[LeasedHostInfo], host_id: HostId) -> LeasedHostInfo | None:
    return next((lease for lease in leases if lease.host_id == str(host_id)), None)


@pure
def _synthesize_services_agent_for_lifecycle_entry(
    entry: WorkspaceInfo, host_id: HostId, provider_name: ProviderInstanceName
) -> DiscoveredAgent:
    """The services-agent stub for a non-running host with no cached record of that agent.

    The pool row's ``agent_id`` is the host's pre-baked ``system-services`` agent
    by construction, so the stub can honestly carry that agent's name and its
    ``is_primary`` label. Without the label, consumers that recognize a host's
    primary agent by it (e.g. a ``has(agent.labels.is_primary)`` agent filter)
    would drop a stopped host that was never seen running from this install, or
    whose cached agents lack the services agent, even though the lifecycle
    listing reports it.
    """
    return DiscoveredAgent(
        agent_id=AgentId(entry.agent_id),
        agent_name=AgentName(POOL_HOST_SERVICES_AGENT_NAME),
        host_id=host_id,
        provider_name=provider_name,
        certified_data={
            "id": entry.agent_id,
            "name": POOL_HOST_SERVICES_AGENT_NAME,
            "labels": {WORKSPACE_PRIMARY_AGENT_LABEL: "true"},
        },
    )


@pure
def leased_info_from_workspace(record: WorkspaceInfo) -> LeasedHostInfo:
    """Project a running host's sync record into the LeasedHostInfo shape the lease paths use."""
    if record.vps_address is None or record.ssh_port is None or record.container_ssh_port is None:
        raise ImbueCloudConnectorError(f"running host record {record.host_db_id} is missing placement coordinates")
    return LeasedHostInfo(
        host_db_id=record.host_db_id,
        vps_address=record.vps_address,
        ssh_port=record.ssh_port,
        ssh_user=record.ssh_user,
        container_ssh_port=record.container_ssh_port,
        agent_id=record.agent_id,
        host_id=record.host_id,
        host_name=record.host_name,
        attributes=record.attributes,
        leased_at=record.leased_at,
        outer_host_public_key=record.outer_host_public_key,
        container_host_public_key=record.container_host_public_key,
        published_ports=record.published_ports,
    )


def _published_endpoints_of_lease(lease: LeasedHostInfo) -> list[PublishedEndpoint]:
    """The lease's published ports as endpoints at the box's address (specs/published-ports)."""
    return published_endpoints_from_wire(lease.published_ports, lease.vps_address)


@pure
def should_read_container_ca_trust_from_vm(*, is_slice: bool) -> bool:
    """Whether a leased container rebuild must re-read the tier CA trust from its slice VM.

    Only a slice's container trusts a CA (the connector and analytics reach it
    by certificate, never by a static key); every other rebuild (an OVH host)
    authorizes keys the normal way and needs no CA trust files.
    """
    return is_slice


def _workspace_start_failed_error(host_id: HostId, transition_error: str | None) -> WorkspaceStartFailedError:
    return WorkspaceStartFailedError(f"host {host_id} failed to start: {transition_error or 'unknown error'}")


def _workspace_abandoned_error(host_id: HostId, transition_error: str | None) -> WorkspaceStartFailedError:
    return WorkspaceStartFailedError(
        f"host {host_id} was abandoned ({transition_error or 'no reason recorded'}); "
        "restore its data from backup onto a fresh host"
    )


def _unrecognized_workspace_status_error(host_id: HostId) -> UnrecognizedWorkspaceStatusError:
    return UnrecognizedWorkspaceStatusError(
        f"host {host_id} is in a state this app version does not recognize; update the app to manage it"
    )


class _WorkspaceStartPollState(MutableModel):
    """Mutable bookkeeping for one host-start poll, advanced once per probe."""

    is_start_requested: bool = Field(default=False, description="Whether this poll has issued its start request")
    last_observed_status: WorkspaceStatus | None = Field(
        default=None, description="Most recent status the poll observed"
    )
    last_transition_error: str | None = Field(
        default=None, description="Most recent non-empty transition_error the poll observed"
    )


def _advance_workspace_start(
    client: "ImbueCloudConnectorClient",
    # Fetched per probe (not once for the whole poll) so a poll outliving the
    # access token's remaining validity keeps authenticating: the provider's
    # token helper refreshes near expiry, and a token minted 20 minutes ago
    # would otherwise surface mid-poll as a bare 401 instead of a start error.
    token_provider: Callable[[], SecretStr],
    host_db_id: str,
    host_id: HostId,
    state: _WorkspaceStartPollState,
) -> WorkspaceInfo | Exception | None:
    """One start-poll step: the running host's wire record, a terminal failure, or None (keep polling).

    Requests the start itself the moment the host is startable: a
    still-``stopping`` host is waited out first (the connector refuses
    starts mid-stop; the stop lands on ``stopped`` once its upload verifies).
    A stop that is not the owner's to end (``maintenance``, ``suspension``)
    is refused at once with ``ImbueCloudWorkspaceHeldError``, a retired
    machine with ``ImbueCloudWorkspaceRetiredError``, and a kind this client
    does not recognize with the unrecognized-state error, without waiting or
    requesting.
    """
    current = client.get_workspace(token_provider(), host_db_id)
    state.last_observed_status = current.status
    if current.transition_error:
        state.last_transition_error = current.transition_error
    # A stop an operator holds is not the owner's to end, from the moment the
    # stop is requested: refuse before waiting or asking, with the sentence
    # the connector itself would answer (a kind this client does not know is
    # treated as a hold, and gets the update remedy).
    if current.status in (WorkspaceStatus.STOPPING, WorkspaceStatus.STOPPED) and not is_owner_startable(
        current.stop_kind
    ):
        if current.stop_kind is WorkspaceStopKind.UNKNOWN:
            return _unrecognized_workspace_status_error(host_id)
        if current.stop_kind is WorkspaceStopKind.RETIRED:
            return ImbueCloudWorkspaceRetiredError(WORKSPACE_RETIRED_MESSAGE)
        return ImbueCloudWorkspaceHeldError(WORKSPACE_HELD_MESSAGE)
    match current.status:
        case WorkspaceStatus.RUNNING:
            return current
        case WorkspaceStatus.CRASHED:
            # An operator abandoned the host; it can never reach running,
            # so waiting out the poll window would only bury the reason.
            return _workspace_abandoned_error(host_id, current.transition_error)
        case WorkspaceStatus.UNKNOWN:
            return _unrecognized_workspace_status_error(host_id)
        case WorkspaceStatus.STARTING:
            return None
        case WorkspaceStatus.STOPPED:
            if state.is_start_requested:
                # Our start ran and landed back on stopped: it failed, and the
                # row carries the reason.
                return _workspace_start_failed_error(host_id, current.transition_error)
            client.start_workspace(token_provider(), host_db_id)
            state.is_start_requested = True
            return None
        case WorkspaceStatus.STOPPING:
            if state.is_start_requested:
                # Only an old connector lands a failed in-window restart back
                # on stopping; surface its recorded reason instead of burning
                # the rest of the poll window into a generic timeout.
                # CLEANUP: drop this bounce-to-stopping branch (keeping the
                # plain wait below) once every tier runs a connector that
                # lands failed starts back on 'stopped' (#547).
                return _workspace_start_failed_error(host_id, current.transition_error)
            return None
        case _ as unreachable:
            assert_never(unreachable)


class _RememberedListing(FrozenModel):
    """What a leased host's last successful outer listing found, for the next listing to build on."""

    container_id: str | None = Field(description="The container the listing found, None when the box had none")
    listing_fingerprint: str | None = Field(
        description="The fingerprint of the records the listing was shaped from, None unless the container was running"
    )
    host_ref: DiscoveredHost = Field(description="The host as that listing shaped it")
    agent_refs: tuple[DiscoveredAgent, ...] = Field(description="The agents as that listing shaped them")


class _OuterListingSession(MutableModel):
    """One leased host's kept outer-SSH connection for discovery listings, run one listing at a time."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # SkipValidation: the outer is a live host object (and tests supply a duck-typed
    # canned one), so the static type is kept but the isinstance validation is skipped.
    outer: SkipValidation[OuterHostInterface] = Field(
        frozen=True, description="The outer host, connected on first use"
    )
    vps_address: str = Field(frozen=True, description="The lease endpoint the outer was built for")
    ssh_port: int = Field(frozen=True, description="The lease endpoint port the outer was built for")
    _listing_lock: Lock = PrivateAttr(default_factory=Lock)

    def is_for_lease(self, lease: LeasedHostInfo) -> bool:
        return self.vps_address == lease.vps_address and self.ssh_port == lease.ssh_port

    @contextmanager
    def listing(self) -> Generator[OuterHostInterface, None, None]:
        """The outer, for one listing at a time: a full poll's read and a re-read of the same host serialize here."""
        with self._listing_lock:
            yield self.outer


_LEASE_STEP: Final[ProgressStepId] = ProgressStepId("imbue_cloud.lease")
_REBUILD_STEP: Final[ProgressStepId] = ProgressStepId("imbue_cloud.rebuild")


class ImbueCloudProvider(BaseProviderInstance, LeasePublishedEndpointsInterface):
    """Provider that surfaces a single account's imbue-cloud leases as mngr hosts."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    config: ImbueCloudProviderConfig = Field(frozen=True, description="Configuration for this provider instance")
    client: ImbueCloudConnectorClient = Field(frozen=True, description="HTTP client for the connector")
    session_store: ImbueCloudSessionStore = Field(frozen=True, description="Shared session store keyed by user_id")

    _leased_hosts_cache: list[LeasedHostInfo] | None = PrivateAttr(default=None)
    # Full-lifecycle workspace listing (GET /workspaces). ``None`` after a load
    # means the connector predates the endpoint (fall back to /hosts);
    # ``_is_workspaces_cache_loaded`` distinguishes "not fetched yet".
    _workspaces_cache: list[WorkspaceInfo] | None = PrivateAttr(default=None)
    _is_workspaces_cache_loaded: bool = PrivateAttr(default=False)
    # Held while either listing cache is loaded or reset, so threads that find it
    # empty share one connector fetch instead of each sending their own. Reentrant:
    # the leased listing is derived from the lifecycle listing it loads inside it.
    _listing_load_lock: RLock = PrivateAttr(default_factory=RLock)
    # Parsed listing output keyed by host_id; populated by
    # ``discover_hosts_and_agents`` via outer SSH + ``docker exec`` (running)
    # or ``docker cp`` (stopped), and consumed by ``get_host_and_agent_details``
    # so the two listing phases share a single outer-SSH round-trip per host.
    _listing_raw_cache: dict[HostId, dict[str, Any]] = PrivateAttr(default_factory=dict)
    # Guards ``_listing_raw_cache``, which several hosts' listings write in parallel.
    _listing_raw_cache_lock: Lock = PrivateAttr(default_factory=Lock)
    # Outer-SSH sessions kept open across discovery listings, one per leased host, so a
    # listing is one exec on an established connection rather than a handshake each
    # time. Not a per-cycle cache: ``reset_caches`` leaves them alone; a session goes
    # when its listing fails, its lease ends or moves, or the provider closes.
    _outer_listing_session_by_host_id: dict[HostId, _OuterListingSession] = PrivateAttr(default_factory=dict)
    _outer_listing_sessions_lock: Lock = PrivateAttr(default_factory=Lock)
    # Each leased host's last successful listing: the container the next listing inspects
    # first instead of looking it up by label, and the record fingerprint plus shaped
    # result a re-read answers with when the container reports nothing changed. Not a
    # per-cycle cache: ``reset_caches`` leaves it alone; an entry goes with its lease.
    _remembered_listing_by_host_id: dict[HostId, _RememberedListing] = PrivateAttr(default_factory=dict)
    # Guards ``_remembered_listing_by_host_id``, which the per-host listing threads write.
    _remembered_listings_lock: Lock = PrivateAttr(default_factory=Lock)
    # What this instance last wrote to each per-host state file, so a listing that reads
    # the same answer every few seconds (the between-poll re-read) does not rewrite and
    # fsync it every time. Not a per-cycle cache: a host id is never reused, so a stale
    # entry can only ever suppress a redundant write.
    _persisted_content_by_path: dict[Path, str] = PrivateAttr(default_factory=dict)
    # host_ids whose adoption was attempted (adopt or verification) this
    # process, so a failed attempt is not hammered on every host build within
    # one process. Successful verification is durable across processes (the
    # marker's verified stamp -- see adoption.ensure_adopted); the
    # start/restart paths discard this entry AND invalidate that stamp.
    _adoption_attempted_host_ids: set[str] = PrivateAttr(default_factory=set)

    # Capability flags

    @property
    def supports_snapshots(self) -> bool:
        return False

    @property
    def supports_shutdown_hosts(self) -> bool:
        return True

    @property
    def supports_volumes(self) -> bool:
        return False

    @property
    def supports_mutable_tags(self) -> bool:
        return False

    def reset_caches(self) -> None:
        super().reset_caches()
        with self._listing_load_lock:
            self._leased_hosts_cache = None
            self._workspaces_cache = None
            self._is_workspaces_cache_loaded = False
        self._listing_raw_cache.clear()

    # Paths

    def _provider_data_dir(self) -> Path:
        return get_provider_data_dir(self.mngr_ctx.profile_dir, str(self.name))

    def _host_state_dir(self, host_id: HostId) -> Path:
        return host_access_per_host_dir(self._provider_data_dir(), IMBUE_CLOUD_HOST_ACCESS_MANIFEST, host_id)

    def _host_keypair_paths(self, host_id: HostId) -> tuple[Path, Path]:
        host_dir = self._host_state_dir(host_id)
        host_dir.mkdir(parents=True, exist_ok=True)
        return host_dir / IMBUE_CLOUD_CLIENT_KEY_NAME, host_dir / f"{IMBUE_CLOUD_CLIENT_KEY_NAME}.pub"

    def _host_known_hosts_path(self, host_id: HostId) -> Path:
        return self._host_state_dir(host_id) / IMBUE_CLOUD_KNOWN_HOSTS_NAME

    def _last_known_agents_path(self, host_id: HostId) -> Path:
        return self._host_state_dir(host_id) / "last_known_agents.json"

    def _resolved_host_dir_path(self, host_id: HostId) -> Path:
        return self._host_state_dir(host_id) / "resolved_host_dir"

    def _fallback_host_dirs(self) -> tuple[str, ...]:
        """The other known in-container host_dir layouts, tried after the configured one."""
        return host_dir_fallbacks(self.host_dir)

    # Sticky host_dir
    #
    # A container is baked with one host_dir layout and keeps it for life, but
    # the provider config is account-wide, so a client would otherwise address
    # every host baked under the other layout at a directory it has never had
    # -- reading no certified data (host stuck UNKNOWN) and, worse,
    # resolving agent state dirs to nothing, which makes `mngr exec` and
    # `mngr start` fail with "Agent not found on host" against a perfectly
    # healthy container. Discovery already resolves the real directory as part
    # of its one outer-SSH pass, so record it per host and hand it to the host
    # object as `host_dir_override` (the same per-host mechanism the docker and
    # lima providers feed from their persisted host records).

    def _persist_host_state_if_changed(self, path: Path, content: str, description: str) -> None:
        """Atomically write a per-host state file, unless this instance already wrote the same content to it.

        Best-effort: a write failure is logged, not raised -- discovery must not
        fail because a cache could not be refreshed; the next reader just falls
        back to whatever the file last held.
        """
        if self._persisted_content_by_path.get(path) == content:
            return
        try:
            atomic_write(path, content)
        except OSError as exc:
            logger.warning("imbue_cloud[{}] could not persist {}: {}", self.name, description, exc)
            return
        self._persisted_content_by_path[path] = content

    def _persist_resolved_host_dir(self, host_id: HostId, host_dir: str) -> None:
        """Record the in-container host_dir a listing pass resolved for this host."""
        self._persist_host_state_if_changed(
            self._resolved_host_dir_path(host_id), host_dir, f"resolved host_dir for host {host_id}"
        )

    def _load_resolved_host_dir(self, host_id: HostId) -> Path | None:
        """Return the recorded in-container host_dir, or None to use the configured one.

        None covers a host never yet discovered by this client and a cache that
        could not be read, both of which must degrade to the configured value
        rather than guessing.
        """
        try:
            recorded = self._resolved_host_dir_path(host_id).read_text().strip()
        except OSError:
            return None
        return Path(recorded) if recorded else None

    # Sticky agent identity
    #
    # Discovery persists the identity (name + certified_data) of the agents
    # seen in the last complete outer-listing pass (one that includes the
    # services agent), and re-attaches it in the fallback paths (outer SSH
    # unreachable, a successful pass with zero agents, a pass that lacks the
    # services agent, or a stopped host).
    # Without this, a transiently-unreachable host emits a single
    # label-less "husk" agent named by its lease id, and every consumer that
    # filters on labels -- most importantly the minds forward's
    # ``has(agent.labels.is_primary)`` -- silently drops the workspace, so it
    # vanishes from the sidebar and 404s on restart. Persisting to disk (not
    # just in-memory) lets the identity survive an app/forward relaunch into a
    # flaky-network window, which is the production failure mode this fixes.

    def _persist_last_known_agents(self, host_id: HostId, agent_refs: Sequence[DiscoveredAgent]) -> None:
        """Persist the identity of the agents seen in a complete listing pass (one that includes the services agent).

        Stored as ``agent_id -> {name, certified_data}`` under the per-host state dir.
        """
        payload = {
            str(ref.agent_id): {"name": str(ref.agent_name), "certified_data": dict(ref.certified_data)}
            for ref in agent_refs
        }
        self._persist_host_state_if_changed(
            self._last_known_agents_path(host_id),
            json.dumps(payload, indent=2),
            f"last-known agents for host {host_id}",
        )

    def _load_last_known_agents(self, host_id: HostId) -> list[DiscoveredAgent]:
        """Re-attach the last-known agents for a host, each marked stale.

        Each reattached agent carries the persisted certified_data plus a
        synthetic ``"stale": true`` key so consumers can distinguish cached
        identity from a live listing. Returns an empty list when no cache exists
        yet (first-ever discovery of a host), so the caller keeps its bare
        lease-stub behavior with no change from today.
        """
        payload = read_json_dict(self._last_known_agents_path(host_id))
        agents: list[DiscoveredAgent] = []
        for agent_id_str, entry in payload.items():
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            certified = entry.get("certified_data", {})
            if not name or not isinstance(certified, dict):
                continue
            agents.append(
                DiscoveredAgent(
                    agent_id=AgentId(agent_id_str),
                    agent_name=AgentName(name),
                    host_id=host_id,
                    provider_name=self.name,
                    certified_data={**certified, "stale": True},
                )
            )
        return agents

    # Auth helper

    def _resolve_account(self, override: str | None = None) -> ImbueCloudAccount | None:
        """Pick the effective account for this provider operation.

        Precedence: explicit ``override`` > ``self.config.account`` >
        active-account marker on disk (set by ``mngr imbue_cloud auth use``
        / ``signin``). Returns ``None`` when none of the above produce an
        account; callers are responsible for raising a useful error in
        that case (the right message depends on what they were trying to
        do).
        """
        if override:
            return ImbueCloudAccount(override)
        if self.config.account is not None:
            return self.config.account
        return self.session_store.get_active_account()

    def _get_access_token(self, account: ImbueCloudAccount) -> SecretStr:
        """Fetch a fresh access token for ``account``.

        Wrapping the call in a method makes the access path easy to mock in
        tests and keeps the refresh-on-near-expiry policy in one place.
        """
        return get_active_token(self.session_store, self.client, account)

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        """Like ``_resolve_account`` but raises if no account is available.

        Use this from any code path that genuinely needs to talk to the
        connector (including ``discover_hosts`` -- if a provider instance
        is enabled it must produce a usable account). The error message
        names the active-account knobs so the caller knows exactly what to
        do.
        """
        resolved = self._resolve_account(override)
        if resolved is not None:
            return resolved
        signed_in = [str(entry) for entry in self.session_store.list_accounts()]
        if not signed_in:
            raise MngrError(
                f"imbue_cloud provider '{self.name}' has no account configured and no "
                "imbue_cloud accounts are signed in. Run `mngr imbue_cloud auth signin "
                "--account <email>` first, then either bind the provider to it via "
                '`[providers.imbue_cloud_<slug>] account = "<email>"` or pass '
                "`-b account=<email>` on `mngr create`. Disable the imbue_cloud "
                "provider in your config if you don't intend to use it."
            )
        raise MngrError(
            f"imbue_cloud provider '{self.name}' has no active account but multiple "
            f"signed-in accounts exist ({signed_in}). Pick one with `mngr imbue_cloud "
            "auth use --account <email>`, pass `-b account=<email>` on `mngr create`, "
            "or pin the account in the provider config."
        )

    # Lease bookkeeping

    def generate_per_host_keypair(self, host_id: HostId) -> tuple[Path, str]:
        """Generate (or load) the SSH keypair used to authenticate to this host.

        Returns the private key path and the public key contents (so the caller
        can send the public key in the lease request).
        """
        return load_or_create_ssh_keypair(self._host_state_dir(host_id), IMBUE_CLOUD_CLIENT_KEY_NAME)

    # Discovery

    def _list_workspaces_cached(self) -> list[WorkspaceInfo] | None:
        """List the account's workspaces in every lifecycle state, or None.

        ``None`` means the connector predates ``GET /workspaces`` -- callers
        fall back to the deprecated leased-only ``/hosts`` listing, which
        cannot see stopped workspaces. Transport failures map to
        ``ProviderUnavailableError`` exactly like the leased listing.

        Concurrent callers that find it unloaded wait for one fetch and share it.
        """
        with self._listing_load_lock:
            if self._is_workspaces_cache_loaded:
                return self._workspaces_cache
            account = self._require_account()
            try:
                token = self._get_access_token(account)
                self._workspaces_cache = self.client.list_workspaces(token)
            except WorkspacesEndpointUnavailableError:
                logger.debug("imbue_cloud[{}]: connector has no /workspaces; using leased-only listing", self.name)
                self._workspaces_cache = None
            except (httpx2.HTTPError, ImbueCloudUnreachableError) as exc:
                raise ProviderUnavailableError(
                    self.name,
                    f"could not reach Imbue Cloud: {exc}",
                    user_help_text=(
                        "Check your internet connection and try again. If the problem persists, "
                        "Imbue Cloud may be temporarily unavailable."
                    ),
                ) from exc
            self._is_workspaces_cache_loaded = True
            return self._workspaces_cache

    def _find_workspace(self, host_id: HostId) -> WorkspaceInfo | None:
        for workspace in self._list_workspaces_cached() or ():
            if workspace.host_id == str(host_id):
                return workspace
        return None

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        """List leased hosts for this provider's resolved account.

        Raises (via ``_require_account``) when no account can be resolved
        -- enabled providers must be active. Disable the provider in
        config if you don't want this to participate in ``mngr list``.

        Concurrent callers that find it unloaded wait for one fetch and share it.
        """
        with self._listing_load_lock:
            if self._leased_hosts_cache is not None:
                return self._leased_hosts_cache
            # Prefer deriving the running set from the full-lifecycle listing (one
            # round-trip covers both); fall back to /hosts on an old connector.
            workspaces = self._list_workspaces_cached()
            if workspaces is not None:
                leased_from_workspaces: list[LeasedHostInfo] = []
                for workspace in workspaces:
                    if workspace.status != WorkspaceStatus.RUNNING:
                        continue
                    if (
                        workspace.vps_address is None
                        or workspace.ssh_port is None
                        or workspace.container_ssh_port is None
                    ):
                        # Connector invariant violation: a running workspace always
                        # has placement. Skip it so one bad row cannot take down
                        # the whole listing, but say so -- silently dropping it
                        # would make the host vanish from every listing untraced.
                        logger.warning(
                            "imbue_cloud[{}]: running workspace {} is missing placement coordinates; skipping it",
                            self.name,
                            workspace.host_id,
                        )
                        continue
                    leased_from_workspaces.append(leased_info_from_workspace(workspace))
                self._leased_hosts_cache = leased_from_workspaces
                return self._leased_hosts_cache
            account = self._require_account()
            # Do NOT swallow a discovery failure to an empty list: a transient
            # connector outage / expired token would then look like "this account
            # has zero leased hosts", which the discovery layer cannot distinguish
            # from a real empty result (and which defeats mngr's mark-UNKNOWN-on-
            # provider-failure safeguard). Let it propagate -- this method already
            # raises (via _require_account), so callers tolerate it.
            #
            # Narrow the propagated type by cause so consumers can tell "the
            # connector is unreachable" apart from "auth/account problem": a
            # transport-level failure (connection refused, DNS, timeout -- the
            # flaky-wifi / connector-down case, whether raised raw by httpx2 or as
            # the client's typed unreachable error, which also covers the
            # connector's own auth-upstream-down 503) becomes
            # ProviderUnavailableError, which recovery UIs treat as "don't bother
            # restarting, just retry". Any other connector status error
            # (ImbueCloudConnectorError) or an auth failure (ImbueCloudAuthError)
            # keeps its own type and falls through to the generic "can't reach
            # your workspace" handling instead. The curated
            # user_help_text keeps ProviderUnavailableError from telling a cloud
            # user to "start Docker".
            try:
                token = self._get_access_token(account)
                self._leased_hosts_cache = self.client.list_hosts(token)
            except (httpx2.HTTPError, ImbueCloudUnreachableError) as exc:
                raise ProviderUnavailableError(
                    self.name,
                    f"could not reach Imbue Cloud: {exc}",
                    user_help_text=(
                        "Check your internet connection and try again. If the problem persists, "
                        "Imbue Cloud may be temporarily unavailable."
                    ),
                ) from exc
            return self._leased_hosts_cache

    def discover_hosts(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> list[DiscoveredHost]:
        leased = self._list_leased_hosts_cached()
        discovered = [
            DiscoveredHost(
                host_id=HostId(entry.host_id),
                host_name=HostName(entry.host_name),
                provider_name=self.name,
                host_state=HostState.RUNNING,
            )
            for entry in leased
        ]
        discovered.extend(
            DiscoveredHost(
                host_id=HostId(workspace.host_id),
                host_name=HostName(workspace.host_name),
                provider_name=self.name,
                host_state=WORKSPACE_HOST_STATE_BY_STATUS[workspace.status],
            )
            for workspace in self._list_workspaces_cached() or ()
            if workspace.status != WorkspaceStatus.RUNNING
        )
        return discovered

    # Listing
    #
    # Discovery is outer-SSH-primary: for each lease we connect to the
    # VPS root (port 22) once and run ``build_outer_listing_collection_script``,
    # which dispatches to ``docker exec`` for a running container or to
    # ``docker cp`` (extracting host_dir to a tmp path) for a stopped one.
    # Either way we surface the container's actual state (RUNNING /
    # STOPPED / CRASHED / PAUSED, or FAILED for a missing container) plus the host's data.json
    # (friendly name, image, tags, agents). The cached raw output is then
    # consumed by ``get_host_and_agent_details`` without another SSH.
    #
    # Lease-only synthesis (with state=UNKNOWN and failure_reason carrying
    # the underlying error) is reserved for the last-resort case where
    # even the outer SSH is unreachable -- in normal operation we expect
    # outer SSH to be reachable for every leased VPS.

    def discover_hosts_and_agents_within_timeouts(
        self,
        cg: ConcurrencyGroup,
        host_discovery_timeout_seconds: float,
        agent_discovery_timeout_seconds: float,
        include_destroyed: bool = False,
        registry: HostDiscoveryReadRegistry | None = None,
    ) -> BoundedProviderDiscoveryResult:
        """Read each leased host under the per-host timeout, plus the lifecycle listing's non-running hosts.

        Each leased host's outer listing runs on its own thread, so a host too slow to
        answer is reported in ``unknown_host_ids`` instead of holding the whole account's
        poll open until the provider-level timeout. The listing bounds its own SSH
        command, so an abandoned read self-terminates. ``agent_discovery_timeout_seconds``
        is unused: a host's listing reads its agents too.
        """
        lease_by_host_id = {HostId(lease.host_id): lease for lease in self._list_leased_hosts_cached()}
        self._drop_outer_listing_sessions_except(lease_by_host_id)
        self._forget_remembered_listings_except(lease_by_host_id)
        leased_result = discover_hosts_within_per_host_timeout(
            provider_name=self.name,
            cg=cg,
            read_host_by_host_id={
                host_id: lambda lease=lease: self._read_leased_host_for_bounded_discovery(lease)
                for host_id, lease in lease_by_host_id.items()
            },
            host_discovery_timeout_seconds=host_discovery_timeout_seconds,
            registry=registry,
        )
        # The advertised endpoint is the container's inner sshd
        # (vps_address:container_ssh_port), so pin that sshd's host key now.
        # Unlike the full get_host path this streaming pass never opens the
        # container over SSH, so nothing else pins it; without this a
        # consumer that opens a strict SSH connection to the advertised
        # endpoint (the desktop latchkey reverse tunnel) rejects it as
        # "not found in known_hosts".
        for host_id, _ssh_info in leased_result.host_ssh_infos:
            self._ensure_container_host_key_known(lease_by_host_id[host_id])
        # Non-running hosts have no box to SSH: they come from the lifecycle listing alone.
        lifecycle_reads = [
            self._discover_non_running_lifecycle_entry(lifecycle_entry)
            for lifecycle_entry in self._list_workspaces_cached() or ()
            if lifecycle_entry.status != WorkspaceStatus.RUNNING
        ]
        return leased_result.model_copy_update(
            to_update(
                leased_result.field_ref().hosts,
                leased_result.hosts + tuple(host_ref for host_ref, _agent_refs in lifecycle_reads),
            ),
            to_update(
                leased_result.field_ref().agents,
                leased_result.agents
                + tuple(agent_ref for _host_ref, agent_refs in lifecycle_reads for agent_ref in agent_refs),
            ),
        )

    def _read_leased_host_for_bounded_discovery(self, lease: LeasedHostInfo) -> BoundedHostRead:
        host_ref, agent_refs = self._discover_one_leased_host(lease)
        return BoundedHostRead(
            host=host_ref,
            agents=tuple(agent_refs),
            ssh_info=self._build_lease_ssh_info(host_ref.host_id, lease),
            published_endpoints=tuple(_published_endpoints_of_lease(lease)),
        )

    def read_host_for_incremental_discovery(self, host_ref: DiscoveredHost, timeout_seconds: float) -> BoundedHostRead:
        """Re-list one leased host over its kept outer session, from the lease list the last full poll fetched.

        Never asks the connector: a host the fetched lease list does not hold -- the
        list was reset, the lease ended, or the machine is stopped and has no box to
        read -- raises ``HostNotFoundError``. A failed outer listing raises
        ``HostConnectionError`` instead of answering with the host's cached agents, so
        the re-read emits nothing rather than a stale listing. The listing bounds its
        own SSH command, so ``timeout_seconds`` is unused.

        The listing is handed the fingerprint of the records the host's last listing was
        shaped from, and a container whose records still fingerprint the same answers
        without listing them; the re-read then repeats the remembered listing, which is
        what a full listing would have shaped, and leaves the raw listing the detail
        reads consume as the last full listing (a full poll's, or a changed re-read's)
        left it.
        """
        del timeout_seconds
        host_id = host_ref.host_id
        lease = self._find_leased_in_fetched_list(host_id)
        if lease is None:
            raise HostNotFoundError(self.name, host_id)
        remembered = self._remembered_listing_for(host_id)
        raw, outer_error, is_auth_failure = self._collect_listing_raw_via_outer(
            lease,
            known_container_id=remembered.container_id if remembered is not None else None,
            unchanged_fingerprint=remembered.listing_fingerprint if remembered is not None else None,
        )
        if raw is None:
            if is_auth_failure:
                raise HostAuthenticationError(f"outer listing of host {host_id} failed: {outer_error}")
            raise HostConnectionError(f"outer listing of host {host_id} failed: {outer_error}")
        if raw.get("is_listing_unchanged"):
            if remembered is None:
                raise ImbueCloudError(
                    f"outer listing of host {host_id} reported its records unchanged, but no listing was remembered"
                )
            listed_host_ref, agent_refs = remembered.host_ref, list(remembered.agent_refs)
        else:
            listed_host_ref, agent_refs = self._shape_leased_host_listing(lease, raw)
        return BoundedHostRead(
            host=listed_host_ref,
            agents=tuple(agent_refs),
            ssh_info=self._build_lease_ssh_info(host_id, lease),
            published_endpoints=tuple(_published_endpoints_of_lease(lease)),
        )

    def _find_leased_in_fetched_list(self, host_id: HostId) -> LeasedHostInfo | None:
        """The host's lease from the list already fetched this cycle, or None when there is no such list or lease."""
        fetched = self._leased_hosts_cache
        return None if fetched is None else _find_lease_for_host(fetched, host_id)

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        """List every leased host, plus every host the lifecycle listing reports as not running, with their agents.

        ``include_destroyed`` has nothing to filter here: a held lease is a live
        resource whatever its container is doing, so no reading of one becomes
        DESTROYED (a leased VM with no container is FAILED -- the lease outlives
        it), and the lifecycle statuses map only to non-terminal states.
        """
        leased = self._list_leased_hosts_cached()
        self._drop_outer_listing_sessions_except(HostId(lease.host_id) for lease in leased)
        self._forget_remembered_listings_except(HostId(lease.host_id) for lease in leased)
        result: dict[DiscoveredHost, list[DiscoveredAgent]] = {}
        # Each leased host needs its own outer-SSH round trip (connect + run the
        # listing script), so a sequential loop's wall time is the sum across every
        # leased host rather than the slowest one -- confirmed to reach ~30s on a
        # 13-host account (MIND-230), enough to blow through every 30-second-budgeted
        # caller of this discovery path. Fan out with a bounded pool, mirroring
        # mngr_vps's identical-shaped fan-out (instance.py's
        # ``_discover_host_records_with_agents``); results are collected in
        # submission order so this returns the same host ordering as before.
        if leased:
            with log_span("Reading outer listings from {} leased host(s) in parallel", len(leased)):
                with mngr_executor(
                    parent_cg=cg,
                    name=f"{type(self).__name__}-discover_outer_listing",
                    max_workers=min(len(leased), _DISCOVERY_MAX_WORKERS),
                ) as executor:
                    futures = [executor.submit(self._discover_one_leased_host, entry) for entry in leased]
                for future in futures:
                    host_ref, agent_refs = future.result()
                    result[host_ref] = agent_refs
        # Non-running workspaces have no box to SSH: surface them from the
        # lifecycle listing alone, re-attaching the last-known agents so the
        # workspace keeps its labels (and its is_primary guard) while stopped.
        for lifecycle_entry in self._list_workspaces_cached() or ():
            if lifecycle_entry.status == WorkspaceStatus.RUNNING:
                continue
            host_ref, agent_refs = self._discover_non_running_lifecycle_entry(lifecycle_entry)
            result[host_ref] = agent_refs
        return result

    def discover_host_and_agents(
        self,
        cg: ConcurrencyGroup,
        host_id: HostId,
    ) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Read one host exactly as ``discover_hosts_and_agents`` would, with an outer-SSH listing of that host alone.

        A host the lifecycle listing reports as not running needs no SSH at all: it comes from that listing.
        """
        for entry in self._list_leased_hosts_cached():
            if entry.host_id == str(host_id):
                return self._discover_one_leased_host(entry)
        lifecycle_entry = self._find_workspace(host_id)
        if lifecycle_entry is not None and lifecycle_entry.status != WorkspaceStatus.RUNNING:
            return self._discover_non_running_lifecycle_entry(lifecycle_entry)
        raise HostNotFoundError(self.name, host_id)

    def _discover_non_running_lifecycle_entry(
        self, lifecycle_entry: WorkspaceInfo
    ) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Shape a host the lifecycle listing reports as not running into a discovery result."""
        host_id = HostId(lifecycle_entry.host_id)
        host_ref = DiscoveredHost(
            host_id=host_id,
            host_name=HostName(lifecycle_entry.host_name),
            provider_name=self.name,
            host_state=WORKSPACE_HOST_STATE_BY_STATUS[lifecycle_entry.status],
        )
        agent_refs = self._load_last_known_agents(host_id)
        # A stopped host is never re-listed, so nothing else corrects a cache
        # missing the services agent, and consumers need that agent to offer
        # the Start that leads to a re-listing.
        if not _includes_services_agent(agent_refs):
            agent_refs.append(_synthesize_services_agent_for_lifecycle_entry(lifecycle_entry, host_id, self.name))
        return host_ref, agent_refs

    def _discover_one_leased_host(self, entry: LeasedHostInfo) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Run one leased host's outer-SSH listing and shape it into a discovery result.

        May run concurrently for several hosts: writes to the shared listing
        cache take ``_listing_raw_cache_lock`` and those to the remembered listings
        ``_remembered_listings_lock``, while the sticky-identity and
        resolved-host-dir persistence calls need no lock since each writes a
        distinct per-host file. Every leased host is listed: a held lease is a
        live resource whatever its container is doing.
        """
        remembered = self._remembered_listing_for(HostId(entry.host_id))
        raw, outer_error, is_auth_failure = self._collect_listing_raw_via_outer(
            entry,
            known_container_id=remembered.container_id if remembered is not None else None,
            unchanged_fingerprint=None,
        )
        if raw is None:
            return self._shape_unreachable_leased_host(entry, outer_error, is_auth_failure)
        return self._shape_leased_host_listing(entry, raw)

    def _shape_unreachable_leased_host(
        self, entry: LeasedHostInfo, outer_error: str | None, is_auth_failure: bool
    ) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Shape a leased host whose outer listing failed: a lease-only stub carrying the last-known agents.

        The host does not disappear from the listing. An auth mismatch means the host
        answered but rejected this machine's key -> UNAUTHENTICATED: observation of
        the container is impossible and a retry or restart routes through the same
        rejected credential, so consumers should treat it as terminal rather than
        restart-worthy. Any other failure means the host could not be observed at
        all -- the box may be down, or the network path from this client may be
        broken -- so the state is UNKNOWN, not CRASHED: an unreachable host is
        non-evidence about the container, and consumers (e.g. the minds recovery
        page) must not read it as a positive "container is down" verdict.
        """
        host_id = HostId(entry.host_id)
        fallback_state = HostState.UNAUTHENTICATED if is_auth_failure else HostState.UNKNOWN
        host_ref = DiscoveredHost(
            host_id=host_id,
            host_name=HostName(entry.host_name),
            provider_name=self.name,
            host_state=fallback_state,
        )
        # Re-attach the full set of agents last seen on this host (each
        # with its cached certified_data, marked stale) so the workspace
        # keeps its labels -- and its is_primary sidebar/restart guard --
        # through the unreachable window. Only when nothing was ever
        # cached (first-ever discovery) do we fall back to the bare
        # lease stub. The host state stays truthfully UNKNOWN/UNAUTHENTICATED:
        # cached data restores identity, not liveness.
        agent_refs = self._load_last_known_agents(host_id) or [
            DiscoveredAgent(
                agent_id=AgentId(entry.agent_id),
                agent_name=AgentName(entry.agent_id),
                host_id=host_id,
                provider_name=self.name,
            )
        ]
        # Stash the outer error so get_host_and_agent_details can
        # surface it in failure_reason without re-trying SSH.
        with self._listing_raw_cache_lock:
            self._listing_raw_cache[host_id] = {
                "outer_ssh_error": outer_error,
                "outer_ssh_is_auth_failure": is_auth_failure,
            }
        return host_ref, agent_refs

    def _shape_leased_host_listing(
        self, entry: LeasedHostInfo, raw: dict[str, Any]
    ) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Shape a leased host's parsed outer listing into its discovery result, refreshing the per-host caches."""
        host_id = HostId(entry.host_id)
        with self._listing_raw_cache_lock:
            self._listing_raw_cache[host_id] = raw
        # Record which layout this container actually uses while we have a
        # live answer, so the host objects built later (`mngr exec`,
        # `mngr start`) address the same directory this pass just read.
        # Only a pass that found certified data proves the resolution: an
        # empty container reports the configured default by construction,
        # which would overwrite a good record with a guess.
        resolved_host_dir = raw.get("host_dir")
        if isinstance(resolved_host_dir, str) and resolved_host_dir and raw.get("certified_data"):
            self._persist_resolved_host_dir(host_id, resolved_host_dir)
        host_state = derive_host_state_from_raw(raw)
        # ``entry.host_name`` is the canonical user-supplied name from the
        # connector. On-host certified data may lag (e.g. the bake's
        # initial value before a lease overwrites it), so the lease wins.
        host_ref = DiscoveredHost(
            host_id=host_id,
            host_name=HostName(entry.host_name),
            provider_name=self.name,
            host_state=host_state,
        )
        agent_refs: list[DiscoveredAgent] = []
        for agent_raw in raw.get("agents", []):
            data = agent_raw.get("data", {})
            agent_id_str = data.get("id")
            agent_name_str = data.get("name")
            if not agent_id_str or not agent_name_str:
                continue
            # Carry the raw per-agent data (its labels, type, work_dir, etc.) as
            # certified_data, exactly the same ``agent_raw["data"]`` the rich
            # ``get_host_and_agent_details`` path reads. Without it these streaming
            # refs are label-less, so any consumer that filters on labels -- e.g. the
            # minds system_interface forward's ``--agent-include
            # has(agent.labels.is_primary)`` -- silently drops every imbue_cloud agent.
            agent_refs.append(
                DiscoveredAgent(
                    agent_id=AgentId(agent_id_str),
                    agent_name=AgentName(agent_name_str),
                    host_id=host_id,
                    provider_name=self.name,
                    certified_data=data,
                )
            )
        if not agent_refs:
            # The outer-SSH discovery returned no agents (e.g. container
            # gone, or data.json is empty). Re-attach the last-known agents
            # (marked stale) if we have them, so the host keeps its labels;
            # otherwise synthesize a single agent from the lease so the host
            # still shows in the listing (unchanged first-discovery behavior).
            agent_refs = self._load_last_known_agents(host_id) or [
                DiscoveredAgent(
                    agent_id=AgentId(entry.agent_id),
                    agent_name=AgentName(entry.agent_id),
                    host_id=host_id,
                    provider_name=self.name,
                )
            ]
        elif _includes_services_agent(agent_refs):
            # A complete listing: refresh the sticky-identity cache so a later
            # unreachable or stopped pass can re-attach exactly these agents.
            self._persist_last_known_agents(host_id, agent_refs)
        else:
            # Every pool host has a services agent, so a listing without it is
            # partial. Answer it like a failed listing, with the last complete
            # record, so consumers keep the host's primary agent and its controls.
            # A cache that lacks the services agent as well is no better than the
            # live answer, and older.
            cached_agent_refs = self._load_last_known_agents(host_id)
            is_cache_complete = _includes_services_agent(cached_agent_refs)
            logger.warning(
                "imbue_cloud[{}] listing of host {} returned {} agent(s) but no {} agent; {}",
                self.name,
                host_id,
                len(agent_refs),
                POOL_HOST_SERVICES_AGENT_NAME,
                "using its last complete listing" if is_cache_complete else "no complete listing is cached",
            )
            if is_cache_complete:
                agent_refs = cached_agent_refs
        remembered = _RememberedListing(
            container_id=raw.get("container_id"),
            listing_fingerprint=raw.get("listing_fingerprint"),
            host_ref=host_ref,
            agent_refs=tuple(agent_refs),
        )
        with self._remembered_listings_lock:
            self._remembered_listing_by_host_id[host_id] = remembered
        return host_ref, agent_refs

    def _remembered_listing_for(self, host_id: HostId) -> _RememberedListing | None:
        with self._remembered_listings_lock:
            return self._remembered_listing_by_host_id.get(host_id)

    def _forget_remembered_listings_except(self, leased_host_ids: Iterable[HostId]) -> None:
        """Forget the remembered listings of hosts that are no longer leased."""
        kept_host_ids = set(leased_host_ids)
        with self._remembered_listings_lock:
            forgotten_host_ids = [
                host_id for host_id in self._remembered_listing_by_host_id if host_id not in kept_host_ids
            ]
            for host_id in forgotten_host_ids:
                del self._remembered_listing_by_host_id[host_id]

    def _collect_listing_raw_via_outer(
        self,
        lease: LeasedHostInfo,
        # The container a previous listing found, inspected first in place of the label lookup
        known_container_id: str | None,
        # The record fingerprint a previous listing of that container reported; a container whose
        # records still fingerprint the same answers ``is_listing_unchanged`` in place of a full listing
        unchanged_fingerprint: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        """Run the outer listing script over root SSH on the leased VPS.

        Returns ``(raw, None, False)`` on success (where ``raw`` is the
        parsed output of ``build_outer_listing_collection_script``) or
        ``(None, error_message, is_auth_failure)`` when outer SSH can't be
        reached. ``is_auth_failure`` is True iff the failure was an
        authentication error (``HostAuthenticationError``) -- in that case
        the host is reachable but our key was rejected, which is the
        ``UNAUTHENTICATED`` state, not ``UNKNOWN``.
        """
        host_id = HostId(lease.host_id)
        host_dir = str(self.host_dir)
        try:
            with self._outer_listing_session_for(lease) as outer:
                script = build_outer_listing_collection_script(
                    str(host_id),
                    host_dir,
                    self.mngr_ctx.config.prefix,
                    window_name=self.mngr_ctx.config.tmux.primary_window_name,
                    fallback_host_dirs=self._fallback_host_dirs(),
                    known_container_id=known_container_id,
                    unchanged_fingerprint=unchanged_fingerprint,
                )
                result = outer.execute_idempotent_command(script, timeout_seconds=60.0)
        except HostAuthenticationError as exc:
            logger.warning(
                "imbue_cloud[{}] outer SSH authentication failed for host {}: {}",
                self.name,
                host_id,
                exc,
            )
            return None, f"outer SSH authentication failed: {exc}", True
        except MngrError as exc:
            logger.warning(
                "imbue_cloud[{}] outer SSH unreachable for host {}: {}",
                self.name,
                host_id,
                exc,
            )
            return None, f"outer SSH unreachable: {exc}", False
        if not result.success:
            logger.warning(
                "imbue_cloud[{}] outer listing script for host {} exited non-zero: {}",
                self.name,
                host_id,
                result.stderr.strip(),
            )
            return None, f"outer listing script failed: {result.stderr.strip() or 'non-zero exit'}", False
        return parse_listing_collection_output(result.stdout), None, False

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
        """Build HostDetails + AgentDetails from the cached outer-listing output.

        ``discover_hosts_and_agents`` already did the single outer-SSH
        round-trip and cached the parsed data; this method just shapes it
        into the typed details structures. When the cached raw indicates
        outer SSH failed during discovery, fall back to lease-only details
        (state=UNKNOWN, ssh from lease, failure_reason carrying the
        original error).
        """
        host_id = host_ref.host_id
        workspace = self._find_workspace(host_id)
        if workspace is not None and workspace.status != WorkspaceStatus.RUNNING:
            return self._build_offline_details_from_workspace(
                host_ref, agent_refs, workspace, offline_field_generators or {}
            )
        lease = self._find_leased(host_id)
        if lease is None:
            return super().get_host_and_agent_details(
                host_ref,
                agent_refs,
                field_generators=field_generators,
                offline_field_generators=offline_field_generators,
                on_error=on_error,
            )
        resolved_offline_field_generators = offline_field_generators or {}
        raw = self._listing_raw_cache.get(host_id)
        if raw is None:
            # Discovery wasn't run for this host (rare; e.g. an explicit
            # detail call without going through `mngr list`); fall back.
            return self._build_offline_details_from_lease(
                host_ref, agent_refs, lease, "discovery did not run", resolved_offline_field_generators
            )
        outer_error = raw.get("outer_ssh_error")
        if outer_error is not None:
            return self._build_offline_details_from_lease(
                host_ref, agent_refs, lease, str(outer_error), resolved_offline_field_generators
            )
        host_details = self._build_host_details_from_raw(host_ref, lease, raw)
        agent_details_list: list[AgentDetails] = []
        ssh_activity = timestamp_to_datetime(raw.get("ssh_activity_mtime"))
        ps_output = raw.get("ps_output", "")
        for agent_raw in raw.get("agents", []):
            agent_details = self._build_agent_details_from_raw(
                agent_raw=agent_raw,
                host_details=host_details,
                ssh_activity=ssh_activity,
                ps_output=ps_output,
            )
            if agent_details is not None:
                agent_details_list.append(agent_details)
        # Discovery answers an empty or partial listing with cached refs (or a
        # lease stub), so render the refs the raw did not cover; otherwise the
        # host, or its services agent and is_primary label, would drop out of
        # the agent-driven listing.
        listed_agent_ids = {agent_details.id for agent_details in agent_details_list}
        agent_details_list.extend(
            build_agent_details_from_offline_ref(agent_ref, host_details, resolved_offline_field_generators)
            for agent_ref in agent_refs
            if agent_ref.agent_id not in listed_agent_ids
        )
        return host_details, agent_details_list

    def _rebind_host_key_pins(self, lease: LeasedHostInfo) -> None:
        """Move the host's stored pins to the lease's current endpoints if a restore moved them.

        Runs before the connector-key add-if-absent so an adopted host's
        user-origin pins already cover the current endpoints when that
        fallback looks, instead of regressing to the connector's bake-time
        keys.
        """
        host_id = HostId(lease.host_id)
        rebind_host_key_pins_to_endpoints(
            self._host_state_dir(host_id),
            self._host_known_hosts_path(host_id),
            host_id,
            lease.vps_address,
            lease.ssh_port,
            lease.container_ssh_port,
            published_endpoints=_published_endpoints_of_lease(lease),
        )

    def _ensure_lease_endpoint_known(
        self, lease: LeasedHostInfo, hostname: str, port: int, public_key: str | None
    ) -> Path:
        """Make ``hostname:port`` (one of the lease's two sshd endpoints) verifiable, and return the known_hosts path.

        An adopted host's own pins are first moved to the lease's current
        endpoints (``_rebind_host_key_pins``), so the connector-recorded
        ``public_key`` -- pinned add-if-absent by ``_ensure_host_key_pinned``
        -- only ever recovers a fresh or unadopted machine and never displaces
        a locally-recorded key.
        """
        self._rebind_host_key_pins(lease)
        return self._ensure_host_key_pinned(HostId(lease.host_id), hostname, port, public_key)

    def _ensure_outer_host_key_known(self, lease: LeasedHostInfo) -> None:
        """Make the outer (VPS-root) sshd endpoint verifiable, best-effort.

        ``outer_host_for`` connects with strict host-key checking. The outer sshd
        is reached at ``lease.ssh_port`` -- ``22`` for an OVH VPS (root sshd on
        :22) and the box-forwarded VM-root port for a slice (where ``:22`` is the
        bare-metal box's own sshd, not the VM). See
        ``_ensure_lease_endpoint_known`` for how adopted and unadopted hosts
        are handled; a None key (connector too old) is a no-op (the connection
        then fails strict checking, never trust-on-first-use). On local disk
        failure we log and proceed -- the caller's outer-SSH guard maps the
        resulting error to the lease-only fallback.
        """
        host_id = HostId(lease.host_id)
        try:
            self._ensure_lease_endpoint_known(lease, lease.vps_address, lease.ssh_port, lease.outer_host_public_key)
        except OSError as exc:
            logger.warning(
                "imbue_cloud[{}] could not update known_hosts for host {} (vps {}): {}",
                self.name,
                host_id,
                lease.vps_address,
                exc,
            )

    def _ensure_container_host_key_known(self, lease: LeasedHostInfo) -> None:
        """Make the container sshd endpoint verifiable, best-effort.

        The streaming discovery path advertises each host's *container* endpoint
        (``vps_address:container_ssh_port``) as its SSHInfo but, unlike the full
        ``get_host`` path, never opens that container over SSH -- so nothing else
        pins the container host key there. A consumer that opens a strict paramiko
        connection to the advertised endpoint (the desktop latchkey reverse
        tunnel) would then reject it as ``not found in known_hosts`` whenever the
        per-host known_hosts file already exists from the outer VPS-root pin but
        carries no container-port entry. Mirrors ``_ensure_outer_host_key_known``.
        """
        host_id = HostId(lease.host_id)
        try:
            self._ensure_lease_endpoint_known(
                lease, lease.vps_address, lease.container_ssh_port, lease.container_host_public_key
            )
        except OSError as exc:
            logger.warning(
                "imbue_cloud[{}] could not update known_hosts for container endpoint of host {} (vps {}): {}",
                self.name,
                host_id,
                lease.vps_address,
                exc,
            )

    def published_endpoints_for(self, host_id: HostId) -> list[PublishedEndpoint]:
        leased = self._find_leased(host_id)
        if leased is None:
            return []
        return _published_endpoints_of_lease(leased)

    def _build_lease_ssh_info(self, host_id: HostId, lease: LeasedHostInfo) -> SSHInfo:
        """Build the SSHInfo that points at a leased container's inner sshd.

        Shared by both the lease-only fallback and the cached-listing path so
        the two stay in lockstep if SSHInfo grows new fields or the rendered
        ``command`` string changes.
        """
        private_key_path, _ = self._host_keypair_paths(host_id)
        known_hosts_path = self._host_known_hosts_path(host_id)
        return SSHInfo(
            user=lease.ssh_user,
            host=lease.vps_address,
            port=lease.container_ssh_port,
            key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            command=build_ssh_connect_command(
                lease.ssh_user, lease.vps_address, lease.container_ssh_port, private_key_path, known_hosts_path
            ),
        )

    def _build_offline_details_from_workspace(
        self,
        host_ref: DiscoveredHost,
        agent_refs: Sequence[DiscoveredAgent],
        machine: WorkspaceInfo,
        offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]],
    ) -> tuple[HostDetails, list[AgentDetails]]:
        """Build details for a non-running machine (no box, so no SSH info).

        The state comes from the lifecycle listing; ``transition_error``
        (a failed start, e.g. no capacity) surfaces as ``failure_reason``
        so ``mngr list`` and minds can show it with a retry affordance.
        """
        host_details = HostDetails(
            id=host_ref.host_id,
            name=machine.host_name,
            provider_name=self.name,
            state=WORKSPACE_HOST_STATE_BY_STATUS[machine.status],
            resource=host_resources_for_machine(machine.attributes, machine),
            # A just-stopped machine keeps its placement (and so its ports)
            # through the retention window; a fully stopped one reports none.
            published_endpoints=(
                published_endpoints_from_wire(machine.published_ports, machine.vps_address)
                if machine.vps_address is not None
                else []
            ),
            failure_reason=machine.transition_error,
        )
        agent_details_list = [
            build_agent_details_from_offline_ref(agent_ref, host_details, offline_field_generators)
            for agent_ref in agent_refs
        ]
        return host_details, agent_details_list

    def _build_offline_details_from_lease(
        self,
        host_ref: DiscoveredHost,
        agent_refs: Sequence[DiscoveredAgent],
        lease: LeasedHostInfo,
        failure_message: str,
        offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]],
    ) -> tuple[HostDetails, list[AgentDetails]]:
        """Build HostDetails + AgentDetails from lease info when outer SSH is unreachable.

        Last-resort path: we have nothing but lease metadata. SSH info is
        populated so the user can see the unreachable address;
        ``failure_reason`` carries the underlying error. The state comes
        from ``host_ref.host_state`` (which discovery set to
        ``UNAUTHENTICATED`` for auth failures and ``UNKNOWN`` for other
        outer-SSH errors), with ``UNKNOWN`` as a safe default if it's
        unset.
        """
        ssh_info = self._build_lease_ssh_info(host_ref.host_id, lease)
        host_details = HostDetails(
            id=host_ref.host_id,
            name=str(host_ref.host_name),
            provider_name=host_ref.provider_name,
            state=host_ref.host_state or HostState.UNKNOWN,
            resource=host_resources_for_machine(lease.attributes, self._find_workspace(host_ref.host_id)),
            ssh=ssh_info,
            published_endpoints=_published_endpoints_of_lease(lease),
            failure_reason=failure_message,
        )
        agent_details_list = [
            build_agent_details_from_offline_ref(agent_ref, host_details, offline_field_generators)
            for agent_ref in agent_refs
        ]
        return host_details, agent_details_list

    def _build_host_details_from_raw(
        self,
        host_ref: DiscoveredHost,
        lease: LeasedHostInfo,
        raw: dict[str, Any],
    ) -> HostDetails:
        """Build HostDetails from the cached outer-listing raw output.

        Works for both running containers (full data via ``docker exec``)
        and stopped containers (data.json + mtimes via ``docker cp``). The
        state is derived from ``container_state`` in the raw output (set
        by ``build_outer_listing_collection_script``).
        """
        ssh_info = self._build_lease_ssh_info(host_ref.host_id, lease)
        host_state = derive_host_state_from_raw(raw)
        failure_reason = derive_offline_note_from_raw(raw)
        boot_time = timestamp_to_datetime(raw.get("btime"))
        uptime_seconds = raw.get("uptime_seconds")
        lock_mtime = raw.get("lock_mtime")
        # The lock file persists after release (its inode must stay stable across
        # local and remote holders), so its mtime alone does not indicate "held".
        # Use the real flock held-probe collected by the listing script.
        is_locked = bool(raw.get("is_lock_held"))
        locked_time = (
            datetime.fromtimestamp(lock_mtime, tz=timezone.utc) if is_locked and lock_mtime is not None else None
        )
        ssh_activity_mtime = raw.get("ssh_activity_mtime")
        ssh_activity = (
            datetime.fromtimestamp(ssh_activity_mtime, tz=timezone.utc) if ssh_activity_mtime is not None else None
        )
        # ``certified_data`` is the host-level data.json the pool host
        # baked at provision time. It carries image, idle settings, tags,
        # plugin state, etc. -- richer than what the lease object alone
        # tells us. For the friendly name we trust the lease (the
        # connector-side canonical, mutable per-lease) rather than the
        # baked-in certified data, which may still hold the bake-time
        # placeholder.
        certified = raw.get("certified_data") or {}
        host_name_str = lease.host_name
        image = certified.get("image", "")
        tags = dict(certified.get("user_tags", {}))
        plugin = dict(certified.get("plugin", {}))
        resource = host_resources_for_machine(lease.attributes, self._find_workspace(host_ref.host_id))
        return HostDetails(
            id=host_ref.host_id,
            name=HostName(host_name_str),
            provider_name=host_ref.provider_name,
            state=host_state,
            image=image,
            tags=tags,
            boot_time=boot_time,
            uptime_seconds=uptime_seconds,
            resource=resource,
            ssh=ssh_info,
            published_endpoints=_published_endpoints_of_lease(lease),
            snapshots=[],
            is_locked=is_locked,
            locked_time=locked_time,
            plugin=plugin,
            ssh_activity_time=ssh_activity,
            failure_reason=failure_reason,
        )

    def _build_agent_details_from_raw(
        self,
        agent_raw: dict[str, Any],
        host_details: HostDetails,
        ssh_activity: datetime | None,
        ps_output: str,
    ) -> AgentDetails | None:
        """Construct one ``AgentDetails`` from the parsed listing output.

        Mirrors ``mngr_vps``'s implementation -- the fields are
        identical because both providers consume the same shared listing
        script. We pull idle/activity-source metadata off the per-agent
        ``data.json`` that the script captured rather than off a
        provider-side cache, so this works for any pool host regardless
        of how it was originally baked.
        """
        agent_data = agent_raw.get("data", {})
        agent_id_str = agent_data.get("id")
        agent_name_str = agent_data.get("name")
        if not agent_id_str or not agent_name_str:
            logger.warning("imbue_cloud[{}] skipping agent missing id/name in listing data", self.name)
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
        except (ValueError, TypeError) as exc:
            logger.warning("imbue_cloud[{}] failed to parse create_time for {}: {}", self.name, agent_id_str, exc)
            create_time = datetime(1970, 1, 1, tzinfo=timezone.utc)
        user_activity = timestamp_to_datetime(agent_raw.get("user_activity_mtime"))
        agent_activity = timestamp_to_datetime(agent_raw.get("agent_activity_mtime"))
        start_time = timestamp_to_datetime(agent_raw.get("start_activity_mtime"))
        now = datetime.now(timezone.utc)
        runtime_seconds = (now - start_time).total_seconds() if start_time else None
        idle_seconds = compute_idle_seconds(user_activity, agent_activity, ssh_activity)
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
        idle_timeout_raw = agent_data.get("idle_timeout_seconds", 800)
        idle_mode_value = agent_data.get("idle_mode", "DISABLED")
        activity_sources = tuple(agent_data.get("activity_sources", ()))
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
            idle_mode=idle_mode_value,
            idle_timeout_seconds=int(idle_timeout_raw) if idle_timeout_raw is not None else 800,
            activity_sources=tuple(str(s) for s in activity_sources),
            labels=agent_data.get("labels", {}),
            host=host_details,
            plugin={},
        )

    def _build_host_object(
        self,
        lease: LeasedHostInfo,
        is_freshly_leased_by_this_process: bool,
    ) -> ImbueCloudHost:
        """Construct the ``ImbueCloudHost`` for a leased host.

        The lease's ``agent_id`` is always carried as ``pre_baked_agent_id``:
        it is the leased host's durable identity on the connector (its record
        stub, share coordinate, and lease-record sweep are all keyed by it), so the
        services agent must come out with that id on every create path. The
        host decides between adopting the bake's agent state and a full create
        by whether that state is still on disk (see ``hosts/host.py``): the
        slow path's rebuilt container has none, so it takes the full create
        with the id pinned.
        """
        host_id = HostId(lease.host_id)
        agent_id = AgentId(lease.agent_id)
        ssh_user = lease.ssh_user
        vps_address = lease.vps_address
        container_ssh_port = lease.container_ssh_port
        host_db_id = str(lease.host_db_id)

        private_key_path, _ = self._host_keypair_paths(host_id)
        if not private_key_path.exists():
            # No local keypair -- this happens when discovering hosts that were
            # leased on another machine. Generate a placeholder so SSH fails
            # explicitly later rather than crashing in pyinfra setup.
            self.generate_per_host_keypair(host_id)
            private_key_path, _ = self._host_keypair_paths(host_id)

        # Make both endpoints verifiable (the VM-root one for later outer SSH):
        # an adopted host's own pins follow the workspace to the lease's current
        # endpoints, and an unadopted one gets the connector-recorded keys
        # add-if-absent, without any scan; a None key (old connector) leaves
        # strict checking to fail rather than falling back to
        # trust-on-first-use.
        self._ensure_lease_endpoint_known(lease, vps_address, lease.ssh_port, lease.outer_host_public_key)
        known_hosts_path = self._ensure_lease_endpoint_known(
            lease, vps_address, container_ssh_port, lease.container_host_public_key
        )

        # Adopt the slice (or re-verify its adoption) before handing back a
        # connectable host: at lease time this rotates both endpoints' host
        # keys to user-origin material and installs the in-VM reconciler; on
        # later connects it is a pure-local marker check (the SSH-visiting
        # verification is durable once it has succeeded -- see ensure_adopted).
        self._ensure_host_adopted(lease)

        pyinfra_host = create_pyinfra_host(
            hostname=vps_address,
            port=container_ssh_port,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            ssh_user=ssh_user,
        )
        connector = PyinfraConnector(pyinfra_host)
        host = ImbueCloudHost(
            id=host_id,
            host_name=HostName(lease.host_name),
            connector=connector,
            provider_instance=self,
            mngr_ctx=self.mngr_ctx,
            pre_baked_agent_id=agent_id,
            lease_db_id=host_db_id,
            host_dir_override=self._load_resolved_host_dir(host_id),
            is_freshly_leased_by_this_process=is_freshly_leased_by_this_process,
            published_endpoint_source=self,
            lease_published_endpoints=(
                tuple(_published_endpoints_of_lease(lease)) if is_freshly_leased_by_this_process else None
            ),
        )
        self._evict_cached_host(host_id, replacement=host)
        return host

    def _ensure_host_adopted(self, lease: LeasedHostInfo) -> None:
        """Adopt (or re-verify the adoption of) a leased slice, best-effort.

        Slices only (adoption does not cover plain OVH VPS pool hosts, of which
        none exist in production). The SSH-visiting verification is durable:
        once a host has verified at the current adoption schema version, every
        later call -- this process or any other -- is a pure-local no-op until
        the stamp is invalidated or local key work is pending (see
        ensure_adopted). A failure is logged and swallowed: the host keeps
        working on its existing (bootstrap) trust material and a later process
        retries.
        """
        if not is_slice_lease(lease.container_ssh_port, self.config.container_ssh_port):
            return
        host_id = HostId(lease.host_id)
        if str(host_id) in self._adoption_attempted_host_ids:
            return
        private_key_path, public_key_path = self._host_keypair_paths(host_id)
        if not private_key_path.exists() or not public_key_path.exists():
            return
        self._adoption_attempted_host_ids.add(str(host_id))
        target = SliceAdoptionTarget(
            host_id=host_id,
            address=lease.vps_address,
            vm_port=lease.ssh_port,
            container_port=lease.container_ssh_port,
            host_state_dir=self._host_state_dir(host_id),
            known_hosts_path=self._host_known_hosts_path(host_id),
            client_public_key=public_key_path.read_text().strip(),
            published_endpoints=tuple(_published_endpoints_of_lease(lease)),
        )
        access = ParamikoSliceVmAccess(
            host_id=host_id,
            address=lease.vps_address,
            vm_port=lease.ssh_port,
            ssh_user="root",
            private_key_path=private_key_path,
            known_hosts_path=target.known_hosts_path,
        )
        with closing(access):
            try:
                ensure_adopted(access, target, is_full_verification=True)
            except (MngrError, OSError) as exc:
                logger.warning(
                    "imbue_cloud[{}] adoption of host {} did not complete (continuing on the existing "
                    "trust material; the next app start retries): {}",
                    self.name,
                    host_id,
                    exc,
                )

    def get_host(
        self,
        host: HostId | HostName,
    ) -> HostInterface:
        """Resolve a leased host, returning an offline host when its container is stopped.

        Mirrors ``VpsDockerProvider.get_host``: a leased host whose inner
        container is stopped must surface as an ``OfflineHost`` so that
        ``ensure_host_started`` routes ``mngr start`` through ``start_host``
        (which re-bootstraps the container's SSH). Returning an online ``Host``
        unconditionally -- as this did before -- makes the start command skip
        ``start_host`` and SSH straight into the dead container, leaving a
        stopped leased host unrecoverable.
        """
        for entry in self._list_leased_hosts_cached():
            is_match = (isinstance(host, HostId) and entry.host_id == str(host)) or (
                isinstance(host, HostName) and entry.host_name == str(host)
            )
            if is_match:
                host_id = HostId(entry.host_id)
                if self._is_container_running(host_id):
                    return self._build_host_object(entry, is_freshly_leased_by_this_process=False)
                return self.to_offline_host(host_id)
        # A stopped/stopping/starting workspace has no lease entry but must
        # still resolve (as an offline host) so `mngr start` reaches start_host.
        for workspace in self._list_workspaces_cached() or ():
            is_match = (isinstance(host, HostId) and workspace.host_id == str(host)) or (
                isinstance(host, HostName) and workspace.host_name == str(host)
            )
            if is_match and workspace.status != WorkspaceStatus.RUNNING:
                return self.to_offline_host(HostId(workspace.host_id))
        raise HostNotFoundError(self.name, host)

    def _is_container_running(self, host_id: HostId) -> bool:
        """Return True iff the leased container is running on its outer VPS.

        Probed over the outer root SSH, which works independently of the
        container's own sshd. When the per-host key is not on this machine
        (e.g. the host was leased elsewhere), the outer cannot be opened, so we
        cannot prove the container is down and report it as running -- preserving
        the prior always-online behavior for that path. An outer that cannot be
        reached (a stale host-key pin, a dead VM) is reported the same way and
        for the same reason: its absence proves nothing about the container,
        and a destroy's release goes through the connector regardless. A
        container that no longer exists (lease torn down out from under us)
        reports as not running.
        """
        private_key_path, _ = self._host_keypair_paths(host_id)
        if not private_key_path.exists():
            return True
        try:
            with self.outer_host_for(host_id) as outer:
                assert outer is not None
                container_id = self._resolve_container_id_on_outer(outer, host_id)
                if container_id is None:
                    return False
                return docker_inspect_running(outer, container_id)
        except HostConnectionError as exc:
            logger.warning(
                "imbue_cloud[{}] outer SSH unreachable for host {}; cannot verify its container state, "
                "reporting it as running: {}",
                self.name,
                host_id,
                exc,
            )
            return True

    def to_offline_host(self, host_id: HostId) -> OfflineHost:
        """Build an OfflineHost from the connector's lease metadata.

        The lease has no certified host data (that lives on the host itself,
        readable only via SSH). For the offline path used by ``mngr list``
        when SSH fails, we synthesize a minimal ``CertifiedHostData`` from
        the lease so the listing layer can still produce a row.
        """
        lease = self._find_leased(host_id)
        workspace = self._find_workspace(host_id) if lease is None else None
        if lease is None and workspace is None:
            raise HostNotFoundError(self.name, host_id)
        host_name = lease.host_name if lease is not None else workspace.host_name if workspace is not None else ""
        now = datetime.now(timezone.utc)
        certified_host_data = CertifiedHostData(
            host_id=str(host_id),
            host_name=host_name,
            created_at=now,
            updated_at=now,
        )
        return make_readable_offline_host(
            OfflineHost(
                id=host_id,
                certified_host_data=certified_host_data,
                provider_instance=self,
                mngr_ctx=self.mngr_ctx,
                host_dir_override=self._load_resolved_host_dir(host_id),
            )
        )

    def get_host_resources(self, host: HostInterface) -> HostResources:
        """The machine's recorded size, whether it is running or stopped.

        A stopped machine has no lease entry (the lease listing covers only
        running machines), but its row still carries the sizing columns, so the
        full-lifecycle listing is consulted first and the lease only as the
        old-connector fallback.
        """
        machine = self._find_workspace(host.id)
        if machine is not None:
            return host_resources_for_machine(machine.attributes, machine)
        leased = self._find_leased(host.id)
        return host_resources_for_machine(leased.attributes if leased is not None else {}, None)

    # Lifecycle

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
        """Lease a pool host and return it, via the fast (adopt) or slow (rebuild) path.

        The ``fast_mode`` build arg selects the path (default
        :data:`~imbue.mngr_imbue_cloud.primitives.DEFAULT_FAST_MODE`):

        - ``fast_mode=require`` -- the fast path. Lease a pool host whose
          ``attributes`` JSONB row exactly matches the requested attributes and
          adopt its pre-baked ``system-services`` agent (no transfer, minimal
          provision). If no exact match exists, raise
          ``FastPathUnavailableError`` so the caller can fall back.
        - ``fast_mode=prevent`` -- the slow path. Lease any adequately-sized
          available host (resource attributes only; ``repo_branch_or_tag`` /
          ``repo_url`` are dropped), destroy its baked container, and rebuild
          the host from scratch via the shared ``mngr_vps`` setup path,
          so mngr's standard create pipeline then does full client-side setup.

        Two address forms work for both paths:
          - ``...@.imbue_cloud_alice`` -- the per-account instance carries the
            account in ``config.account``.
          - ``...@.imbue_cloud -b account=alice@imbue.com`` -- the default
            instance takes the account from build args.

        Once a lease is obtained, any failure during the remaining setup
        releases the lease back to the pool before re-raising -- the client
        owns the machine the moment the connector marks it ``leased``.
        """
        if snapshot is not None:
            raise SnapshotsNotSupportedError(self.name)
        try:
            parsed = parse_imbue_cloud_build_args(build_args)
        except ValueError as exc:
            raise MngrError(f"Invalid build_args for imbue_cloud lease: {exc}") from exc

        account = self._require_account(parsed.account_override)
        token = self._get_access_token(account)
        # The declared ports (specs/published-ports) travel with the lease on
        # both paths: a slice's DNAT rules are fixed at carve, so only a host
        # baked with exactly this set can serve them, and the connector
        # answers no capacity otherwise.
        declared_ports = tuple(published_ports or ())

        match parsed.fast_mode:
            case FastMode.REQUIRE:
                # The fast path adopts the pre-baked pool-host container as-is. It
                # can tolerate start args the baked container already carries (the
                # pool_host template's docker run flags -- they are already in
                # effect), keeping the fast and slow paths in sync. It cannot honor
                # an --image swap or any other start arg, which would require a
                # rebuild via fast_mode=prevent.
                unsupported_start_args = tuple(
                    arg for arg in (start_args or ()) if arg not in FAST_PATH_ADOPTABLE_START_ARGS
                )
                if image is not None or unsupported_start_args:
                    # Name only the actual offender(s) so the message stays accurate
                    # whether it was an --image, unsupported start args, or both.
                    rejected_reasons: list[str] = []
                    if image is not None:
                        rejected_reasons.append(f"--image={image!r}")
                    if unsupported_start_args:
                        rejected_reasons.append(f"start args {list(unsupported_start_args)}")
                    raise MngrError(
                        "imbue_cloud fast_mode=require adopts the pre-baked agent as-is, so it cannot apply "
                        + " and ".join(rejected_reasons)
                        + ". Use fast_mode=prevent to rebuild."
                    )
                return self._create_host_fast_path(
                    name=name,
                    attributes=_resolve_fast_path_attributes(parsed.attributes),
                    token=token,
                    region=parsed.region,
                    published_ports=declared_ports,
                )
            case FastMode.PREVENT:
                return self._create_host_slow_path(
                    name=name,
                    attributes=parsed.attributes,
                    token=token,
                    image=image,
                    tags=tags,
                    start_args=start_args,
                    lifecycle=lifecycle,
                    known_hosts=known_hosts,
                    authorized_keys=authorized_keys,
                    passthrough_build_args=parsed.passthrough_build_args,
                    region=parsed.region,
                    published_ports=declared_ports,
                )
            case _ as unreachable:
                assert_never(unreachable)

    def _create_host_fast_path(
        self,
        *,
        name: HostName,
        attributes: LeaseAttributes,
        token: SecretStr,
        region: str | None,
        published_ports: Sequence[PublishedPortDeclaration],
    ) -> Host:
        """Lease an exact-attribute pool host and adopt its pre-baked agent.

        Raises ``FastPathUnavailableError`` (not ``ImbueCloudLeaseUnavailableError``)
        when no exact match exists, so the distinct signal lets a caller fall
        back to the slow path.
        """
        logger.info("imbue_cloud[{}] FAST PATH: leasing exact-attribute pool host for {!r}", self.name, str(name))
        progress = self.mngr_ctx.progress_reporter
        creating_host = CreatePhase.CREATING_HOST.step_id
        tmp_private_key, tmp_public_key, public_key_text = self._prepare_pending_keypair()
        progress.start_step(_LEASE_STEP, "Reserving a cloud machine", creating_host, None)
        lease_started_at = time.monotonic()
        try:
            lease_result = self.client.lease_host(
                token,
                attributes,
                public_key_text,
                str(name),
                region=region,
                published_ports=published_ports,
            )
        except ImbueCloudLeaseUnavailableError as exc:
            self._discard_pending_keypair(tmp_private_key, tmp_public_key)
            raise FastPathUnavailableError(
                f"No pool host exactly matches the requested attributes for the fast (adopt) path: {exc}"
            ) from exc
        progress.complete_step(_LEASE_STEP)
        leased_at = time.monotonic()
        logger.debug(
            "imbue_cloud[{}] FAST PATH: leased pool host {} in {:.2f}s",
            self.name,
            lease_result.host_id,
            leased_at - lease_started_at,
        )
        self.reset_caches()

        host_id = HostId(lease_result.host_id)
        with (
            self._release_lease_on_failure(token, str(lease_result.host_db_id), host_id, "fast-path setup"),
            progress.step(ProgressStepId("imbue_cloud.adopt"), "Connecting to the machine", creating_host),
        ):
            # Install the keypair inside the guard, before any check that can
            # refuse the lease: the connector has already marked the host
            # leased, so a failure here (e.g. an OSError while moving the key
            # files) must still release the lease, and once the keypair sits
            # under the host's state dir the guard's cleanup removes it too.
            final_private_key, _final_public_key = self._install_leased_keypair(
                host_id, tmp_private_key, tmp_public_key
            )
            self._ensure_lease_publishes_declared_ports(lease_result, published_ports)
            self._persist_lease_meta(host_id, lease_result)
            # Pin the baked VM-root + container host keys the connector recorded
            # (strict host-key checking, no trust-on-first-use). Fail closed if the
            # connector did not return them (too old) rather than silently scanning.
            if not lease_result.outer_host_public_key or not lease_result.container_host_public_key:
                raise MngrError(f"lease of host {host_id} returned no pinned SSH host keys; upgrade the connector")
            self._record_host_key(
                host_id, lease_result.vps_address, lease_result.ssh_port, lease_result.outer_host_public_key
            )
            known_hosts_path = self._record_host_key(
                host_id,
                lease_result.vps_address,
                lease_result.container_ssh_port,
                lease_result.container_host_public_key,
            )
            # The pool host's ``<host_dir>/data.json`` was baked with a
            # placeholder host name; rewrite it to the user-supplied name so
            # the DEFAULT_WORKSPACE_TEMPLATE bootstrap inherits the user's
            # chosen workspace name. Try this provider's configured host_dir
            # first, then the other known layouts, so mixed pool generations
            # both lease correctly whichever layout this client is configured for.
            leased_host_dir = self._rename_leased_host_record(
                host_id, lease_result, final_private_key, known_hosts_path, name
            )
            # Record before building the host: the rewrite just proved which
            # layout this pool host carries, and no discovery pass has run for
            # it yet, so this is the only thing standing between a mismatched
            # client and an adopt path that quietly re-provisions the container.
            self._persist_resolved_host_dir(host_id, leased_host_dir)
            host = self._build_host_object(
                self._leased_info_from_result(lease_result), is_freshly_leased_by_this_process=True
            )
        logger.info(
            "imbue_cloud[{}] FAST PATH: adopted pre-baked agent {} on leased host {} {:.2f}s after the lease",
            self.name,
            lease_result.agent_id,
            host_id,
            time.monotonic() - leased_at,
        )
        return host

    def _rename_leased_host_record(
        self,
        host_id: HostId,
        lease_result: LeaseResult,
        private_key_path: Path,
        known_hosts_path: Path,
        name: HostName,
    ) -> str:
        """Rewrite the host name in the leased container's host record; returns the host_dir the record lives in."""
        with log_span("Rewriting the host name in the data.json of leased host {}", host_id):
            return _rewrite_container_host_name(
                vps_address=lease_result.vps_address,
                container_ssh_port=lease_result.container_ssh_port,
                private_key_path=private_key_path,
                known_hosts_path=known_hosts_path,
                new_host_name=str(name),
                data_json_paths=tuple(
                    f"{candidate}/data.json" for candidate in (str(self.host_dir), *self._fallback_host_dirs())
                ),
            )

    def _create_host_slow_path(
        self,
        *,
        name: HostName,
        attributes: LeaseAttributes,
        token: SecretStr,
        image: ImageReference | None,
        tags: Mapping[str, str] | None,
        start_args: Sequence[str] | None,
        lifecycle: HostLifecycleOptions | None,
        known_hosts: Sequence[str] | None,
        authorized_keys: Sequence[str] | None,
        passthrough_build_args: tuple[str, ...],
        region: str | None,
        published_ports: Sequence[PublishedPortDeclaration],
    ) -> Host:
        """Lease any available host (relaxed attributes), nuke its container, and rebuild it.

        The rebuilt container keeps the lease's pre-baked ``host_id`` /
        ``agent_id`` (so mngr identity stays aligned with the connector's lease
        row) but has no on-disk agent state, so the returned ``ImbueCloudHost``
        falls through to mngr's standard full create + provision pipeline --
        exactly as if this were a fresh OVH host.
        """
        relaxed_attributes = attributes.relaxed()
        logger.info(
            "imbue_cloud[{}] SLOW PATH: no fast match requested; leasing any available host "
            "(relaxed attributes {}) to rebuild for {!r}",
            self.name,
            relaxed_attributes.to_request_dict(),
            str(name),
        )
        progress = self.mngr_ctx.progress_reporter
        creating_host = CreatePhase.CREATING_HOST.step_id
        tmp_private_key, tmp_public_key, public_key_text = self._prepare_pending_keypair()
        progress.start_step(_LEASE_STEP, "Reserving a cloud machine", creating_host, None)
        try:
            # The region constraint and the declared ports are NOT relaxed: the
            # rebuilt container can only republish ports the box already DNATs.
            lease_result = self.client.lease_host(
                token,
                relaxed_attributes,
                public_key_text,
                str(name),
                region=region,
                published_ports=published_ports,
            )
        except ImbueCloudLeaseUnavailableError:
            # Genuinely no available host in the pool -- nothing was leased, so
            # there is nothing to release. Surface the pool-exhausted signal.
            self._discard_pending_keypair(tmp_private_key, tmp_public_key)
            raise
        progress.complete_step(_LEASE_STEP)
        self.reset_caches()

        host_id = HostId(lease_result.host_id)
        with (
            self._release_lease_on_failure(token, str(lease_result.host_db_id), host_id, "slow-path rebuild"),
            progress.step(_REBUILD_STEP, "Rebuilding the machine", creating_host),
        ):
            # Install the keypair inside the guard, before any check that can
            # refuse the lease: the connector has already marked the host
            # leased, so a failure here (e.g. an OSError while moving the key
            # files) must still release the lease, and once the keypair sits
            # under the host's state dir the guard's cleanup removes it too.
            _final_private_key, final_public_key = self._install_leased_keypair(
                host_id, tmp_private_key, tmp_public_key
            )
            self._ensure_lease_publishes_declared_ports(lease_result, published_ports)
            self._persist_lease_meta(host_id, lease_result)
            per_host_public_key = final_public_key.read_text().strip()
            rebuilt_container_public_key = self._rebuild_leased_container(
                host_id=host_id,
                name=name,
                lease_result=lease_result,
                per_host_public_key=per_host_public_key,
                image=image,
                tags=tags,
                start_args=start_args,
                lifecycle=lifecycle,
                known_hosts=known_hosts,
                authorized_keys=authorized_keys,
                passthrough_build_args=passthrough_build_args,
            )
            # Pin the VM-root host key (deterministic, unchanged by the rebuild,
            # from the connector) and the rebuilt container's freshly-generated
            # host key (known locally from the rebuild provider). The connector's
            # recorded *initial* container key is intentionally NOT used here -- the
            # rebuild replaced it -- and there is no write-back: this container is
            # the user's now. No scan, no trust-on-first-use.
            if lease_result.outer_host_public_key:
                self._record_host_key(
                    host_id, lease_result.vps_address, lease_result.ssh_port, lease_result.outer_host_public_key
                )
            self._record_host_key(
                host_id, lease_result.vps_address, lease_result.container_ssh_port, rebuilt_container_public_key
            )
            # The rebuilt container carries no baked agent state, so the host's
            # create hooks fall through to mngr's standard full create +
            # provision (this method's "fresh OVH host" contract) while still
            # minting the services agent at the lease's agent id.
            host = self._build_host_object(
                self._leased_info_from_result(lease_result), is_freshly_leased_by_this_process=False
            )
        logger.info(
            "imbue_cloud[{}] SLOW PATH: rebuilt container on leased host {} (lease {}); "
            "mngr will now run full client-side setup",
            self.name,
            host_id,
            lease_result.host_db_id,
        )
        return host

    def _rebuild_leased_container(
        self,
        *,
        host_id: HostId,
        name: HostName,
        lease_result: LeaseResult,
        per_host_public_key: str,
        image: ImageReference | None,
        tags: Mapping[str, str] | None,
        start_args: Sequence[str] | None,
        lifecycle: HostLifecycleOptions | None,
        known_hosts: Sequence[str] | None,
        authorized_keys: Sequence[str] | None,
        passthrough_build_args: tuple[str, ...],
        # the rebuilt container's (freshly-generated) host public key, to pin
    ) -> str:
        """Tear down the leased VPS's baked container and rebuild it from the DEFAULT_WORKSPACE_TEMPLATE Dockerfile.

        Delegates both teardown and rebuild to the single canonical
        ``mngr_vps`` setup path, run over the root SSH the lease granted.
        The per-host public key is added to the rebuilt container's
        ``authorized_keys`` so the returned ``ImbueCloudHost`` (which uses the
        per-host key) can reach it. Returns the rebuilt container's host public
        key (the rebuild provider's own, known locally -- no scan) so the caller
        can pin it.
        """
        # A slice's container is reached at a box-forwarded host port that differs
        # from the in-VM publish port, so its rebuild must use the slice provider
        # (which splits publish vs connect ports) rather than the plain vps_docker
        # one. Detected by the lease's container port differing from the standard
        # publish port -- true only for slices (forwarded ports), never OVH VPSes.
        is_slice = lease_result.container_ssh_port != self.config.container_ssh_port
        # The VPS machinery reports its steps under the create's ``creating_host``
        # phase; here they are the rebuild's own, so they nest under the rebuild step.
        delegated_ctx = self.mngr_ctx.model_copy_update(
            to_update(
                self.mngr_ctx.field_ref().progress_reporter,
                NestedProgressReporter(
                    inner=self.mngr_ctx.progress_reporter,
                    outer_parent_id=CreatePhase.CREATING_HOST.step_id,
                    nested_parent_id=_REBUILD_STEP,
                ),
            )
        )
        delegated_provider: VpsProvider = (
            build_slice_rebuild_provider(
                name=self.name, config=self.config, mngr_ctx=delegated_ctx, lease_result=lease_result
            )
            if is_slice
            else build_delegated_vps_provider(name=self.name, config=self.config, mngr_ctx=delegated_ctx)
        )
        # The VPS root host key (port 22 for OVH; the box-forwarded VM-root port
        # for a slice) feeds the rebuilt host's record AND is pinned in the
        # delegated provider's own known_hosts, so its outer connections -- e.g.
        # the certified-data sync callback -- pass strict host-key checking
        # instead of failing on a missing entry. It is the deterministic key the
        # connector recorded at bake time (no scan); the container rebuild does
        # not change it.
        vps_host_public_key = lease_result.outer_host_public_key or ""
        if vps_host_public_key:
            delegated_provider.record_outer_host_key(
                lease_result.vps_address, lease_result.ssh_port, vps_host_public_key, host_id=host_id
            )
        combined_authorized_keys = tuple(authorized_keys or ()) + (per_host_public_key,)
        with self._outer_for_leased_vps(host_id, lease_result) as outer:
            # A slice's container trusts the tier's SSH CA (the connector and
            # analytics reach it by certificate, never by a static key); the
            # rebuilt container must keep that trust, and the VM is where the
            # bake left the CA.
            rebuilt_container_ssh_config_files = (
                read_container_ca_trust_files_from_vm(outer)
                if should_read_container_ca_trust_from_vm(is_slice=is_slice)
                else ()
            )
            delegated_provider.teardown_container_on_existing_vps(outer, host_id)
            # Re-apply the full idempotent host setup on the leased VPS before
            # rebuilding, so a host baked with an old version (or before runsc
            # existed) is brought up to current: pinned Docker, runsc, sshd
            # tuning, base packages. This is the single source of truth shared
            # with the OVH bake + cloud-init backends. Runs after teardown (no
            # container running, so a Docker upgrade/restart is safe) and before
            # the rebuild; a failure raises and aborts the create. ``runsc`` is
            # installed when the provider is configured for it (minds writes
            # ``install_gvisor_runtime=true`` into the per-account block), so the
            # rebuilt container can run under ``--runtime runsc``. qemu purge is
            # enabled because the pool is OVH-backed (a no-op when no qemu).
            # Skipped for slices: the slice VM's guest image already carries
            # Docker, runsc and sshd, so the OVH/runsc/qemu host-setup does not apply.
            if not is_slice:
                apply_host_setup_on_outer(
                    outer,
                    install_gvisor_runtime=self.config.install_gvisor_runtime,
                    is_qemu_purge_enabled=True,
                )
            delegated_provider.create_host_on_existing_vps(
                outer=outer,
                host_id=host_id,
                name=name,
                vps_ip=lease_result.vps_address,
                vps_instance_id=VpsInstanceId(str(lease_result.host_db_id)),
                vps_ssh_key_id=None,
                vps_host_public_key=vps_host_public_key,
                region="imbue-cloud-pool",
                plan="imbue-cloud-pool",
                image=image,
                tags=tags,
                build_args=passthrough_build_args,
                start_args=start_args,
                lifecycle=lifecycle,
                known_hosts=known_hosts,
                authorized_keys=combined_authorized_keys,
                extra_ssh_config_files=rebuilt_container_ssh_config_files,
            )
        # The rebuilt container's host key is the delegated provider's own
        # (injected into the container at rebuild), so it is known locally without
        # any scan. Read it via the provider's public host-key accessor (second
        # element is the container key) rather than the private keypair method.
        _outer_host_public_key, rebuilt_container_public_key = delegated_provider.get_ssh_host_public_keys(host_id)
        if not rebuilt_container_public_key:
            raise MngrError(
                f"rebuilt container for host {host_id} did not surface its sshd host public key; cannot pin it"
            )
        return rebuilt_container_public_key

    @contextmanager
    def _outer_for_leased_vps(
        self, host_id: HostId, lease_result: LeaseResult
    ) -> Generator[OuterHostInterface, None, None]:
        """Open an outer host (root@vps:ssh_port) for the leased VPS via the per-host key.

        Pins the VPS root host key the connector recorded (the deterministic
        VM-root/VPS-root key) so strict host-key checking succeeds on the very
        first connection -- no scan, no trust-on-first-use.
        """
        private_key_path, _ = self._host_keypair_paths(host_id)
        known_hosts_path = self._ensure_host_key_pinned(
            host_id, lease_result.vps_address, lease_result.ssh_port, lease_result.outer_host_public_key
        )
        pyinfra_host = create_pyinfra_host(
            hostname=lease_result.vps_address,
            port=lease_result.ssh_port,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            ssh_user=lease_result.ssh_user,
        )
        outer = OuterHost(
            id=host_id,
            connector=PyinfraConnector(pyinfra_host),
            mngr_ctx=self.mngr_ctx,
        )
        try:
            yield outer
        finally:
            outer.disconnect()

    def _ensure_lease_publishes_declared_ports(
        self, lease_result: LeaseResult, published_ports: Sequence[PublishedPortDeclaration]
    ) -> None:
        """Refuse a lease that does not carry every declared port; raises PublishedPortUnsupportedError.

        The exact match lives in the connector's lease query, and a connector from before
        published ports ignores the request's declarations and leases any host; checking the
        answer keeps such a lease from becoming a host that quietly publishes nothing
        (specs/published-ports/spec.md, D3). Called inside the release guard, so the lease
        goes back to the pool.
        """
        missing = declarations_missing_from_wire(published_ports, lease_result.published_ports)
        if missing:
            raise PublishedPortUnsupportedError(
                self.name,
                str(missing[0]),
                "the connector leased a host that does not publish it; upgrade the connector or rebake the pool",
            )

    @contextmanager
    def _release_lease_on_failure(
        self,
        token: SecretStr,
        host_db_id: str,
        host_id: HostId,
        phase: str,
    ) -> Generator[None, None, None]:
        """Release the lease back to the pool if the wrapped setup fails.

        The client owns the machine the moment the connector marks it leased,
        so any failure after a successful lease must return the host so it is
        not leaked. No data wipe is attempted -- nothing sensitive exists on a
        freshly-leased host yet, and it may not even be reachable.

        Implemented with a success flag + ``finally`` (rather than ``except``)
        so the wrapped exception propagates untouched while the lease is still
        released on any non-success exit.
        """
        is_success = False
        try:
            yield
            is_success = True
        finally:
            if not is_success:
                logger.warning(
                    "imbue_cloud[{}] {} failed for host {}; releasing lease {} back to the pool",
                    self.name,
                    phase,
                    host_id,
                    host_db_id,
                )
                self._release_lease_quietly(token, host_db_id)
                self._cleanup_local_host_state(host_id)

    def _release_lease_quietly(self, token: SecretStr, host_db_id: str) -> None:
        """Best-effort release of a lease; logs (never raises) on failure.

        Used only by the create-rollback path, where the *original* failure is
        what the operator needs to see -- a release problem here must not mask
        it, so we catch and log rather than propagate.
        """
        try:
            self.client.release_host(token, host_db_id)
        except ImbueCloudConnectorError as exc:
            logger.warning("imbue_cloud[{}] release of lease {} did not succeed: {}", self.name, host_db_id, exc)

    def _prepare_pending_keypair(self) -> tuple[Path, Path, str]:
        """Generate a per-lease SSH keypair in a temp dir (host_id not yet known)."""
        leases_dir = self._provider_data_dir() / "leases"
        leases_dir.mkdir(parents=True, exist_ok=True)
        tmp_key_dir = leases_dir / f"pending-{int(time.time() * 1000)}"
        tmp_key_dir.mkdir(parents=True, exist_ok=True)
        tmp_private_key, tmp_public_key = save_ssh_keypair(tmp_key_dir, IMBUE_CLOUD_CLIENT_KEY_NAME)
        return tmp_private_key, tmp_public_key, tmp_public_key.read_text().strip()

    def _discard_pending_keypair(self, tmp_private_key: Path, tmp_public_key: Path) -> None:
        """Remove a pending keypair + its temp dir when the lease never happened."""
        for path in (tmp_private_key, tmp_public_key):
            try:
                path.unlink()
            except OSError:
                pass
        try:
            tmp_private_key.parent.rmdir()
        except OSError:
            pass

    def _install_leased_keypair(
        self,
        host_id: HostId,
        tmp_private_key: Path,
        tmp_public_key: Path,
    ) -> tuple[Path, Path]:
        """Move a pending keypair into the canonical ``hosts/<host_id>/`` location."""
        final_private_key, final_public_key = self._host_keypair_paths(host_id)
        tmp_private_key.replace(final_private_key)
        tmp_public_key.replace(final_public_key)
        final_private_key.chmod(0o600)
        # Best-effort cleanup of the pending dir; harmless if peers remain.
        try:
            tmp_private_key.parent.rmdir()
        except OSError:
            pass
        return final_private_key, final_public_key

    def _persist_lease_meta(self, host_id: HostId, lease_result: LeaseResult) -> None:
        """Persist lease metadata so later commands find host_db_id without the connector.

        Also records the lease's endpoints as the ones the host's pins are
        written at, so that once user-origin pins sit there (this device's
        adoption, or a sibling's arriving through the synced record) a later
        relocation starts from these coordinates rather than the port-order
        fallback. An unadopted host's bootstrap pins are never relocated: the
        connector-key add-if-absent re-pins them at the new endpoints.
        """
        lease_meta_path = self._host_state_dir(host_id) / "lease.json"
        lease_meta_path.write_text(json.dumps(lease_result.model_dump(), indent=2, default=str))
        record_bound_endpoints(
            self._host_state_dir(host_id),
            BoundEndpoints(
                vps_address=lease_result.vps_address,
                ssh_port=lease_result.ssh_port,
                container_ssh_port=lease_result.container_ssh_port,
                published_endpoints=tuple(
                    published_endpoints_from_wire(lease_result.published_ports, lease_result.vps_address)
                ),
            ),
        )

    def _record_host_key(
        self,
        host_id: HostId,
        hostname: str,
        port: int,
        public_key: str,
    ) -> Path:
        """Authoritatively pin ``public_key`` for ``hostname:port`` (replacing any prior entry).

        Used at lease/rebuild time when we hold the definitive key -- the
        connector's recorded key for an adopted container/VM-root, or the rebuild
        provider's own key for a slow-path-rebuilt container. Written through the
        host-key pin store as a bootstrap-origin pin (adoption's user-origin pins
        arrive in a later phase and can never be displaced by these). Returns the
        known_hosts path. No scan, no trust-on-first-use.
        """
        known_hosts_path = self._host_known_hosts_path(host_id)
        known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        if not known_hosts_path.exists():
            known_hosts_path.touch()
        add_host_to_known_hosts(known_hosts_path, hostname, port, public_key, host_id=host_id)
        return known_hosts_path

    def _ensure_host_key_pinned(
        self,
        host_id: HostId,
        hostname: str,
        port: int,
        public_key: str | None,
    ) -> Path:
        """Pin ``public_key`` for ``hostname:port`` only if no pin of its keytype exists.

        Add-if-absent per (host:port, keytype) through the host-key pin store: an
        existing same-keytype pin is left untouched, so a slow-path-rebuilt
        container's locally-recorded host key is never clobbered by the
        connector's (stale) initial key -- but a pin of a *different* keytype
        never blocks this one, so a foreign-keytype entry (e.g. from older
        tooling) cannot starve the endpoint of the key it actually needs. Used by
        later operations to recover a fresh machine from the connector-provided
        key. A None key (connector too old to return it) is a no-op -- the
        connection then fails strict checking rather than falling back to
        trust-on-first-use.
        """
        known_hosts_path = self._host_known_hosts_path(host_id)
        known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        if not known_hosts_path.exists():
            known_hosts_path.touch()
        if public_key:
            add_host_to_known_hosts(
                known_hosts_path,
                hostname,
                port,
                public_key,
                host_id=host_id,
                is_add_if_absent=True,
            )
        return known_hosts_path

    def _leased_info_from_result(self, lease_result: LeaseResult) -> LeasedHostInfo:
        """Build a ``LeasedHostInfo`` from a fresh lease response."""
        return LeasedHostInfo(
            host_db_id=lease_result.host_db_id,
            vps_address=lease_result.vps_address,
            ssh_port=lease_result.ssh_port,
            ssh_user=lease_result.ssh_user,
            container_ssh_port=lease_result.container_ssh_port,
            agent_id=lease_result.agent_id,
            host_id=lease_result.host_id,
            host_name=lease_result.host_name,
            attributes=lease_result.attributes,
            leased_at="",
            outer_host_public_key=lease_result.outer_host_public_key,
            container_host_public_key=lease_result.container_host_public_key,
            published_ports=lease_result.published_ports,
        )

    def _resolve_container_id_on_outer(self, outer: OuterHostInterface, host_id: HostId) -> str | None:
        """Look up the docker container id for the given inner host on its outer VPS.

        Returns None when no container with that label exists. Containers are
        identified by ``com.imbue.mngr.host-id=<host_id>`` (the canonical
        ``LABEL_HOST_ID`` from ``mngr_vps``).
        """
        result = outer.execute_idempotent_command(
            f"docker ps -aq --filter label=com.imbue.mngr.host-id={shlex.quote(str(host_id))} | head -1"
        )
        if not result.success:
            raise MngrError(f"failed to look up container for host {host_id} on outer: {result.stderr.strip()}")
        container_id = result.stdout.strip()
        return container_id or None

    def _run_outer_docker_command(
        self,
        outer: OuterHostInterface,
        docker_args: str,
        *,
        host_id: HostId,
        label: str,
    ) -> str:
        """Run ``docker <docker_args>`` on the outer host; raise on non-zero exit."""
        result = outer.execute_idempotent_command(f"docker {docker_args}")
        if not result.success:
            raise MngrError(
                f"VPS root SSH command {label!r} failed for host {host_id}: "
                f"stdout={result.stdout.strip()!r} stderr={result.stderr.strip()!r}"
            )
        return result.stdout.strip()

    def stop_host(
        self,
        host: HostInterface | HostId,
        create_snapshot: bool = True,
        timeout_seconds: float = 60.0,
    ) -> None:
        """Stop the docker container on the leased VPS via the outer host.

        Stops the *whole workspace*: the container is stopped gracefully
        first (so agents shut down cleanly), then the connector halts the
        slice VM and uploads its disks to the tier's storage bucket in the
        background -- the workspace shows as stopping until the upload
        verifies and lands it on stopped; its halted local VM (and the
        bare-metal slot) is kept through the local-retention window, then
        reaped. ``mngr start`` brings the same workspace back --
        near-instantly inside the window, via a restore onto any same-region
        box after it. Returns once the stop is accepted (the VM halts
        seconds later; the upload runs server-side).

        Against a connector that predates /workspaces, this falls back to
        the old container-only stop (the VM keeps running and billing).
        """
        host_id = host.id if isinstance(host, HostInterface) else host
        # Graceful container stop first, so in-container agents exit cleanly
        # before the VM is halted. Best-effort: an unreachable container must
        # not block the VM stop (the halt supersedes it anyway).
        try:
            with self.outer_host_for(host_id) as outer:
                assert outer is not None
                container_id = self._resolve_container_id_on_outer(outer, host_id)
                if container_id is not None:
                    self._run_outer_docker_command(
                        outer, f"stop {shlex.quote(container_id)}", host_id=host_id, label="docker-stop"
                    )
                    logger.debug("Stopped container {} for host {}", container_id, host_id)
        except MngrError as exc:
            logger.warning("stop_host: container stop for {} failed ({}); proceeding with VM stop", host_id, exc)

        leased = self._find_leased(host_id)
        if leased is None:
            logger.debug("stop_host: no lease entry for {}; nothing further to stop", host_id)
            return
        account = self._require_account()
        token = self._get_access_token(account)
        try:
            status = self.client.stop_workspace(token, str(leased.host_db_id))
        except WorkspacesEndpointUnavailableError:
            logger.warning(
                "stop_host: connector has no /workspaces; container stopped but the VM for {} keeps running "
                "(redeploy the connector to enable full workspace stop)",
                host_id,
            )
            return
        self.reset_caches()
        logger.debug("Workspace stop accepted for host {} (status={})", host_id, status)

    def start_host(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId | None = None,
    ) -> Host:
        """Start the previously-stopped docker container, relaunch its sshd, and return the Host.

        A bare ``docker start`` is not enough to bring a leased host back: the
        in-container sshd is launched via ``docker exec`` (the container's CMD is
        just a sleep), so the sshd *process* does not survive the stop. The
        container filesystem -- including the per-host authorized key and the
        served host key -- is preserved across a ``docker stop``/``docker
        start``, so only sshd needs re-establishing; without it the subsequent
        ``mngr start`` SSH into the container hangs until timeout and the host is
        left dead and UI-unrecoverable. So, over the outer root SSH (which works
        independently of the container's sshd), we relaunch sshd and wait for it
        to accept connections.
        """
        host_id = host.id if isinstance(host, HostInterface) else host
        if snapshot_id is not None:
            raise SnapshotsNotSupportedError(self.name)
        # A stopped (or still-stopping/starting) workspace has no running VM:
        # ask the connector to start it and poll until it is running again,
        # then fall through to the container relaunch against the (possibly
        # new) coordinates. A running workspace skips straight to the
        # container relaunch, exactly as before.
        workspace = self._find_workspace(host_id)
        if workspace is not None and workspace.status != WorkspaceStatus.RUNNING:
            self._start_workspace_and_wait(host_id, workspace)
        leased = self._find_leased(host_id)
        if leased is None:
            raise HostNotFoundError(self.name, host_id)
        with self.outer_host_for(host_id) as outer:
            assert outer is not None
            container_id = self._resolve_container_id_on_outer(outer, host_id)
            if container_id is None:
                raise MngrError(
                    f"start_host: no docker container with label com.imbue.mngr.host-id={host_id} on {leased.vps_address}"
                )
            self._run_outer_docker_command(
                outer, f"start {shlex.quote(container_id)}", host_id=host_id, label="docker-start"
            )
            logger.debug("Started container {} for host {}", container_id, host_id)
            # The container's CMD is just a sleep, so a freshly started container
            # is not running sshd (it is launched via ``docker exec``, never the
            # entrypoint); launch it. Otherwise the wait below (and the later
            # ``mngr start`` SSH) would hang until timeout and the host would be
            # unrecoverable.
            start_container_sshd(outer, container_id)
            self._wait_for_container_sshd(leased)
        # A restart may have rebooted the VM; make the host build below run a
        # full adoption re-verification rather than the durable already-verified
        # path.
        self._adoption_attempted_host_ids.discard(str(host_id))
        invalidate_adoption_verification(self._host_state_dir(host_id))
        return self._build_host_object(leased, is_freshly_leased_by_this_process=False)

    def _start_workspace_and_wait(self, host_id: HostId, workspace: WorkspaceInfo) -> None:
        """Drive a stopped (or still-stopping) workspace to running and wait for it.

        The start is asynchronous server-side (restore may download the
        workspace onto a different box), so this polls the workspace until
        it reports ``running`` -- then refreshes caches and re-pins the host
        keys under the (possibly new) address/ports. A workspace still
        ``stopping`` is waited out first (the connector refuses starts
        mid-stop; its upload usually verifies within minutes) and the start
        is requested the moment it lands on ``stopped``. A stop an operator
        holds (``maintenance``, ``suspension``) is refused at once with
        ``ImbueCloudWorkspaceHeldError``: only an operator start ends it. A
        start that lands back on ``stopped`` with a recorded error raises
        ``WorkspaceStartFailedError`` (e.g. "no capacity available right now,
        try again later"); the artifact is untouched and the start can simply
        be retried.
        """
        if workspace.status == WorkspaceStatus.UNKNOWN:
            # A lifecycle state this client version cannot interpret: driving a
            # start from it would act blindly, so refuse with the remedy
            # (before any account/token work -- the refusal needs neither).
            raise _unrecognized_workspace_status_error(host_id)
        if workspace.status == WorkspaceStatus.CRASHED:
            raise _workspace_abandoned_error(host_id, workspace.transition_error)
        account = self._require_account()
        host_db_id = str(workspace.host_db_id)
        state = _WorkspaceStartPollState()
        if workspace.status == WorkspaceStatus.STARTING:
            # A start is already in flight (e.g. a concurrent request): wait on
            # it rather than layering another request on top.
            state.is_start_requested = True

        outcome, _poll_count, _elapsed = poll_for_value(
            lambda: _advance_workspace_start(
                self.client, lambda: self._get_access_token(account), host_db_id, host_id, state
            ),
            timeout=_WORKSPACE_START_TIMEOUT_SECONDS,
            poll_interval=_WORKSPACE_START_POLL_SECONDS,
        )
        if outcome is None:
            last_status = state.last_observed_status.value if state.last_observed_status is not None else "unknown"
            error_note = (
                f"; last recorded transition error: {state.last_transition_error}"
                if state.last_transition_error
                else ""
            )
            raise WorkspaceStartTimeoutError(
                f"host {host_id} did not reach running within {_WORKSPACE_START_TIMEOUT_SECONDS:.0f}s "
                f"(last observed status: {last_status}{error_note})"
            )
        if isinstance(outcome, Exception):
            raise outcome
        # Fresh coordinates: refresh every cache and, before anything that can
        # still fail, force a full adoption re-verification on the next host
        # build (a relocation never re-runs cloud-init, but the address and
        # ports changed) and move the host's own pins (unchanged keys, origins
        # intact) to the
        # new endpoints -- neither needs the VM's sshd up yet.
        self.reset_caches()
        started = leased_info_from_workspace(outcome)
        self._adoption_attempted_host_ids.discard(str(host_id))
        invalidate_adoption_verification(self._host_state_dir(host_id))
        self._rebind_host_key_pins(started)
        # Then let the connector-key add-if-absent fill any endpoint the store
        # had nothing for (a fresh machine, an unadopted host).
        wait_for_sshd(started.vps_address, started.ssh_port, _SSH_WAIT_TIMEOUT_SECONDS)
        self._ensure_outer_host_key_known(started)
        self._ensure_container_host_key_known(started)
        logger.debug(
            "Workspace {} is running again on {} (ports vm={}/container={})",
            host_id,
            started.vps_address,
            started.ssh_port,
            started.container_ssh_port,
        )

    def _wait_for_container_sshd(self, leased: LeasedHostInfo) -> None:
        """Wait for the container's sshd to accept connections on the leased VPS's port."""
        wait_for_sshd(leased.vps_address, leased.container_ssh_port, _SSH_WAIT_TIMEOUT_SECONDS)

    def destroy_host(self, host: HostInterface | HostId) -> None:
        """Wipe user data on the leased VPS and release the lease back to the pool.

        Three phases, in order, so the data is unreachable to the next user
        before the lease is returned to the pool:

        1. Stop + remove the workspace container, drop the per-host named
           docker volume, delete the per-host btrfs subvolume under
           ``/mngr-btrfs/``, run ``docker system prune -a -f --volumes``,
           and wipe ``/root`` and ``/tmp`` (preserving ``authorized_keys``
           so the pool-management ssh path keeps working through cleanup).
        2. Release the lease via the connector's ``/hosts/{id}/release``
           endpoint -- the row flips to ``released`` and the connector destroys
           the leased slice's VM.
        3. Drop local per-host state (ssh keys, known_hosts, cached records).

        Best-effort across steps: a failed wipe still proceeds to release
        (because a stuck VPS would otherwise leak a paid lease indefinitely),
        and the data wipe is non-gating because the slice's VM is destroyed
        wholesale by the connector's release route regardless. A failed
        release, however, means the paid lease is leaked -- it is recorded as a
        ``HOST_RESOURCE_REMAINS`` failure and local cleanup is intentionally
        skipped (removing local SSH keys for a host that was never released
        would make mngr unable to reach the still-running VPS). Operators see
        warnings for each partial failure.

        Best-effort: real cleanup failures (resources left behind) are raised
        as a ``CleanupFailedGroup``; returns normally on full success or benign
        "already gone" outcomes. See specs/cleanup-error-aggregation.md.

        Use ``mngr stop`` (-> ``stop_host``) instead when you intend to
        resume the workspace later on the same VPS -- that path preserves
        the lease and the on-disk data.
        """
        self._wipe_and_release_pool_host(host)

    def delete_host(self, host: HostInterface) -> None:
        """Same as ``destroy_host``; provided for the GC code path.

        mngr's GC calls ``delete_host`` after the destroyed-host grace
        period. Since ``destroy_host`` is now terminal (wipes + releases
        the lease immediately), ``delete_host`` is functionally a re-run
        of the same flow -- it's a no-op for an already-released lease
        and a recovery path if a previous destroy crashed mid-wipe.
        """
        # delete_host returns None per the interface; cleanup failures are surfaced through
        # destroy_host, not here. GC calls delete_host after the grace period as a recovery
        # re-run, so a residual leftover-resource failure must not abort the GC sweep -- the
        # shared flow's CleanupFailedGroup is logged and swallowed.
        try:
            self._wipe_and_release_pool_host(host)
        except CleanupFailedGroup as group:
            logger.warning("Cleanup left resources behind while deleting host {}: {}", host.id, group)

    def _wipe_and_release_pool_host(self, host: HostInterface | HostId) -> None:
        """Shared implementation for ``destroy_host`` and ``delete_host``.

        See ``destroy_host`` for the contract. Split out so both entry
        points run identically; both are now terminal for imbue_cloud.

        Raises a ``CleanupFailedGroup`` carrying the real cleanup failures
        (resources left behind); returns normally otherwise. The wipe step is
        non-gating (warn-only): the leased slice's VM is destroyed wholesale by
        the connector's release route after the release, so residual data on it
        is not a leaked resource from mngr's accounting. A failed release leaks
        the paid lease and is recorded as ``HOST_RESOURCE_REMAINS``.
        """
        failures: list[CleanupFailure] = []
        host_id = host.id if isinstance(host, HostInterface) else host
        leased = self._find_leased(host_id)
        host_db_id = self._resolve_host_db_id(host, host_id)

        if host_db_id is None:
            logger.warning(
                "destroy_host: connector has no record of host {} (already released?); running local cleanup only.",
                host_id,
            )
            self._cleanup_local_host_state(host_id)
            if failures:
                raise CleanupFailedGroup.from_failures(failures)
            return

        if leased is not None:
            try:
                with self.outer_host_for(host_id) as outer:
                    assert outer is not None
                    script = build_pool_host_wipe_script(host_id)
                    result = outer.execute_idempotent_command(script, timeout_seconds=300.0)
                    if not result.success:
                        # The script exits 0 at the end on purpose; a non-zero
                        # exit indicates the SSH transport itself or shell-
                        # invocation framing failed. Log + proceed -- release
                        # is the gating step regardless.
                        logger.warning(
                            "destroy_host: wipe script returned non-zero for {} "
                            "(stderr={!r}); proceeding with release.",
                            host_id,
                            result.stderr.strip(),
                        )
                    else:
                        logger.debug("Wiped pool VPS data for host {}", host_id)
            except HostNotFoundError:
                logger.warning(
                    "destroy_host: SSH key for host {} is missing; cannot wipe data on VPS. Proceeding with release.",
                    host_id,
                )
            except MngrError as exc:
                logger.warning(
                    "destroy_host: data wipe failed for host {}: {}. Proceeding with release.",
                    host_id,
                    exc,
                )

        account = self._require_account()
        token = self._get_access_token(account)
        # release_host raises ImbueCloudConnectorError on failure (transport
        # error or non-2xx, e.g. the synchronous release returning 5xx when
        # the OVH cancel failed); the idempotent ``already_released`` case is
        # a 2xx and returns normally, so any exception here means the paid
        # lease is actually leaked. Record it as HOST_RESOURCE_REMAINS and
        # return WITHOUT running local cleanup -- cleaning up here would make
        # mngr "forget" a host that was never actually released (the old
        # silent-orphan bug) and drop the local SSH keys needed to reach the
        # still-running VPS.
        try:
            self.client.release_host(token, host_db_id)
        except ImbueCloudConnectorError as exc:
            logger.warning("Failed to release leased VPS for host {}: {}", host_id, exc)
            failures.append(
                CleanupFailure(
                    category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
                    message=f"failed to release leased VPS for host {host_id}: {exc}",
                    host_id=host_id,
                )
            )
            raise CleanupFailedGroup.from_failures(failures) from exc
        self._cleanup_local_host_state(host_id)
        if failures:
            raise CleanupFailedGroup.from_failures(failures)
        return

    def _resolve_host_db_id(
        self,
        host: HostInterface | HostId,
        host_id: HostId,
    ) -> str | None:
        """Find the connector row id for a host, or None when the connector does not know it.

        A stopped (or stopping/starting) host holds its lease without a lease
        entry -- those cover running hosts only -- so the full-lifecycle
        listing is consulted too.
        """
        if isinstance(host, ImbueCloudHost) and host.lease_db_id is not None:
            return host.lease_db_id
        leased = self._find_leased(host_id)
        if leased is not None:
            return str(leased.host_db_id)
        lifecycle_entry = self._find_workspace(host_id)
        return str(lifecycle_entry.host_db_id) if lifecycle_entry is not None else None

    def _cleanup_local_host_state(self, host_id: HostId) -> None:
        host_state_dir = self._host_state_dir(host_id)
        if host_state_dir.exists():
            try:
                _rm_tree(host_state_dir)
            except OSError as exc:
                logger.warning("Failed to remove host state dir {}: {}", host_state_dir, exc)
        self.reset_caches()
        self._evict_cached_host(host_id)

    def _find_leased(self, host_id: HostId) -> LeasedHostInfo | None:
        return _find_lease_for_host(self._list_leased_hosts_cached(), host_id)

    def on_connection_error(self, host_id: HostId) -> None:
        """A connection error doesn't change connector-side lease state; just clear our cache and the host's session."""
        self.reset_caches()
        self._drop_outer_listing_session(host_id)

    def outer_host_id_for(self, host_id: HostId) -> str | None:
        """Stable id for the outer (leased VPS) of host_id, keyed by VPS IP."""
        leased = self._find_leased(host_id)
        if leased is None:
            raise HostNotFoundError(self.name, host_id)
        return f"outer:{self.name}:{leased.vps_address}"

    def get_container_loopback_ssh_port(self, host_id: HostId) -> int | None:
        # The container is always published inside the VPS/VM on the fixed
        # ``config.container_ssh_port``; an external client reaches it at the
        # lease's ``container_ssh_port`` (equal for an OVH VPS, but a distinct
        # box-forwarded port for a slice). A service running *on the outer host*
        # that still has to reverse-tunnel into the container (the VPS-resident
        # latchkey gateway, for a container that predates its docker-bridge
        # route) must do so on the fixed publish port, not the external one.
        return self.config.container_ssh_port

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        """Open the outer host (the leased VPS itself, root@vps_address:ssh_port), closing it on exit."""
        leased = self._find_leased(host_id)
        if leased is None:
            raise HostNotFoundError(self.name, host_id)
        outer = self._build_outer_host_for_lease(leased)
        try:
            yield outer
        finally:
            outer.disconnect()

    def _build_outer_host_for_lease(self, leased: LeasedHostInfo) -> OuterHostInterface:
        """The outer host of a lease (root@vps_address:ssh_port), connected on first use.

        Uses the per-host SSH key already on disk (the lease step authorized
        this key on both the container's sshd and the VPS root account). The
        outer sshd port is ``lease.ssh_port`` -- ``22`` for an OVH VPS, and
        the box-forwarded VM-root port for a slice (``:22`` on a slice's
        ``vps_address`` is the bare-metal box's own sshd, not the VM).
        """
        host_id = HostId(leased.host_id)
        private_key_path, _ = self._host_keypair_paths(host_id)
        if not private_key_path.exists():
            raise HostNotFoundError(self.name, host_id)

        # An adopted host reached at endpoints its pins have not caught up
        # with (a restore driven elsewhere) has them moved here, so callers
        # that open the outer without a discovery pass first still verify it.
        self._ensure_outer_host_key_known(leased)
        known_hosts_path = self._host_known_hosts_path(host_id)
        known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        if not known_hosts_path.exists():
            known_hosts_path.touch()

        pyinfra_host = create_pyinfra_host(
            hostname=leased.vps_address,
            port=leased.ssh_port,
            private_key_path=private_key_path,
            known_hosts_path=known_hosts_path,
            ssh_user="root",
        )
        return OuterHost(
            id=host_id,
            connector=PyinfraConnector(pyinfra_host),
            mngr_ctx=self.mngr_ctx,
        )

    # Kept outer-SSH sessions for discovery listings

    @contextmanager
    def _outer_listing_session_for(self, lease: LeasedHostInfo) -> Generator[OuterHostInterface, None, None]:
        """The lease's kept outer session, for one listing; a session whose listing fails is dropped.

        A session is built on the lease's first listing and reused by every later
        one, so a listing costs one exec on an established connection. A lease
        whose endpoint moved since (a restore onto another box) gets a fresh
        session. Any ``MngrError`` the listing raises -- a connection or
        authentication failure -- disconnects and drops the session, so the next
        listing dials afresh instead of retrying a connection known to be bad.
        """
        host_id = HostId(lease.host_id)
        moved_session: _OuterListingSession | None = None
        try:
            with self._outer_listing_sessions_lock:
                session = self._outer_listing_session_by_host_id.get(host_id)
                if session is not None and not session.is_for_lease(lease):
                    moved_session = self._outer_listing_session_by_host_id.pop(host_id)
                    session = None
                if session is None:
                    session = _OuterListingSession(
                        outer=self._build_outer_host_for_lease(lease),
                        vps_address=lease.vps_address,
                        ssh_port=lease.ssh_port,
                    )
                    self._outer_listing_session_by_host_id[host_id] = session
        finally:
            # Torn down outside the lock: an SSH teardown can block, and holding the lock
            # through it would stall every other host's listing at its session lookup.
            # Also when the replacement could not be built: the popped session is
            # referenced from nowhere else, so this is its one chance to close.
            if moved_session is not None:
                moved_session.outer.disconnect()
        try:
            with session.listing() as outer:
                yield outer
        except MngrError:
            self._drop_outer_listing_session(host_id)
            raise

    def _drop_outer_listing_session(self, host_id: HostId) -> None:
        with self._outer_listing_sessions_lock:
            session = self._outer_listing_session_by_host_id.pop(host_id, None)
        if session is not None:
            session.outer.disconnect()

    def _drop_outer_listing_sessions_except(self, leased_host_ids: Iterable[HostId]) -> None:
        """Disconnect the sessions of hosts that are no longer leased."""
        kept_host_ids = set(leased_host_ids)
        with self._outer_listing_sessions_lock:
            dropped_host_ids = [
                host_id for host_id in self._outer_listing_session_by_host_id if host_id not in kept_host_ids
            ]
        for host_id in dropped_host_ids:
            self._drop_outer_listing_session(host_id)

    def close(self) -> None:
        self._drop_outer_listing_sessions_except(())

    # Snapshots / volumes / tags / rename: not supported

    def create_snapshot(
        self,
        host: HostInterface | HostId,
        name: SnapshotName | None = None,
    ) -> SnapshotId:
        raise SnapshotsNotSupportedError(self.name)

    def list_snapshots(
        self,
        host: HostInterface | HostId,
    ) -> list[SnapshotInfo]:
        return []

    def delete_snapshot(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId,
    ) -> None:
        raise SnapshotsNotSupportedError(self.name)

    def list_volumes(self) -> list[VolumeInfo]:
        return []

    def delete_volume(self, volume_id: VolumeId) -> None:
        raise NotImplementedError("imbue_cloud does not support volumes")

    def get_host_tags(
        self,
        host: HostInterface | HostId,
    ) -> dict[str, str]:
        return {}

    def set_host_tags(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        raise NotImplementedError("imbue_cloud does not support mutable host tags")

    def add_tags_to_host(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        raise NotImplementedError("imbue_cloud does not support mutable host tags")

    def remove_tags_from_host(
        self,
        host: HostInterface | HostId,
        keys: Sequence[str],
    ) -> None:
        raise NotImplementedError("imbue_cloud does not support mutable host tags")

    def rename_host(
        self,
        host: HostInterface | HostId,
        name: HostName,
    ) -> Host:
        """Rename a leased host by updating its mutable ``host_name`` in the connector.

        The lease's ``host_db_id`` remains the durable identity; only the
        friendly name changes. The connector owns the name, so this works
        whether or not the leased container is currently running.
        """
        host_id = host.id if isinstance(host, HostInterface) else host
        lease = self._find_leased(host_id)
        if lease is None:
            raise HostNotFoundError(self.name, host_id)

        account = self._require_account()
        token = self._get_access_token(account)
        self.client.rename_host(token, str(lease.host_db_id), str(name))

        # The connector DB is authoritative for discovery (host_name comes from
        # the lease listing), so drop the cache and build the host from the
        # locally-updated lease to avoid an extra round-trip.
        updated_lease = lease.model_copy_update(to_update(lease.field_ref().host_name, str(name)))
        self.reset_caches()
        return self._build_host_object(updated_lease, is_freshly_leased_by_this_process=False)

    # pyinfra connector lookup

    def get_connector(
        self,
        host: HostInterface | HostId,
    ) -> Any:
        # Build the online host object directly from the lease rather than via
        # get_host: the connector is needed regardless of the container's
        # running state, and get_host now returns an OfflineHost (which has no
        # connector) for a stopped container.
        host_id = host.id if isinstance(host, HostInterface) else host
        leased = self._find_leased(host_id)
        if leased is None:
            raise HostNotFoundError(self.name, host_id)
        return self._build_host_object(leased, is_freshly_leased_by_this_process=False).connector.host


def _rm_tree(path: Path) -> None:
    """Recursively delete a path, raising the first OSError encountered."""
    if path.is_file() or path.is_symlink():
        path.unlink()
        return
    for child in path.iterdir():
        _rm_tree(child)
    path.rmdir()
