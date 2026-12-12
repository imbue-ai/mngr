"""Agent-lifecycle callbacks that wire the shared gateway into each agent.

Exposes two callables:

* :class:`LatchkeyDiscoveryHandler` -- on every agent discovery, ensures
  the shared desktop ``latchkey gateway`` subprocess is up and exposes exactly
  one gateway at the agent's fixed ``LATCHKEY_GATEWAY`` URL, on
  ``AGENT_SIDE_LATCHKEY_PORT``. A local agent receives the desktop gateway,
  reverse-tunneled onto its own loopback, and beside it, on
  ``AGENT_SIDE_SIGNED_LISTENER_PORT``, the signed listener of the doorway that
  gateway is, where this process was told of one. A remote agent receives the VPS
  gateway, which its container reaches over the docker bridge as
  ``host.docker.internal`` (see :mod:`imbue.mngr_latchkey.remote.provisioning`
  for the container that predates that mapping), while a desktop-to-VPS tunnel
  of this computer's own, announced to the machine on every cycle together with
  the port it was assigned, lets that gateway's forwarding extension reach
  the endpoints Imbue Studio owns on this desktop (and, over their own tunnels,
  on the user's other desktops). An agent whose gateway location cannot
  be resolved yet receives *neither*: guessing the desktop gateway would
  half-work while exposing it to an agent that is not entitled to it (see
  ``_warn_unresolved_gateway_route``).
* :class:`LatchkeyDestructionHandler` -- on every agent destruction,
  tears down the reverse tunnel that belongs to that agent so the
  manager's health-check loop doesn't keep spinning paramiko transports
  against an SSH host that no longer exists.

Tunnel setup is dispatched onto a worker thread via the supplied
``ConcurrencyGroup`` so the discovery-stream reader thread is never
blocked on slow SSH I/O. Concurrent fires for the same agent are
coalesced via ``_pending_remote_agents``: the underlying
``setup_reverse_tunnel`` is already idempotent on
``(host:port, local_port)``, so a duplicate fire would do no harm,
but coalescing avoids spinning up a redundant worker just to find an
existing tunnel and exit.
"""

import errno
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from typing import Final
from typing import assert_never

import paramiko
from loguru import logger
from paramiko.ssh_exception import NoValidConnectionsError
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroupState
from imbue.concurrency_group.concurrency_group import InvalidConcurrencyGroupStateError
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.pure import pure
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.imbue_common.suspension import was_suspended_since
from imbue.mngr.api.providers import close_provider_instances_for_context
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.config.loader import load_config
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import LocalFileDescriptorsExhaustedError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderNotAuthorizedError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.hosts.outer_host import is_ssh_auth_timeout
from imbue.mngr.hosts.outer_host import is_transient_ssh_error
from imbue.mngr.hosts.outer_host import is_unreachable_peer_connect_error
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.registry import resolve_backend_name
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.ssh_tunnel import SSHTunnelError
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.ssh_tunnel import SSHTunnelPhase
from imbue.mngr_latchkey.core import AGENT_SIDE_LATCHKEY_PORT
from imbue.mngr_latchkey.core import AGENT_SIDE_SIGNED_LISTENER_PORT
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.devices import DeviceRecord
from imbue.mngr_latchkey.doorway_source import DEFAULT_DOORWAY_SOURCE
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.doorway_source import doorway_repository_word
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.remote._machine import announce_device
from imbue.mngr_latchkey.remote._mirror import forget_machine_recorded_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import forget_machine_recorded_as_newer
from imbue.mngr_latchkey.remote._mirror import record_machine_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import record_machine_pass_as_finished
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_owner import DEVICES_ANNOUNCE_OPERATION
from imbue.mngr_latchkey.remote.doorway_owner import announce_device_by_operation
from imbue.mngr_latchkey.remote.doorway_package import DoorwayMachinePackage
from imbue.mngr_latchkey.remote.doorway_package import describe_local_packages
from imbue.mngr_latchkey.remote.doorway_package import doorway_package_for_source
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayOperationNotServedError
from imbue.mngr_latchkey.remote.errors import DoorwayRepositoryNotReadError
from imbue.mngr_latchkey.remote.errors import MachineHasNoDoorwayError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.provisioning import DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.provisioning import MachinePassOutcome
from imbue.mngr_latchkey.remote.provisioning import provision_remote_gateway
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import permissions_path_for_host

# How many consecutive discovery cycles a wiring step may fail with transient errors
# before the streak is reported as an error. Every cycle (30s by default) is one attempt,
# so this is about five minutes of a host that reports as running yet cannot be reached:
# long enough that a blip never reports, short enough that a real misconfiguration (a
# rotated key, a firewall) is not hidden by the retry.
TRANSIENT_FAILURE_REPORT_THRESHOLD: Final[int] = 10

# The least time between two announcements of this computer to one host's
# machine. Every agent on a host runs its own setup each discovery cycle (30s),
# and one announcement per cycle per machine is what keeps its record fresh.
_DEVICE_ANNOUNCEMENT_MIN_INTERVAL_SECONDS: Final[float] = 20.0


class _ContainerEndpoint(FrozenModel):
    """The address discovery reports for a workspace's container sshd: its host and port."""

    host: str = Field(description="Hostname or address the container's sshd is reached at")
    port: int = Field(description="Port the container's sshd is reached on")

    @classmethod
    def from_ssh_info(cls, ssh_info: RemoteSSHInfo) -> "_ContainerEndpoint":
        return cls(host=ssh_info.host, port=ssh_info.port)


class _RouteStanding(UpperCaseStrEnum):
    """How far a cached gateway route can be trusted after failures to reach its outer endpoint.

    - ``FRESH``: resolved, and reused every cycle.
    - ``STALE``: a failure to reach the outer endpoint cast doubt on it. It is not
      reused (the next cycle re-resolves it) but stays cached, so its endpoints
      still identify a move of the host and the tunnel to its outer endpoint.
    - ``REFRESHED_AFTER_FAILURE``: it replaced a stale route, on a provider listing
      refreshed after the failure, and no tunnel to its outer endpoint has
      succeeded since. It is reused, and further failures neither mark it stale
      nor refresh the listing again: the provider has already re-read these
      coordinates, and a move of the host reaches discovery as a changed
      container endpoint.
    """

    FRESH = auto()
    STALE = auto()
    REFRESHED_AFTER_FAILURE = auto()


class _GatewayRoute(FrozenModel):
    """Successfully-resolved gateway route for one host."""

    outer_ssh_info: RemoteSSHInfo | None = Field(
        description="Remote outer-host SSH endpoint, or None when the workspace uses the desktop gateway directly"
    )
    container_endpoint: _ContainerEndpoint = Field(
        description=(
            "The container endpoint discovery reported when this route was resolved. A later cycle reporting "
            "a different endpoint means the workspace was restored onto new coordinates and the route is stale."
        )
    )
    standing: _RouteStanding = Field(
        default=_RouteStanding.FRESH,
        description="How far the route can be trusted after failures to reach its outer endpoint",
    )


class _RemoteWiringStep(UpperCaseStrEnum):
    """One of the per-host SSH steps discovery re-runs every cycle until it succeeds."""

    DESKTOP_GATEWAY_TUNNEL = auto()
    SIGNED_LISTENER_TUNNEL = auto()
    DESKTOP_TO_VPS_TUNNEL = auto()
    VPS_GATEWAY_PROVISIONING = auto()
    DEVICE_ANNOUNCEMENT = auto()


class _TransientFailureStreakKey(FrozenModel):
    """Identifies which host's wiring step a run of consecutive transient failures belongs to."""

    host_id: HostId = Field(description="Host whose wiring step keeps failing")
    step: _RemoteWiringStep = Field(description="The wiring step that keeps failing")


class _TransientFailureStreak(FrozenModel):
    """A run of consecutive transient failures of one host's wiring step, and what is reported with it."""

    length: PositiveInt = Field(description="How many discovery cycles in a row the step has failed")
    started_at: datetime = Field(description="When the streak's first failure happened")
    started_clocks: ClockReading = Field(
        description="Both clocks at the streak's first failure, to tell whether this machine slept during the streak"
    )
    first_ssh_info: RemoteSSHInfo | None = Field(
        description="The SSH info the streak's first attempt used, or None for a step that is not given one"
    )
    changed_ssh_info_fields: frozenset[str] = Field(
        description="Names of the SSH info fields any later attempt in the streak saw differ from the first's"
    )


class _ObservedHostState(FrozenModel):
    """The state discovery last reported for a host, and since when this process has seen it in that state."""

    state: HostState | None = Field(description="The last reported state; None when discovery did not report one")
    since: datetime = Field(description="When this process first saw the host in this state")
    is_after_change: bool = Field(
        description="Whether ``since`` is a change from an earlier state, rather than the first report of the host"
    )
    provider_name: str = Field(description="The provider instance discovery last attributed the host to")


@pure
def _changed_ssh_info_fields(first: RemoteSSHInfo | None, current: RemoteSSHInfo | None) -> frozenset[str]:
    """Names of the fields that differ between two SSH infos (none when either is absent)."""
    if first is None or current is None:
        return frozenset()
    first_fields = first.model_dump()
    current_fields = current.model_dump()
    return frozenset(name for name, value in first_fields.items() if current_fields[name] != value)


@pure
def _advance_transient_failure_streak(
    previous: _TransientFailureStreak | None, ssh_info: RemoteSSHInfo | None, now: ClockReading
) -> _TransientFailureStreak:
    """The streak after one more transient failure, made with ``ssh_info``: a new one when there was none."""
    if previous is None:
        return _TransientFailureStreak(
            length=PositiveInt(1),
            started_at=datetime.fromtimestamp(now.wall_seconds, timezone.utc),
            started_clocks=now,
            first_ssh_info=ssh_info,
            changed_ssh_info_fields=frozenset(),
        )
    return previous.model_copy_update(
        to_update(previous.field_ref().length, PositiveInt(previous.length + 1)),
        to_update(
            previous.field_ref().changed_ssh_info_fields,
            previous.changed_ssh_info_fields | _changed_ssh_info_fields(previous.first_ssh_info, ssh_info),
        ),
    )


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    """Yield the error and every error it was explicitly raised from, outermost first."""
    yield error
    if error.__cause__ is not None:
        yield from _exception_chain(error.__cause__)


@pure
def _describe_connect_errors(error: BaseException) -> str:
    """The per-address socket errors behind a refused or unreachable connect, by errno name.

    Paramiko folds ``ECONNREFUSED`` and ``EHOSTUNREACH`` into one
    ``NoValidConnectionsError`` whose own errno is ``None`` (it prints as
    ``[Errno None]``), keeping each address's original error in ``errors``.
    Which of the two it was says whether anything is listening on the
    endpoint's interface at all: a refusal is an absent listener on a reachable
    address, an unreachable host is a network that does not lead there.
    """
    for link in _exception_chain(error):
        if isinstance(link, NoValidConnectionsError):
            return ", ".join(
                f"{address[0]}:{address[1]} {_errno_name(socket_error)}"
                for address, socket_error in sorted(link.errors.items(), key=lambda item: str(item[0]))
            )
    return "n/a (not a refused or unreachable connect)"


@pure
def _errno_name(error: BaseException) -> str:
    """The symbolic errno of a socket error (``ECONNREFUSED``), or its type name when it carries none."""
    error_number = error.errno if isinstance(error, OSError) else None
    if error_number is None:
        return type(error).__name__
    return errno.errorcode.get(error_number, str(error_number))


@pure
def is_transient_remote_wiring_error(error: BaseException) -> bool:
    """Whether a wiring-step failure is one the next discovery cycle is expected to clear on its own.

    True for the transient SSH shapes ``is_transient_ssh_error`` names (a
    reset or closed socket, a dead transport, a paramiko exception, a read
    timeout) anywhere in the error's cause chain, since the outer host and the
    provisioning code both wrap them before they get here; for a connect that
    never reached the host at all (:func:`is_unreachable_peer_connect_error`),
    which is a host that is booting, restarting or momentarily off this
    machine's network; for a ``HostConnectionError``, which is what those
    become after the outer host's own retries give up; for a tunnel failure
    the tunnel layer attributes to the host rather than to this device; for a
    ``ProviderUnavailableError``, which is the provider failing to reach its own
    backend while opening the outer host, before any SSH (this computer's
    network or DNS dropping out, or the backend briefly down) -- the failure the
    provider marks as one to retry rather than act on; and for
    a ``HostAuthenticationError`` only when sshd never answered authentication
    in time (:func:`is_ssh_auth_timeout`), which is a slow host rather than a
    rejected key; and for a ``DoorwayRepositoryNotReadError``, which is a
    machine that could not read the apt repository it installs the doorway
    from: the repository's outage, or one that is yet to be published.
    Everything else -- trust material missing on this device,
    provider credentials missing or refused (``ProviderNotAuthorizedError``), a
    rejected key, a malformed file, this process running out of file
    descriptors -- is a failure no amount of retrying fixes, and is reported at
    once.
    """
    for link in _exception_chain(error):
        if isinstance(link, LocalFileDescriptorsExhaustedError):
            return False
        if isinstance(link, HostAuthenticationError):
            return is_ssh_auth_timeout(link)
        if isinstance(link, HostConnectionError):
            return True
        if isinstance(link, ProviderNotAuthorizedError):
            return False
        if isinstance(link, ProviderUnavailableError):
            return True
        if isinstance(link, DoorwayRepositoryNotReadError):
            return True
        if isinstance(link, SSHTunnelError):
            return link.phase is SSHTunnelPhase.HOST_CONNECT
        if is_transient_ssh_error(link):
            return True
        if isinstance(link, OSError) and is_unreachable_peer_connect_error(link):
            return True
    return False


@pure
def _describe_ssh_info_changes(streak: _TransientFailureStreak) -> str:
    """Which SSH info fields changed during a streak, by name only (the values can be addresses)."""
    if streak.first_ssh_info is None:
        return "n/a (this step is not given SSH info)"
    if not streak.changed_ssh_info_fields:
        return "no"
    return "yes ({})".format(", ".join(sorted(streak.changed_ssh_info_fields)))


@pure
def _describe_observed_host_state(observed: _ObservedHostState | None) -> str:
    """Since when this process has seen the host in its current state, for a failure streak's report."""
    if observed is None:
        return "host state never reported to this process"
    state_name = "unknown" if observed.state is None else observed.state.value
    origin = "a change this process saw" if observed.is_after_change else "the first report this process saw"
    return f"host state {state_name} since {observed.since.isoformat()} ({origin})"


@pure
def _describe_provider(observed: _ObservedHostState | None, mngr_ctx: MngrContext) -> str:
    """The provider instance and backend a host belongs to, for a failure streak's report."""
    if observed is None:
        return "provider never reported to this process"
    backend = resolve_backend_name(ProviderInstanceName(observed.provider_name), mngr_ctx)
    return f"provider {observed.provider_name} (backend {backend})"


@pure
def _is_local_tunnel_setup_failure(error: BaseException) -> bool:
    """Whether a tunnel failure was raised against this device's own end (``SSHTunnelPhase.LOCAL_SETUP``).

    Such a failure says nothing about where the host is; every other shape is at
    least possibly evidence that the host is no longer where we think.
    """
    return isinstance(error, SSHTunnelError) and error.phase is SSHTunnelPhase.LOCAL_SETUP


def _is_exiting(concurrency_group: ConcurrencyGroup) -> bool:
    """Whether the group is tearing down, so a refused strand is a shutdown race rather than a fault."""
    return concurrency_group.state in (ConcurrencyGroupState.EXITING, ConcurrencyGroupState.EXITED)


class LatchkeyDiscoveryHandler(MutableModel):
    """Discovery callback that ensures the shared Latchkey gateway is running and tunnels it in.

    Intended to be registered via ``MngrStreamManager.add_on_agent_discovered_callback``.

    For every discovered agent, ensures the shared ``latchkey gateway``
    subprocess is running on the desktop host. A desktop-gateway agent that
    reaches the desktop via SSH (containers, VMs) also gets a reverse tunnel
    that exposes the host-side gateway on the agent's own
    ``127.0.0.1:AGENT_SIDE_LATCHKEY_PORT``. A VPS-gateway agent instead has
    the VPS-resident gateway provisioned on its outer host, where its
    container reaches it over the docker bridge (see the module docstring).
    Agents discovered without SSH info (e.g. local-provider agents in tests,
    or any discovery that arrives before the host SSH event) skip the
    reverse-tunnel step and are expected to reach the gateway via whatever
    direct route already exists.

    An agent whose host discovery reports as not-running (stopped, paused,
    crashed, ...) instead has its reverse tunnel torn down and skips gateway
    provisioning, since its container sshd and docker target are gone until it
    restarts; the shared desktop gateway is still ensured up (it is shared
    across all agents). A ``None`` host state is treated as unknown and stays
    on the normal path.

    A host whose machine runs software of a newer generation than this build's
    is left alone: a pass or an announcement that meets one records the machine
    as newer for the desktop app to read, and nothing more is sent to it until
    the host stops, moves, or this process restarts (see
    ``_leave_newer_machine_alone``).

    ``UNAUTHENTICATED`` is handled separately: the host is up and its container
    is probably serving the workspace fine, but the outer sshd rejected our key,
    so provisioning has no usable door. That is also skipped, but with a warning
    (once per host) -- otherwise the only symptom is every latchkey call from
    that host's agents failing while the workspace looks perfectly healthy.
    """

    latchkey: Latchkey = Field(description="Latchkey wrapper that owns the shared gateway subprocess")
    tunnel_manager: SSHTunnelManager = Field(
        description="SSH tunnel manager used to reverse-forward the host-side gateway into remote agents"
    )
    concurrency_group: ConcurrencyGroup = Field(description="CG used to dispatch off-thread tunnel setups")
    mngr_ctx: MngrContext = Field(
        description="Mngr context used to open an agent's outer host (VPS) for the VPS-resident gateway path"
    )
    device: DesktopDeviceIdentity = Field(
        description="Who this computer is to the machines it connects to: what it announces itself as on each"
    )
    doorway_package_directory: Path | None = Field(
        default=None,
        description=(
            "Where the doorway's installer for a machine is, which a machine that runs the doorway is installed "
            "with, and any package this build holds, which such a machine is given only where ``doorway_source`` "
            "follows the dev repository. ``None`` leaves such a machine alone, as a machine of a newer "
            "generation is left."
        ),
    )
    doorway_source: DoorwaySource = Field(
        default=DEFAULT_DOORWAY_SOURCE,
        description=(
            "The apt repository and the channel a machine that runs the doorway takes it from, where it is "
            "given no package. The repository also says whether the directory's packages are given to a "
            "machine: they are development builds, which a machine that follows the release repository "
            "never runs."
        ),
    )
    signed_listener_port: int | None = Field(
        default=None,
        description=(
            "The loopback port of the signed listener of the doorway that is this computer's gateway. An agent "
            "that reaches that gateway through a reverse tunnel gets a second one to it, on "
            "``AGENT_SIDE_SIGNED_LISTENER_PORT`` of its own loopback. ``None`` sets up no such tunnel."
        ),
    )

    _is_local_package_notice_logged: bool = PrivateAttr(default=False)
    _local_package_notice_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _pending_remote_agents: set[str] = PrivateAttr(default_factory=set)
    _pending_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # host_ids with a provisioning pass currently in flight, so multiple agents
    # sharing one outer host coalesce onto a single (host-scoped) provisioning
    # run instead of racing concurrent passes against the same VPS/container.
    # Guarded by ``_remote_hosts_lock``, held only for the brief check-and-set
    # (never across the provisioning I/O).
    _provisioning_hosts: set[str] = PrivateAttr(default_factory=set)
    # host_ids whose VPS-resident gateway has been provisioned successfully this
    # supervisor lifetime. Provisioning is expensive (multiple SSH round-trips)
    # and the discovery stream re-emits the full agent set on every cycle, so we
    # skip re-provisioning an already-provisioned host rather than re-running it
    # every cycle. The desktop reads and edits a machine's credentials and
    # policy on demand, so nothing else here depends on the record; a supervisor
    # restart clears this and re-provisions, as does the host stopping or moving
    # to new coordinates. A failed pass is *not* recorded here, so it retries on
    # the next cycle.
    _provisioned_hosts: set[str] = PrivateAttr(default_factory=set)
    # host_ids whose machine a pass or an announcement found running software
    # of a newer generation than this build's. No pass and no announcement is
    # sent to one; the host stopping or moving to new coordinates drops it from
    # here, so one pass looks again. Guarded by ``_remote_hosts_lock``.
    _newer_machine_hosts: set[str] = PrivateAttr(default_factory=set)
    # host_ids whose machine a pass refused to move to the doorway, so the
    # refusal is said once per host rather than on every pass. Guarded by
    # ``_remote_hosts_lock``.
    _gateway_keeping_hosts: set[str] = PrivateAttr(default_factory=set)
    _remote_hosts_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Successful route resolutions are reused on every discovery cycle for as
    # long as discovery keeps reporting the container endpoint they were
    # resolved for (see ``_forget_route_if_host_moved``); a failure to reach their
    # outer endpoint re-resolves them once per failure episode (see
    # ``_mark_gateway_route_stale``). Failures to resolve are
    # deliberately absent so the next cycle retries once a late lease/provider
    # record becomes visible.
    _gateway_route_by_host_id: dict[str, _GatewayRoute] = PrivateAttr(default_factory=dict)
    # One lock per host, held while its route is resolved, marked stale or
    # retired by a move, so the agents of a host (each set up on a thread of its
    # own) share one resolution and one listing refresh. Guarded by
    # ``_remote_hosts_lock``.
    _route_resolution_lock_by_host_id: dict[str, threading.Lock] = PrivateAttr(default_factory=dict)
    # host_ids already warned about an unresolvable gateway route, so the warning
    # is emitted once per host rather than on every discovery cycle.
    _unresolved_route_hosts: set[str] = PrivateAttr(default_factory=set)
    # Same, for hosts whose outer sshd rejected this machine's key.
    _unauthenticated_hosts: set[str] = PrivateAttr(default_factory=set)
    # The run of discovery cycles in a row each host's wiring step has failed with a
    # transient error. A success deletes the entry. Guarded by
    # ``_remote_hosts_lock``.
    _transient_failure_streak_by_key: dict[_TransientFailureStreakKey, _TransientFailureStreak] = PrivateAttr(
        default_factory=dict
    )
    # When each host's wiring step last succeeded, reported with a failure that
    # retrying cannot fix so a one-off refusal between successes can be told from
    # a persistent one. Guarded by ``_remote_hosts_lock``.
    _last_success_at_by_key: dict[_TransientFailureStreakKey, datetime] = PrivateAttr(default_factory=dict)
    # The state discovery last reported for each host, reported with a failure
    # streak so a streak that began right after a restart can be told from one on
    # a long-running host. Guarded by ``_remote_hosts_lock``.
    _observed_host_state_by_host_id: dict[str, _ObservedHostState] = PrivateAttr(default_factory=dict)
    # When (``time.monotonic``) this computer last announced itself to each
    # host's machine, so the several agents of one host cost one announcement
    # per cycle between them; and the hosts with an announcement in flight, so
    # two of them never run one at once. Both guarded by ``_remote_hosts_lock``.
    _last_announcement_at_by_host_id: dict[str, float] = PrivateAttr(default_factory=dict)
    _announcing_hosts: set[str] = PrivateAttr(default_factory=set)
    # The desktop-target JWT each announcement carries, minted once per host:
    # it names the host's permissions file on this computer, which does not
    # move, and minting one is a latchkey CLI run.
    _permissions_override_by_host_id: dict[str, str] = PrivateAttr(default_factory=dict)

    def __call__(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo | None,
        provider_name: str,
        host_state: HostState | None,
    ) -> None:
        self._observe_host_state(host_id, host_state, provider_name)

        try:
            host_side_port = self.latchkey.start_gateway(self.concurrency_group)
        except LatchkeyError as e:
            logger.opt(exception=e).error("Failed to start shared Latchkey gateway for agent {}: {}", agent_id, e)
            return

        # UNAUTHENTICATED is not "the machine is down" -- the host is reachable
        # and its container is very likely serving the workspace normally; what
        # failed is our key on the *outer* sshd, which is the only door
        # provisioning can use. So the skip below is right, but it must not be
        # silent: nothing else reports it, and the user just sees every latchkey
        # call from their agents fail with connection-refused while the
        # workspace itself looks healthy.
        if host_state is HostState.UNAUTHENTICATED:
            self._warn_unauthenticated_host(host_id)
            self._tear_down_stopped_agent(agent_id, host_id)
            return

        # A host that discovery reports as explicitly not-running (stopped,
        # paused, crashed, ...) has no live container sshd or docker daemon
        # target to act on, so tear down any reverse tunnel we opened while it
        # was running and skip both the desktop-gateway tunnel and the
        # VPS-resident gateway provisioning (whose ``docker exec`` would fail
        # against a stopped container). A ``None`` state is "unknown / not
        # applicable" (e.g. the local provider, or a discovery event that
        # arrives before the host snapshot), so it stays on the normal path.
        # When the host returns to RUNNING, discovery re-fires and everything
        # is re-established.
        if host_state is not None and host_state is not HostState.RUNNING:
            self._tear_down_stopped_agent(agent_id, host_id)
            return

        if host_state is HostState.RUNNING:
            # Outer auth demonstrably works again (for imbue_cloud, RUNNING is
            # only reachable by running the listing script over outer SSH), so
            # the next rejection is a new episode and warns afresh rather than
            # being deduplicated against the last one.
            with self._remote_hosts_lock:
                self._unauthenticated_hosts.discard(str(host_id))

        if ssh_info is None:
            # No SSH info for this agent (e.g. local-provider agent in tests,
            # or a discovery event that fired before the host SSH event); we
            # cannot set up a reverse tunnel, so just ensure the gateway is up
            # and let the agent reach it via whatever direct route exists.
            return

        instance_key_str = str(AgentInstanceKey.build(agent_id, host_id))
        with self._pending_lock:
            if instance_key_str in self._pending_remote_agents:
                # Latchkey tunnel setup already in flight; skipping duplicate fire.
                return
            self._pending_remote_agents.add(instance_key_str)
        try:
            start_mngr_thread(
                concurrency_group=self.concurrency_group,
                target=self._run_remote_setup,
                args=(agent_id, host_id, ssh_info, provider_name, host_side_port),
                name=f"latchkey-discovery-setup-{instance_key_str}",
                is_checked=False,
            )
        except (ConcurrencyExceptionGroup, InvalidConcurrencyGroupStateError, RuntimeError):
            # Roll back the pending flag so a later fire (after the CG
            # is healthy again) isn't permanently coalesced away.
            with self._pending_lock:
                self._pending_remote_agents.discard(instance_key_str)
            raise

    def _observe_host_state(self, host_id: HostId, host_state: HostState | None, provider_name: str) -> None:
        """Remember the state discovery reported for a host, when it last changed, and the host's provider."""
        with self._remote_hosts_lock:
            observed = self._observed_host_state_by_host_id.get(str(host_id))
            if observed is None or observed.state is not host_state:
                self._observed_host_state_by_host_id[str(host_id)] = _ObservedHostState(
                    state=host_state,
                    since=datetime.now(timezone.utc),
                    is_after_change=observed is not None,
                    provider_name=provider_name,
                )
            else:
                self._observed_host_state_by_host_id[str(host_id)] = observed.model_copy_update(
                    to_update(observed.field_ref().provider_name, provider_name)
                )

    def _run_remote_setup(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        host_side_port: int,
    ) -> None:
        """Worker-thread entry point that chooses and wires one workspace gateway."""
        instance_key = AgentInstanceKey.build(agent_id, host_id)
        is_pending_handed_off = False
        try:
            self._forget_route_if_host_moved(host_id, provider_name, ssh_info, host_side_port)
            route = self._resolve_gateway_route(host_id, provider_name, ssh_info)
            if route is None:
                # Unresolved (not cached, so the next cycle retries). We wire
                # *nothing*: an unresolved route means we do not know which
                # gateway this workspace belongs to, and guessing the desktop one
                # is not a safe guess -- see
                # ``_warn_unresolved_gateway_route`` for why.
                self._warn_unresolved_gateway_route(host_id, provider_name)
            elif route.outer_ssh_info is None:
                # Confirmed desktop workspace (the provider has no outer host,
                # or its outer is this very machine): the normal local path.
                self._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, host_side_port)
            else:
                self._remove_stale_desktop_to_container_tunnel(agent_id, host_id, ssh_info, host_side_port)
                device_port = self._setup_desktop_gateway_reachability_on_vps(
                    agent_id,
                    host_id,
                    route.outer_ssh_info,
                    host_side_port,
                    provider_name,
                )
                is_pending_handed_off = self._maybe_dispatch_remote_gateway_provisioning(
                    agent_id, host_id, ssh_info, provider_name, device_port
                )
                # A provisioning pass announces this computer itself, once the
                # machine has the command; afterwards every cycle refreshes the
                # record, which is what keeps this computer on the machine's
                # list of connected desktops.
                if not is_pending_handed_off and device_port is not None and self._is_provisioned(host_id):
                    self._announce_device_if_due(host_id, provider_name, device_port)
        finally:
            # The provisioning thread owns clearing the pending flag once the
            # heavy work finishes; otherwise (local agents, or provisioning was
            # not dispatched) clear it here.
            if not is_pending_handed_off:
                with self._pending_lock:
                    self._pending_remote_agents.discard(str(instance_key))

    def _remove_stale_desktop_to_container_tunnel(
        self, agent_id: AgentId, host_id: HostId, ssh_info: RemoteSSHInfo, host_side_port: int
    ) -> None:
        """Drop the desktop->container tunnel an earlier cycle may have opened for a VPS host.

        A cycle that wired this host to the desktop gateway (e.g. before
        a provider reload revealed its outer host) left a tunnel holding 1989
        in the container, serving a gateway the host is not entitled to
        (and, for a container that predates the outer-host mapping, squatting
        the port the VPS->container tunnel must bind). Removal is
        keyed by the container endpoint rather than the agent tag: the
        desktop->VPS tunnel set up right after this carries the same agent tag,
        so an agent-keyed removal tore it down and re-dialed it on every
        discovery cycle. In the steady state (no stale tunnel) this is a no-op.
        The tunnel to the signed listener that cycle opened beside it goes too.
        """
        if self._remove_desktop_gateway_tunnels(ssh_info, host_side_port):
            logger.debug(
                "Removed a stale desktop->container latchkey tunnel for agent {} on host {}",
                agent_id,
                host_id,
            )

    def _remove_desktop_gateway_tunnels(self, ssh_info: RemoteSSHInfo, host_side_port: int) -> bool:
        """Drop the reverse tunnels from a container's endpoint to this computer's gateway, and say whether any was there.

        They are removed by their exact keys: the one to the gateway itself,
        and the one to its signed listener when this computer has one.
        """
        is_any_removed = self.tunnel_manager.remove_reverse_tunnel(ssh_info, host_side_port)
        if self.signed_listener_port is not None:
            is_signed_listener_tunnel_removed = self.tunnel_manager.remove_reverse_tunnel(
                ssh_info, self.signed_listener_port
            )
            is_any_removed = is_any_removed or is_signed_listener_tunnel_removed
        return is_any_removed

    def _forget_route_if_host_moved(
        self, host_id: HostId, provider_name: str, ssh_info: RemoteSSHInfo, host_side_port: int
    ) -> None:
        """Drop the route, VPS tunnel and provisioned marker of a host whose container endpoint discovery now reports elsewhere.

        A workspace restored onto new coordinates by anyone other than this
        client -- an operator migration, a start from another device, a
        watchdog re-drive -- keeps its host id while its VM, address and ports
        all change. The ``ssh_info`` discovery hands over each cycle is derived
        from the connector's current coordinates, so it is the one signal that
        is already correct after such a move; the cached route, the provider's
        own lease listing, the desktop-to-VPS tunnel and the provisioned marker
        all still describe the old VM. The route is re-resolved on this same
        cycle by ``_resolve_gateway_route`` (against a refreshed listing), the
        tunnel to the old outer endpoint is removed by its exact key so the
        health-check loop stops re-dialing a dead address, and the provisioned
        marker is forgotten because the VM may have been recreated without
        what an earlier pass left on it, so one fresh idempotent provisioning
        pass is needed. That pass is also what looks again at a machine an
        earlier one found newer than this build manages.
        """
        host_id_str = str(host_id)
        current_endpoint = _ContainerEndpoint.from_ssh_info(ssh_info)
        with self._remote_hosts_lock:
            cached = self._gateway_route_by_host_id.get(host_id_str)
        if cached is None or cached.container_endpoint == current_endpoint:
            return
        with self._route_resolution_lock(host_id_str):
            with self._remote_hosts_lock:
                cached = self._gateway_route_by_host_id.get(host_id_str)
            if cached is None or cached.container_endpoint == current_endpoint:
                return
            self._refresh_provider_listing(host_id, provider_name)
            with self._remote_hosts_lock:
                # A tunnel that succeeded meanwhile may have replaced the route
                # with a copy of another standing, which still describes the old
                # endpoint; a provider reload may have dropped it.
                current = self._gateway_route_by_host_id.get(host_id_str)
                is_route_still_cached = current is not None and current.container_endpoint == cached.container_endpoint
                if is_route_still_cached:
                    del self._gateway_route_by_host_id[host_id_str]
                    self._provisioned_hosts.discard(host_id_str)
                    self._newer_machine_hosts.discard(host_id_str)
                    self._last_announcement_at_by_host_id.pop(host_id_str, None)
        if not is_route_still_cached:
            return
        logger.info(
            "Detected host {} moving from {}:{} to {}:{}; re-resolving its latchkey gateway route{}",
            host_id,
            cached.container_endpoint.host,
            cached.container_endpoint.port,
            current_endpoint.host,
            current_endpoint.port,
            "" if cached.outer_ssh_info is None else " and re-provisioning its VPS gateway",
        )
        # Only the gateway's tunnel is ever made to an outer endpoint: the signed listener's is made to a
        # container's alone.
        if cached.outer_ssh_info is not None and self.tunnel_manager.remove_reverse_tunnel(
            cached.outer_ssh_info, host_side_port
        ):
            logger.debug(
                "Removed the desktop->VPS latchkey tunnel to the previous outer endpoint {}:{} of host {}",
                cached.outer_ssh_info.host,
                cached.outer_ssh_info.port,
                host_id,
            )

    def _mark_gateway_route_stale(self, host_id: HostId, provider_name: str, outer_ssh_info: RemoteSSHInfo) -> None:
        """Mark a host's cached route stale so the next cycle re-resolves it, on a refreshed provider listing.

        The route stays cached rather than being deleted: it is the baseline
        ``_forget_route_if_host_moved`` compares against, and a move often
        announces itself as exactly this failure first (the old VM stops
        answering before discovery reports the new coordinates).

        A failure episode refreshes the listing once: a route re-resolved after
        it is not marked again until a tunnel through it succeeds. Every agent
        of a host tries the tunnel, so marking on each failure would re-list the
        provider's hosts once per agent per cycle. Only a failure to reach the
        route's own outer endpoint counts: a worker still dialing the endpoint
        of a route since replaced says nothing about the one now cached.
        """
        host_id_str = str(host_id)
        with self._route_resolution_lock(host_id_str):
            with self._remote_hosts_lock:
                cached = self._gateway_route_by_host_id.get(host_id_str)
            if (
                cached is None
                or cached.standing is not _RouteStanding.FRESH
                or cached.outer_ssh_info != outer_ssh_info
            ):
                return
            self._refresh_provider_listing(host_id, provider_name)
            with self._remote_hosts_lock:
                # A provider reload may have dropped the route meanwhile; it is not put back.
                if self._gateway_route_by_host_id.get(host_id_str) is cached:
                    self._gateway_route_by_host_id[host_id_str] = cached.model_copy_update(
                        to_update(cached.field_ref().standing, _RouteStanding.STALE)
                    )

    def _route_resolution_lock(self, host_id_str: str) -> threading.Lock:
        with self._remote_hosts_lock:
            return self._route_resolution_lock_by_host_id.setdefault(host_id_str, threading.Lock())

    def _refresh_provider_listing(self, host_id: HostId, provider_name: str) -> None:
        """Make the provider re-read its host listing before a host's route is retired.

        Done *before* the route stops being reused: the other agents on this
        host have their own workers in this same cycle, and one that re-resolves
        the instant the route is retired must see the host's current
        coordinates rather than re-cache the old outer endpoint.
        """
        try:
            self._provider_for_route(provider_name).reset_caches()
        except (MngrError, OSError) as e:
            logger.debug(
                "Could not reset provider {}'s caches while retiring host {}'s route: {}", provider_name, host_id, e
            )

    def _tear_down_stopped_agent(self, agent_id: AgentId, host_id: HostId) -> None:
        """Drop a stopped agent's reverse tunnel and mark its host for re-provisioning.

        The per-agent reverse tunnel points at the container's sshd, which is
        down while the host is stopped; removing it stops the tunnel manager's
        health-check loop from indefinitely re-dialing a dead endpoint.
        Forgetting the host's ``_provisioned_hosts`` marker means a later restart
        re-runs the idempotent VPS-resident gateway provisioning, since a stopped
        container may be recreated before it comes back; a machine an earlier
        pass found newer than this build manages is looked at again the same
        way. The host's
        transient-failure streaks are forgotten too: they count consecutive
        cycles while the host reports as running, and a stop ends that run.
        So are its steps' last-success times, which describe that same run.
        """
        removed_tunnel_count = self.tunnel_manager.remove_reverse_tunnels_for_agent(
            AgentInstanceKey.build(agent_id, host_id)
        )
        if removed_tunnel_count:
            logger.debug("Removed {} reverse tunnel(s) for stopped agent {}", removed_tunnel_count, agent_id)
        with self._remote_hosts_lock:
            self._provisioned_hosts.discard(str(host_id))
            self._newer_machine_hosts.discard(str(host_id))
            self._last_announcement_at_by_host_id.pop(str(host_id), None)
            for key in [key for key in self._transient_failure_streak_by_key if key.host_id == host_id]:
                del self._transient_failure_streak_by_key[key]
            for key in [key for key in self._last_success_at_by_key if key.host_id == host_id]:
                del self._last_success_at_by_key[key]

    def _setup_desktop_gateway_reachability(
        self, agent_id: AgentId, host_id: HostId, ssh_info: RemoteSSHInfo, host_side_port: int
    ) -> None:
        """Reverse-tunnel the desktop-side gateway onto the agent's ``127.0.0.1:AGENT_SIDE_LATCHKEY_PORT``.

        The instance tag (``<agent_id>@<host_id>``; agent ids are unique per
        host, not globally) lets the destruction handler drop this tunnel via
        ``remove_reverse_tunnels_for_agent``; without it the registry leaks
        across destroyed agents and the 30s health-check loop spins paramiko
        transports against ports that no longer exist. Failures are logged
        rather than raised so they never prevent the independent VPS-resident
        gateway provisioning path.

        Where this computer's gateway is a doorway with a signed listener, a
        second tunnel beside the first carries that listener onto the agent's
        ``127.0.0.1:AGENT_SIDE_SIGNED_LISTENER_PORT``, under the same tag.
        """
        try:
            self.tunnel_manager.setup_reverse_tunnel(
                ssh_info=ssh_info,
                local_port=host_side_port,
                remote_port=AGENT_SIDE_LATCHKEY_PORT,
                agent_id=AgentInstanceKey.build(agent_id, host_id),
            )
        except (SSHTunnelError, OSError, paramiko.SSHException) as e:
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.DESKTOP_GATEWAY_TUNNEL,
                e,
                f"set up desktop-side Latchkey reachability for agent {agent_id} (host-side port {host_side_port})",
                ssh_info,
            )
            return
        self._record_wiring_step_success(host_id, _RemoteWiringStep.DESKTOP_GATEWAY_TUNNEL)
        if self.signed_listener_port is None:
            return
        try:
            self.tunnel_manager.setup_reverse_tunnel(
                ssh_info=ssh_info,
                local_port=self.signed_listener_port,
                remote_port=AGENT_SIDE_SIGNED_LISTENER_PORT,
                agent_id=AgentInstanceKey.build(agent_id, host_id),
            )
        except (SSHTunnelError, OSError, paramiko.SSHException) as e:
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.SIGNED_LISTENER_TUNNEL,
                e,
                f"set up desktop-side reachability of the signed listener for agent {agent_id} "
                f"(host-side port {self.signed_listener_port})",
                ssh_info,
            )
            return
        self._record_wiring_step_success(host_id, _RemoteWiringStep.SIGNED_LISTENER_TUNNEL)

    def _setup_desktop_gateway_reachability_on_vps(
        self,
        agent_id: AgentId,
        host_id: HostId,
        outer_ssh_info: RemoteSSHInfo,
        host_side_port: int,
        provider_name: str,
    ) -> int | None:
        """Expose the desktop gateway on the VPS loopback for the proxy extension, on a port of this computer's own.

        The port is assigned by the machine's sshd, so each of the user's
        computers gets one of its own and none of them contend for it; the
        announcement that follows tells the machine which port is this
        computer's. Returns that port, or ``None`` on failure.

        The VPS currently has a one-to-one relationship with its workspace and
        main agent. Tagging the tunnel with that agent instance preserves the
        normal destruction behavior: stopping or destroying the agent tears
        down the now-unused desktop-to-VPS tunnel.

        A failure to reach the outer endpoint also marks the host's cached
        route stale, so the next cycle asks the provider for the host's
        coordinates afresh instead of retrying an endpoint that may no longer
        exist. That happens once per failure episode, which a tunnel that
        succeeds ends (``_mark_gateway_route_stale``). A failure of this
        device's own end (``_is_local_tunnel_setup_failure``) keeps the
        route: it says nothing about where the host is, and it persists, so
        re-resolving would re-list the provider's hosts every cycle.
        """
        try:
            device_port = self.tunnel_manager.setup_reverse_tunnel(
                ssh_info=outer_ssh_info,
                local_port=host_side_port,
                remote_port=0,
                agent_id=AgentInstanceKey.build(agent_id, host_id),
            )
        except (SSHTunnelError, OSError, paramiko.SSHException) as e:
            if not _is_local_tunnel_setup_failure(e):
                self._mark_gateway_route_stale(host_id, provider_name, outer_ssh_info)
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.DESKTOP_TO_VPS_TUNNEL,
                e,
                f"expose the desktop Latchkey gateway on the VPS of host {host_id}",
                outer_ssh_info,
            )
            return None
        self._record_wiring_step_success(host_id, _RemoteWiringStep.DESKTOP_TO_VPS_TUNNEL)
        with self._remote_hosts_lock:
            # The failure episode is over, so the next failure may refresh the listing again.
            cached = self._gateway_route_by_host_id.get(str(host_id))
            if (
                cached is not None
                and cached.standing is _RouteStanding.REFRESHED_AFTER_FAILURE
                and cached.outer_ssh_info == outer_ssh_info
            ):
                self._gateway_route_by_host_id[str(host_id)] = cached.model_copy_update(
                    to_update(cached.field_ref().standing, _RouteStanding.FRESH)
                )
        return device_port

    def _is_provisioned(self, host_id: HostId) -> bool:
        with self._remote_hosts_lock:
            return str(host_id) in self._provisioned_hosts

    def _announce_device_if_due(self, host_id: HostId, provider_name: str, device_port: int) -> None:
        """Refresh this computer's record on the host's machine, at most once per cycle and one at a time per host.

        The record's age is what the machine's gateway extension reads as
        whether this computer is still connected, so every cycle refreshes it
        (carrying the current tunnel port, which a repaired tunnel may have
        changed). A transient failure is retried by the next cycle like the
        other wiring steps.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            last_announced_at = self._last_announcement_at_by_host_id.get(host_id_str)
            is_recent = (
                last_announced_at is not None
                and time.monotonic() - last_announced_at < _DEVICE_ANNOUNCEMENT_MIN_INTERVAL_SECONDS
            )
            if is_recent or host_id_str in self._announcing_hosts:
                return
            self._announcing_hosts.add(host_id_str)
        try:
            provider = self._provider_for_route(provider_name)
            with provider.outer_host_for(host_id) as outer:
                if outer is None or outer.is_local:
                    return
                self._try_announce_device(outer, host_id, device_port)
        except (MngrError, OSError, paramiko.SSHException, EOFError) as e:
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.DEVICE_ANNOUNCEMENT,
                e,
                f"reach the machine of host {host_id} to announce this computer to it",
                None,
            )
        finally:
            with self._remote_hosts_lock:
                self._announcing_hosts.discard(host_id_str)

    def _try_announce_device(self, outer: OuterHostInterface, host_id: HostId, device_port: int) -> None:
        """Announce this computer to an opened machine, recording a failure as this step's rather than raising.

        An announcement is its own wiring step: one that fails right after a
        provisioning pass must not fail the pass (which would re-provision the
        machine on the next cycle), only be retried by the next cycle's
        announcement. A machine that has become newer than this build manages
        since it was provisioned is no failure at all: it is left alone from
        here on (see ``_leave_newer_machine_alone``).
        """
        try:
            self._announce_device(outer, host_id, device_port)
        except MachineNewerError as e:
            self._leave_newer_machine_alone(host_id, e)
        except (MngrError, LatchkeyError, LatchkeyStoreError, OSError, paramiko.SSHException, EOFError) as e:
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.DEVICE_ANNOUNCEMENT,
                e,
                f"announce this computer to the machine of host {host_id}",
                None,
            )

    def _announce_device(self, outer: OuterHostInterface, host_id: HostId, device_port: int) -> None:
        """Hand the machine this computer's record: its tunnel port and the secrets for the hop back here.

        The record goes by the doorway's ``devices/announce`` operation to a
        machine whose last read named it, and by the ``announce-device``
        document to any other (see ``_send_device_record``).

        Raises whatever minting the secrets, reading what the machine named or
        the machine command raises (``LatchkeyError``, ``LatchkeyStoreError``,
        ``RemoteGatewayError``); the caller decides whether it is transient.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            permissions_override = self._permissions_override_by_host_id.get(host_id_str)
        if permissions_override is None:
            permissions_override = self.latchkey.create_permissions_override_jwt(
                permissions_path_for_host(self.latchkey.plugin_data_dir, host_id)
            )
            with self._remote_hosts_lock:
                self._permissions_override_by_host_id[host_id_str] = permissions_override
        record = DeviceRecord(
            device_id=self.device.device_id,
            hostname=self.device.hostname,
            port=device_port,
            gateway_password=self.latchkey.derive_gateway_password(),
            permissions_override=permissions_override,
        )
        self._send_device_record(outer, record, host_id)
        with self._remote_hosts_lock:
            self._last_announcement_at_by_host_id[host_id_str] = time.monotonic()
        self._record_wiring_step_success(host_id, _RemoteWiringStep.DEVICE_ANNOUNCEMENT)
        logger.debug("Announced this computer to the machine of host {} on port {}", host_id, device_port)

    def _send_device_record(self, outer: OuterHostInterface, record: DeviceRecord, host_id: HostId) -> None:
        """Send this computer's record the way the machine's last read says it takes one.

        A machine that named the operation and now runs no doorway was taken
        back to the ``mngr-latchkey`` package since that read. Such a machine
        names no operation, which is put on record, and takes the document.

        A machine whose doorway serves nothing at the operation's path any
        more had its doorway replaced by one that does not serve it. It takes
        the document too, and only this operation is taken off the record:
        what else that doorway serves is not known until the machine is read,
        and the other names are what stops a push to a machine that makes the
        change through an operation.
        """
        # CLEANUP: send the operation alone once every supported machine names it, which is when the documents
        # are deleted (phase 14 of specs/web-desktop-consolidation/spec.md).
        data_dir = self.latchkey.plugin_data_dir
        named_operations = operations_named_by_machine(data_dir, host_id)
        if DEVICES_ANNOUNCE_OPERATION not in named_operations:
            announce_device(outer, record, host_id)
            return
        try:
            announce_device_by_operation(outer, record, host_id)
        except MachineHasNoDoorwayError:
            logger.debug(
                "The machine of host {} runs no doorway any more; announcing this computer with the document", host_id
            )
            record_operations_named_by_machine(data_dir, host_id, frozenset())
            announce_device(outer, record, host_id)
        except DoorwayOperationNotServedError:
            logger.debug(
                "The doorway of host {}'s machine does not serve {} any more; announcing this computer with the document",
                host_id,
                DEVICES_ANNOUNCE_OPERATION,
            )
            record_operations_named_by_machine(data_dir, host_id, named_operations - {DEVICES_ANNOUNCE_OPERATION})
            announce_device(outer, record, host_id)

    def _leave_newer_machine_alone(self, host_id: HostId, error: MachineNewerError) -> None:
        """Record that a host's machine runs software of a newer generation than this build's, and stop wiring it.

        Nothing is wrong that a retry or a bug report would fix, so this is
        neither a failure of a wiring step nor an error: it is said once per
        host, and the machine is recorded as newer where the desktop app reads
        it (so the app tells the user to update, and never answers for the
        host from this computer's own store). No pass and no announcement is
        sent to the machine again until the host stops and starts, moves, or
        this process restarts, each of which runs one pass that looks again.
        Not announcing is what keeps the machine from routing anything to this
        computer.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            is_first = host_id_str not in self._newer_machine_hosts
            self._newer_machine_hosts.add(host_id_str)
            self._provisioned_hosts.discard(host_id_str)
            self._last_announcement_at_by_host_id.pop(host_id_str, None)
        try:
            record_machine_as_newer(self.latchkey.plugin_data_dir, host_id)
        except LatchkeyStoreError as e:
            logger.warning(
                "Could not record the machine of host {} as newer than this build manages; the desktop app "
                "will not know to say so: {}",
                host_id,
                e,
            )
        if is_first:
            logger.info("Leaving the machine of host {} alone until this computer is updated: {}", host_id, error)

    def _forget_newer_machine_record(self, host_id: HostId) -> None:
        """Drop the record that a host's machine is newer, a provisioning pass having just shown it is not."""
        try:
            forget_machine_recorded_as_newer(self.latchkey.plugin_data_dir, host_id)
        except LatchkeyStoreError as e:
            logger.warning(
                "Could not drop the record of host {}'s machine as newer than this build manages; the desktop "
                "app will keep saying so: {}",
                host_id,
                e,
            )

    def _record_machine_software(
        self, outer: OuterHostInterface, host_id: HostId, outcome: MachinePassOutcome | None
    ) -> None:
        """Keep the record of a host whose machine keeps its gateway as the pass's outcome has it.

        A machine the pass refused to move to the doorway is recorded as one
        that keeps its gateway, where the desktop app reads it (so the app
        says the host has to be recreated), and the refusal is said once per
        host. A machine found running the doorway drops the record. A pass
        with no installer to move the machine says nothing of it either way.
        Once that record stands as the pass left it, the pass is recorded as
        finished, which is what tells the app the record can be read.
        """
        host_id_str = str(host_id)
        is_gateway_record_current = True
        match outcome:
            case None:
                return
            case MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER:
                pass
            case MachinePassOutcome.DOORWAY:
                with self._remote_hosts_lock:
                    self._gateway_keeping_hosts.discard(host_id_str)
                try:
                    forget_machine_recorded_as_keeping_gateway(self.latchkey.plugin_data_dir, host_id)
                except LatchkeyStoreError as e:
                    is_gateway_record_current = False
                    logger.warning(
                        "Could not drop the record of host {}'s machine as keeping its gateway; the desktop app "
                        "will keep saying its host has to be recreated: {}",
                        host_id,
                        e,
                    )
            case MachinePassOutcome.GATEWAY_FOR_TUNNEL:
                with self._remote_hosts_lock:
                    is_first = host_id_str not in self._gateway_keeping_hosts
                    self._gateway_keeping_hosts.add(host_id_str)
                try:
                    record_machine_as_keeping_gateway(self.latchkey.plugin_data_dir, host_id)
                except LatchkeyStoreError as e:
                    is_gateway_record_current = False
                    logger.warning(
                        "Could not record the machine of host {} as keeping its gateway; the desktop app will not "
                        "know to say its host has to be recreated: {}",
                        host_id,
                        e,
                    )
                if is_first:
                    logger.info(
                        "Leaving the machine of host {} on VPS {} on its gateway: its container reaches the gateway "
                        "over the reverse tunnel, which the doorway does not have, so its agents take the "
                        "doorway only by being recreated",
                        host_id,
                        outer.get_name(),
                    )
            case _ as unreachable:
                assert_never(unreachable)
        if not is_gateway_record_current:
            return
        try:
            record_machine_pass_as_finished(self.latchkey.plugin_data_dir, host_id)
        except LatchkeyStoreError as e:
            logger.warning(
                "Could not record the finished provisioning pass of host {}; the desktop app will hold its "
                "workspace's automatic updates until a later pass records one: {}",
                host_id,
                e,
            )

    def _record_wiring_step_success(self, host_id: HostId, step: _RemoteWiringStep) -> None:
        """Forget a host's transient-failure streak for a step that just succeeded, and note when it did."""
        key = _TransientFailureStreakKey(host_id=host_id, step=step)
        with self._remote_hosts_lock:
            self._transient_failure_streak_by_key.pop(key, None)
            self._last_success_at_by_key[key] = datetime.now(timezone.utc)

    def _record_wiring_step_failure(
        self,
        host_id: HostId,
        step: _RemoteWiringStep,
        error: BaseException,
        # What was being attempted, phrased to follow "Failed to"
        attempt_description: str,
        # The SSH info the attempt used, for steps that are given one
        ssh_info: RemoteSSHInfo | None,
    ) -> None:
        """Log a wiring-step failure at a level that reflects whether retrying is expected to fix it.

        A failure that is not transient is an error right away, naming the step
        and when it last succeeded for this host. A transient one
        is expected to clear on the next discovery cycle, so it is only noted
        (once per streak at info, then at debug) until the streak reaches
        ``TRANSIENT_FAILURE_REPORT_THRESHOLD``, when it is reported as an error
        exactly once, traceback included. Retrying continues either way, and a
        later success resets the streak so a new outage reports afresh.

        The report also says when the streak began, whether the SSH info changed
        during it, and since when the host has been in its reported state, which
        separate a host that moved or restarted under a running streak from one
        that kept refusing the same connection all along. It names the host's
        provider and backend, the per-address errno behind a refused or
        unreachable connect, and whether this machine slept during the streak;
        the streak's first (info) line carries the provider and errnos too.
        """
        key = _TransientFailureStreakKey(host_id=host_id, step=step)
        if not is_transient_remote_wiring_error(error):
            with self._remote_hosts_lock:
                last_success_at = self._last_success_at_by_key.get(key)
            logger.opt(exception=error).error(
                "Failed to {}: {} (step {}; {})",
                attempt_description,
                error,
                step,
                "has not succeeded since this process started or the host's agent last stopped"
                if last_success_at is None
                else f"last succeeded at {last_success_at.isoformat()}",
            )
            return
        with self._remote_hosts_lock:
            streak = _advance_transient_failure_streak(
                self._transient_failure_streak_by_key.get(key), ssh_info, read_clocks()
            )
            self._transient_failure_streak_by_key[key] = streak
            observed_host_state = self._observed_host_state_by_host_id.get(str(host_id))
        streak_length = streak.length
        if streak_length == TRANSIENT_FAILURE_REPORT_THRESHOLD:
            logger.opt(exception=error).error(
                "Failed to {} on {} consecutive discovery cycles with transient errors while the host "
                "reports as running; still retrying every cycle. Streak started at {}; SSH info changed during "
                "the streak: {}; {}; {}; connect errors: {}; machine suspended during the streak: {}. Latest: {}",
                attempt_description,
                streak_length,
                streak.started_at.isoformat(),
                _describe_ssh_info_changes(streak),
                _describe_observed_host_state(observed_host_state),
                _describe_provider(observed_host_state, self.mngr_ctx),
                _describe_connect_errors(error),
                "yes" if was_suspended_since(streak.started_clocks) else "no",
                error,
            )
        elif streak_length == 1:
            logger.info(
                "Failed to {} ({}; {}; connect errors: {}); retrying on the next discovery cycle",
                attempt_description,
                error,
                _describe_provider(observed_host_state, self.mngr_ctx),
                _describe_connect_errors(error),
            )
        else:
            logger.debug(
                "Failed to {} ({}); retrying on the next discovery cycle (attempt {} of the current streak)",
                attempt_description,
                error,
                streak_length,
            )

    def _maybe_dispatch_remote_gateway_provisioning(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        # The machine port this computer's tunnel holds, for the announcement a
        # pass ends with; ``None`` when the tunnel could not be set up this
        # cycle, in which case the next cycle announces.
        device_port: int | None,
    ) -> bool:
        """Dispatch VPS-resident gateway provisioning for agents whose host has an outer host.

        Returns ``True`` when the (potentially minutes-long) provisioning was
        handed off to its own fire-and-forget CG thread -- which then owns
        clearing the pending flag. Returns ``False`` for non-VPS agents and when
        the dispatch itself fails (logged so a later discovery fire retries).
        The thread is unchecked so a single agent's provisioning failure does
        not tear down the shared supervisor; the CG's ObservableThread logs any
        uncaught failure at error level so it is never silently missed.

        Independent of the desktop-to-VPS extension tunnel: a failure there
        does not prevent provisioning the VPS gateway for third-party calls.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            if host_id_str in self._newer_machine_hosts:
                logger.trace(
                    "The machine of host {} runs a newer generation of software than this build manages; "
                    "not provisioning it for agent {}",
                    host_id,
                    agent_id,
                )
                return False
            if host_id_str in self._provisioned_hosts:
                # Already provisioned this host this supervisor lifetime; skip the
                # expensive idempotent re-run that every discovery cycle would
                # otherwise trigger. A supervisor restart re-provisions.
                logger.trace(
                    "VPS-resident gateway already provisioned for host {} this session; "
                    "skipping re-provision for agent {}",
                    host_id,
                    agent_id,
                )
                return False
            if host_id_str in self._provisioning_hosts:
                # A provisioning pass for this host is already in flight. The
                # work is host-scoped (one container, one gateway, one tunnel),
                # so a second pass for another agent on the same host would be
                # redundant and would race the first on the same VPS files;
                # coalesce it away. A later discovery fire re-runs once the
                # in-flight pass clears the flag.
                logger.trace(
                    "VPS-resident gateway provisioning already in flight for host {}; coalescing agent {}",
                    host_id,
                    agent_id,
                )
                return False
            self._provisioning_hosts.add(host_id_str)
        try:
            start_mngr_thread(
                concurrency_group=self.concurrency_group,
                target=self._run_remote_gateway_provisioning,
                args=(agent_id, host_id, ssh_info, provider_name, device_port),
                name=f"latchkey-provision-{str(agent_id)}",
                is_checked=False,
            )
        except (ConcurrencyExceptionGroup, InvalidConcurrencyGroupStateError, RuntimeError) as e:
            # The thread that would clear the in-flight flag never started, so
            # clear it here -- otherwise this host's provisioning would be
            # coalesced away forever.
            with self._remote_hosts_lock:
                self._provisioning_hosts.discard(host_id_str)
            if isinstance(e, InvalidConcurrencyGroupStateError) and _is_exiting(self.concurrency_group):
                # The forward's group only starts exiting once the supervisor has
                # returned, so a worker that gets here is racing the shutdown, and
                # a VPS gateway provisioned now would be torn down at once.
                logger.debug(
                    "Skipping VPS-resident Latchkey gateway provisioning for agent {}: the forward is shutting down",
                    agent_id,
                )
                return False
            logger.opt(exception=e).error(
                "Failed to dispatch VPS-resident Latchkey gateway provisioning for agent {}: {}",
                agent_id,
                e,
            )
            return False
        return True

    def _resolve_gateway_route(
        self, host_id: HostId, provider_name: str, ssh_info: RemoteSSHInfo
    ) -> _GatewayRoute | None:
        """Resolve whether the host uses the desktop or VPS gateway.

        Returns ``None`` when the answer is not knowable *yet*; that is never
        cached, so the next discovery cycle retries. Only answers derived from an
        opened outer host are cached, since those hold for as long as the host
        stays at the container endpoint ``ssh_info`` names (a failure to reach
        its outer re-resolves it once per failure episode, see
        ``_mark_gateway_route_stale``): the provider has no outer at all
        (modal, local, ssh, docker-over-tcp), its outer is this very machine,
        or it is a genuinely remote VPS.

        Deliberately *not* keyed off the cheap ``outer_host_id_for`` pre-check:
        that returns ``None`` both for "this provider has no outer" and for "the
        outer is not known yet" (``mngr_vps`` returns ``None`` while the host
        record has no VPS IP -- routine in the first minutes of a create).
        Caching that as "desktop" pinned a VPS workspace to the desktop gateway
        for the rest of the supervisor's lifetime, so its VPS gateway was never
        provisioned at all. A provider whose outer is not resolvable yet raises
        (``HostNotFoundError``) from ``outer_host_for`` instead, which lands in
        the retryable branch below.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            cached = self._gateway_route_by_host_id.get(host_id_str)
        if cached is not None and cached.standing is not _RouteStanding.STALE:
            return cached

        with self._route_resolution_lock(host_id_str):
            with self._remote_hosts_lock:
                cached = self._gateway_route_by_host_id.get(host_id_str)
            if cached is not None and cached.standing is not _RouteStanding.STALE:
                return cached

            try:
                provider = self._provider_for_route(provider_name)
                try:
                    route = self._resolve_route_via_provider(provider, host_id, ssh_info)
                except HostNotFoundError:
                    # This supervisor holds one long-lived provider instance, and
                    # some providers cache their whole host/lease listing on it with
                    # no expiry (e.g. imbue_cloud's ``_leased_hosts_cache``). A host
                    # leased *after* that listing was taken is then permanently
                    # invisible: every new host would fall back to the desktop
                    # gateway (and never get a VPS gateway) until the app restarts.
                    # So treat "not found" as "our listing may be older than this
                    # host" and look again on fresh data.
                    logger.debug(
                        "Host {} not in provider {}'s cached listing; refreshing it and retrying",
                        host_id,
                        provider_name,
                    )
                    provider.reset_caches()
                    route = self._resolve_route_via_provider(provider, host_id, ssh_info)
                if route is None:
                    return None
            except (MngrError, OSError) as e:
                logger.debug(
                    "Could not resolve latchkey gateway route for host {} via provider {}: {}",
                    host_id,
                    provider_name,
                    e,
                )
                return None

            if cached is not None and cached.standing is _RouteStanding.STALE:
                route = route.model_copy_update(
                    to_update(route.field_ref().standing, _RouteStanding.REFRESHED_AFTER_FAILURE)
                )
            with self._remote_hosts_lock:
                self._gateway_route_by_host_id[host_id_str] = route
                self._unresolved_route_hosts.discard(host_id_str)
            return route

    def _provider_for_route(self, provider_name: str) -> ProviderInstanceInterface:
        """Return the provider instance route resolution should ask (a seam for tests)."""
        return get_provider_instance(ProviderInstanceName(provider_name), self.mngr_ctx)

    def _resolve_route_via_provider(
        self, provider: ProviderInstanceInterface, host_id: HostId, ssh_info: RemoteSSHInfo
    ) -> _GatewayRoute | None:
        """Resolve the route from an opened outer host, or ``None`` if it has no SSH endpoint."""
        container_endpoint = _ContainerEndpoint.from_ssh_info(ssh_info)
        with provider.outer_host_for(host_id) as outer:
            if outer is None or outer.is_local:
                return _GatewayRoute(outer_ssh_info=None, container_endpoint=container_endpoint)
            connection_info = outer.get_ssh_connection_info()
            if connection_info is None:
                return None
            user, hostname, port, key_path = connection_info
            return _GatewayRoute(
                outer_ssh_info=RemoteSSHInfo(
                    user=user,
                    host=hostname,
                    port=port,
                    key_path=key_path,
                    known_hosts_path=outer.get_ssh_known_hosts_path(),
                ),
                container_endpoint=container_endpoint,
            )

    def reload_provider_config(self) -> None:
        """Re-read the provider set from settings; if it changed, adopt it and forget cached route resolutions.

        The supervisor loads its :class:`MngrContext` once, at startup, and every
        route resolution goes through ``get_provider_instance`` against that
        snapshot. A provider instance the desktop client registers *later* (the
        user adds a cloud or imbue_cloud account mid-session) is therefore
        invisible here: resolution fails for every agent on it, the workspace is
        served by the desktop gateway, and its VPS gateway is never provisioned
        at all -- until the whole app is restarted. The desktop client already
        SIGHUPs this supervisor on every provider-set change to bounce the ``mngr
        observe`` child; this brings the supervisor's own view along with it.

        Only the provider mapping is taken from the freshly-loaded config. Every
        other setting stays as resolved at startup, because ``--setting``
        overrides are applied *after* ``load_config`` and would otherwise be
        silently dropped here. A failed reload leaves the current provider set in
        place: a stale provider set still serves every workspace that was already
        resolvable, and so does a reload that finds the provider set unchanged.
        """
        providers = self._load_provider_instance_configs()
        if providers is None:
            return
        if providers == dict(self.mngr_ctx.config.providers):
            # Replacing an unchanged provider set would only throw away its listings
            # and every resolved route for the next snapshot to rebuild.
            logger.debug("Provider set unchanged on reload; keeping the providers and their resolved routes")
            return
        config = self.mngr_ctx.config.model_copy_update(
            to_update(self.mngr_ctx.config.field_ref().providers, providers)
        )
        # A fresh context object also invalidates ``get_provider_instance``'s
        # cache, which is keyed by ``(name, id(mngr_ctx))``.
        retired_ctx = self.mngr_ctx
        self.mngr_ctx = self.mngr_ctx.model_copy_update(to_update(self.mngr_ctx.field_ref().config, config))
        # Invalidating that cache leaves the instances it held in it, answering
        # from the configuration this reload replaced and holding the listings
        # they built against it. Retired once the context that replaced them is
        # the one resolution reads.
        close_provider_instances_for_context(retired_ctx)
        with self._remote_hosts_lock:
            # Routes resolved against the previous provider set may have been
            # decided by a provider that has since been (re)configured.
            self._gateway_route_by_host_id.clear()
        logger.info("Reloaded the latchkey provider set ({} provider instance(s))", len(providers))

    def _load_provider_instance_configs(self) -> dict[ProviderInstanceName, ProviderInstanceConfig] | None:
        """Read the current provider-instance blocks from settings, or ``None`` on failure."""
        try:
            reloaded = load_config(self.mngr_ctx.pm, self.mngr_ctx.concurrency_group)
        except InvalidConcurrencyGroupStateError:
            # A SIGHUP that lands while the forward is exiting: settings are read
            # through a subprocess on the forward's group, which refuses new
            # processes by then, and there is nothing left to refresh anyway.
            if not _is_exiting(self.mngr_ctx.concurrency_group):
                raise
            logger.debug("Not reloading the latchkey provider set: the forward is shutting down")
            return None
        except (MngrError, OSError) as e:
            logger.opt(exception=e).warning(
                "Could not reload the latchkey provider set; keeping the one loaded at startup: {}", e
            )
            return None
        return dict(reloaded.config.providers)

    def _warn_unauthenticated_host(self, host_id: HostId) -> None:
        """Surface a host whose outer sshd rejected our key, once per host, loudly.

        Provisioning reaches the workspace's gateway over the outer host, so an
        outer key rejection means nothing can be wired: nothing serves the host's
        gateway URL and every latchkey call from that host's agents fails with
        connection-refused. Falling back to the desktop gateway is not an
        option for the same reasons spelled out in
        ``_warn_unresolved_gateway_route``.

        This is worth its own warning because the failure is otherwise invisible:
        the container's sshd is untouched, so the workspace keeps loading and
        chatting normally and nothing connects the dead latchkey calls to the
        host's SSH state.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            is_first = host_id_str not in self._unauthenticated_hosts
            self._unauthenticated_hosts.add(host_id_str)
        message = (
            "Host {} rejected this machine's SSH key (host state UNAUTHENTICATED), so its latchkey "
            "gateway cannot be provisioned: nothing serves its gateway URL and latchkey calls from "
            "its agents will fail with connection-refused. The workspace itself is "
            "unaffected (it reaches the container over a different sshd), so nothing else will report "
            "this. The host's outer authorized_keys has most likely lost this machine's key."
        )
        if is_first:
            logger.warning(message, host_id)
        else:
            logger.debug(message, host_id)

    def _warn_unresolved_gateway_route(self, host_id: HostId, provider_name: str) -> None:
        """Surface an unresolvable gateway route once per host, loudly.

        Nothing is wired for such a host: nothing serves its gateway URL, so its
        latchkey calls fail with connection-refused until a later cycle resolves
        the route. That is deliberately worse-looking than
        tunnelling the desktop gateway in as a guess, which is what this used to
        do, because for a VPS-backed workspace that guess is actively harmful:

        * It half-works, and therefore hides the problem. Requests that are not
          permission-checked (the ``/latchkey/`` RPC) succeed, while every
          third-party call and extension route is denied -- the workspace has no
          permissions-override JWT (its policy lives on the VPS), so the desktop
          gateway evaluates it against its deny-all default file.
        * It exposes the desktop gateway to the workspace. ``/latchkey/`` is
          gated by the shared password alone, so the workspace can enumerate the
          user's services, accounts and credential status, and start auth flows
          on the user's own machine.
        * For a container that predates the outer-host mapping, it squats the
          container's ``AGENT_SIDE_LATCHKEY_PORT``, which the VPS->container
          tunnel has to bind, so provisioning then has to tear down a tunnel
          we opened ourselves.

        Resolution normally succeeds on the first try for desktop hosts
        (their providers answer without network I/O), so "unresolved" almost
        always means the provider lookup itself failed -- i.e. we know nothing
        about this host, and wiring nothing is the honest response.

        Warn on the first occurrence per host and drop to debug afterwards, so a
        persistent problem is visible without flooding the log on every cycle.
        """
        host_id_str = str(host_id)
        with self._remote_hosts_lock:
            is_first = host_id_str not in self._unresolved_route_hosts
            self._unresolved_route_hosts.add(host_id_str)
        message = (
            "Could not resolve the latchkey gateway route for host {} via provider {}; "
            "leaving its latchkey gateway unwired until this resolves (nothing serves its "
            "gateway URL, so latchkey calls will fail there). Check that "
            "provider {} is configured in the settings this supervisor loaded."
        )
        if is_first:
            logger.warning(message, host_id, provider_name, provider_name)
        else:
            logger.debug(message, host_id, provider_name, provider_name)

    def _run_remote_gateway_provisioning(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        device_port: int | None,
    ) -> None:
        """Fire-and-forget worker: stand up the VPS-resident gateway for a remote agent.

        Opens the agent's outer host and runs the full provisioning sequence on
        it. A machine of a newer generation than this build manages is left
        alone (``_leave_newer_machine_alone``). A transient failure is logged via
        ``_record_wiring_step_failure`` (the next discovery cycle retries, and a
        long streak is escalated there); any other exception propagates out of
        the thread target so the CG's ObservableThread logs it at error level
        (we never silently miss a provisioning failure). The pending flag is
        always cleared in ``finally`` so a later discovery fire retries.
        """
        # Passes are coalesced per host but run concurrently across hosts; this
        # count, taken as the pass starts, says whether other hosts were
        # provisioning alongside a failure that follows in this thread.
        with self._remote_hosts_lock:
            provisioning_host_count = len(self._provisioning_hosts)
        logger.debug(
            "Provisioning the VPS-resident Latchkey gateway for agent {} on host {} "
            "({} host(s) provisioning in this process, this one included)",
            agent_id,
            host_id,
            provisioning_host_count,
        )
        try:
            self._provision_remote_gateway_for_agent(agent_id, host_id, ssh_info, provider_name, device_port)
        except MachineNewerError as e:
            self._leave_newer_machine_alone(host_id, e)
        except (MngrError, LatchkeyError, OSError, paramiko.SSHException, EOFError) as e:
            if not is_transient_remote_wiring_error(e):
                raise
            self._record_wiring_step_failure(
                host_id,
                _RemoteWiringStep.VPS_GATEWAY_PROVISIONING,
                e,
                f"provision the VPS-resident Latchkey gateway for agent {agent_id} on host {host_id}",
                None,
            )
        finally:
            # Release the per-host in-flight guard, and clear the per-agent
            # pending flag. (A failed pass leaves the host out of
            # ``_provisioned_hosts``, so a later discovery fire retries it.)
            with self._remote_hosts_lock:
                self._provisioning_hosts.discard(str(host_id))
            with self._pending_lock:
                self._pending_remote_agents.discard(str(AgentInstanceKey.build(agent_id, host_id)))

    def _doorway_package_loader(self) -> Callable[[], DoorwayMachinePackage] | None:
        """What reads the doorway's installer and packages for a pass, or ``None`` when this process was given no directory."""
        directory = self.doorway_package_directory
        if directory is None:
            return None
        return lambda: self._load_doorway_package_for_source(directory)

    def _load_doorway_package_for_source(self, directory: Path) -> DoorwayMachinePackage:
        """What ``directory`` holds, as the machines of the env this process serves are given it.

        The packages a directory holds are left alone where the env follows
        the release repository, which is said once for as long as this
        process runs.
        """
        held_package = load_doorway_machine_package(directory)
        given_package = doorway_package_for_source(held_package, self.doorway_source)
        with self._local_package_notice_lock:
            is_notice_due = given_package != held_package and not self._is_local_package_notice_logged
            if is_notice_due:
                self._is_local_package_notice_logged = True
        if is_notice_due:
            logger.warning(
                "Left the doorway packages in {} ({}) off every machine: this env follows the {} repository, whose "
                "machines install a released doorway from it",
                directory,
                describe_local_packages(held_package),
                doorway_repository_word(self.doorway_source.repository),
            )
        return given_package

    def _provision_remote_gateway_for_agent(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        device_port: int | None,
    ) -> None:
        """Open the agent's outer host, provision its gateway, announce this computer to it, and record the host as provisioned."""
        provider = self._provider_for_route(provider_name)
        with provider.outer_host_for(host_id) as outer:
            if outer is None:
                # Raced: the outer host vanished between the cheap check and now.
                logger.info(
                    "Outer host for agent {} (host {}) vanished before provisioning; skipping",
                    agent_id,
                    host_id,
                )
                return
            if outer.is_local:
                # The outer is this very machine (e.g. a local docker daemon),
                # not a remote VPS -- nothing to provision and nothing to sync.
                logger.trace(
                    "Outer host for agent {} (host {}) is local; skipping VPS gateway provisioning",
                    agent_id,
                    host_id,
                )
                return
            # A container that predates the docker-bridge route still gets
            # a reverse tunnel, which runs *on the outer host*: it needs the
            # port the container's sshd is published on from the outer host's
            # own loopback -- not ``ssh_info.port``, which is how a remote
            # client reaches the container (a box-forwarded port for slices).
            # Providers whose topology splits publish from connect surface the
            # loopback port here; otherwise the two coincide and we fall back.
            loopback_ssh_port = provider.get_container_loopback_ssh_port(host_id)
            container_ssh_port = loopback_ssh_port if loopback_ssh_port is not None else ssh_info.port
            outcome = provision_remote_gateway(
                outer,
                host_id=host_id,
                container_ssh_user=ssh_info.user,
                container_ssh_port=container_ssh_port,
                latchkey=self.latchkey,
                desktop_gateway_password=self.latchkey.derive_gateway_password(),
                package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
                migration_context=PermissionsMigrationContext(device_id=self.device.device_id),
                load_doorway_package=self._doorway_package_loader(),
                doorway_source=self.doorway_source,
            )
            self._forget_newer_machine_record(host_id)
            self._record_machine_software(outer, host_id, outcome)
            # The machine has the command now, and this computer's tunnel is
            # up: tell it which port is this computer's before the next cycle
            # would, so the desktop-owned routes work as soon as the gateway does.
            if device_port is not None:
                self._try_announce_device(outer, host_id, device_port)
        logger.info("Provisioned VPS-resident Latchkey gateway for agent {} on host {}", agent_id, host_id)
        # Record success so later discovery cycles skip the expensive re-run.
        # Only reached when provisioning completed without raising (a failure
        # propagates past here, leaving the host eligible for retry). A machine
        # the announcement just found newer is not provisioned as far as the
        # next cycle is concerned: it must not be announced to again.
        with self._remote_hosts_lock:
            if str(host_id) not in self._newer_machine_hosts:
                self._provisioned_hosts.add(str(host_id))
        self._record_wiring_step_success(host_id, _RemoteWiringStep.VPS_GATEWAY_PROVISIONING)


class LatchkeyDestructionHandler(FrozenModel):
    """Destruction callback that drops the destroyed agent's reverse tunnel.

    The Latchkey gateway is shared across all agents and must outlive any
    single agent, so we do not stop it here. But the per-agent reverse
    SSH tunnel set up by ``LatchkeyDiscoveryHandler`` does need to go
    away: otherwise ``SSHTunnelManager`` keeps the entry in its registry
    and the 30s health-check loop spins paramiko transports against an
    SSH host that no longer exists, pegging a CPU.
    """

    tunnel_manager: SSHTunnelManager = Field(
        description="Manager whose reverse tunnels for the destroyed agent must be torn down"
    )

    def __call__(self, agent_id: AgentId, host_id: HostId) -> None:
        removed = self.tunnel_manager.remove_reverse_tunnels_for_agent(AgentInstanceKey.build(agent_id, host_id))
        if removed:
            logger.debug("Removed {} reverse tunnel(s) for destroyed agent {} on host {}", removed, agent_id, host_id)
