import time
from abc import ABC
from abc import abstractmethod
from collections.abc import Callable
from collections.abc import Generator
from concurrent.futures import Future
from concurrent.futures import wait
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Mapping
from typing import Sequence
from typing import TypeVar

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pyinfra.api.host import Host as PyinfraHost

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentNotFoundOnHostError
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import BoundedHostRead
from imbue.mngr.interfaces.data_types import BoundedProviderDiscoveryResult
from imbue.mngr.interfaces.data_types import HostAgentsRead
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostLifecycleOptions
from imbue.mngr.interfaces.data_types import HostLifecycleSnapshot
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import ProviderResourceInfo
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.interfaces.data_types import VolumeInfo
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.volume import HostVolume
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostNameStyle
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import VolumeId
from imbue.mngr.utils.name_generator import generate_host_name
from imbue.mngr.utils.ssh import build_ssh_connect_command
from imbue.mngr.utils.thread_cleanup import mngr_executor
from imbue.mngr.utils.thread_cleanup import start_mngr_thread


def _compute_idle_seconds(
    user_activity: datetime | None,
    agent_activity: datetime | None,
    ssh_activity: datetime | None,
) -> float | None:
    """Compute idle seconds from the most recent activity time.

    Duplicated from imbue.mngr.hosts.common.compute_idle_seconds so this
    module (in the interfaces layer) doesn't violate the import layer
    contract by depending on hosts/.
    """
    latest_activity = max(
        (t for t in (user_activity, agent_activity, ssh_activity) if t is not None),
        default=None,
    )
    if latest_activity is None:
        return None
    return (datetime.now(timezone.utc) - latest_activity).total_seconds()


def _ssh_info_from_host(host: HostInterface) -> SSHInfo | None:
    """Build SSHInfo from a host's SSH endpoint, or None for a local host / an offline host.

    Only online hosts expose a connection endpoint; the returned endpoint (user/host/port/key)
    is static config, so this does not open a new SSH session.
    """
    if not isinstance(host, OnlineHostInterface):
        return None
    ssh_connection = host.get_ssh_connection_info()
    if ssh_connection is None:
        return None
    user, hostname, port, key_path = ssh_connection
    known_hosts_path = host.get_ssh_known_hosts_path()
    return SSHInfo(
        user=user,
        host=hostname,
        port=port,
        key_path=key_path,
        known_hosts_path=known_hosts_path,
        command=build_ssh_connect_command(user, hostname, port, key_path, known_hosts_path),
    )


def _read_recorded_provider_resources(host: HostInterface) -> HostResources | None:
    """The size a provider records for a host, or None when that read itself fails.

    This runs for every host the listing builds details for, online or not: a
    running host, an ordinarily stopped one, and the fallback for one that
    could not be reached. Either way the listing must degrade to "size unknown"
    rather than fail because a provider's record could not answer (a record
    that predates size recording, or a store that is itself remote). A
    connection failure is not a size answer, so it propagates to the caller's
    offline fallback for the whole host.
    """
    try:
        return host.get_provider_resources()
    except HostConnectionError:
        raise
    except (MngrError, OSError) as e:
        logger.warning("Could not read the recorded size of host {}: {}", host.id, e)
        return None


def _build_host_details_from_host(
    host: HostInterface,
    host_ref: DiscoveredHost,
    is_authentication_failure: bool,
) -> tuple[HostDetails, datetime | None]:
    """Build HostDetails from a host object (online or offline).

    Returns the HostDetails and the SSH activity time (needed for agent idle calculation).
    """
    # Build SSH info if this is a remote host (only available for online hosts)
    ssh_info: SSHInfo | None = _ssh_info_from_host(host)

    is_locked: bool | None = None
    locked_time: datetime | None = None
    if isinstance(host, OnlineHostInterface):
        boot_info = host.read_boot_info()
        boot_time = boot_info.boot_time
        uptime_seconds = boot_info.uptime_seconds
        resource = _read_recorded_provider_resources(host)
        is_locked = host.is_lock_held()
        # Only fetch locked_time when the lock is held to avoid a redundant
        # SSH stat command on remote hosts (is_lock_held already checked existence).
        locked_time = host.get_reported_lock_time() if is_locked else None
    else:
        boot_time = None
        uptime_seconds = None
        resource = _read_recorded_provider_resources(host)

    certified_data = host.get_certified_data()
    host_plugin_data = certified_data.plugin
    # Always use the certified host_name for consistency between online and offline hosts.
    # Online hosts would otherwise return the SSH hostname (e.g., "r438.modal.host") via
    # get_name(), while offline hosts return the friendly name from certified data.
    host_name = certified_data.host_name
    # SSH activity is tracked at the host level (host_dir/activity/ssh)
    ssh_activity = (
        host.get_reported_activity_time(ActivitySource.SSH) if isinstance(host, OnlineHostInterface) else None
    )
    host_details = HostDetails(
        id=host.id,
        name=host_name,
        provider_name=host_ref.provider_name,
        state=host.get_state() if not is_authentication_failure else HostState.UNAUTHENTICATED,
        image=certified_data.image,
        tags={**certified_data.user_tags},
        boot_time=boot_time,
        uptime_seconds=uptime_seconds,
        resource=resource,
        ssh=ssh_info,
        # Through the host's own read path, so a provider whose host answers from a live
        # source (Imbue Cloud's lease) lists the same endpoints here as everywhere else.
        published_endpoints=host.get_published_endpoints(),
        snapshots=host.get_snapshots(),
        is_locked=is_locked,
        locked_time=locked_time,
        plugin=host_plugin_data,
        ssh_activity_time=ssh_activity,
        failure_reason=certified_data.failure_reason,
    )
    return host_details, ssh_activity


_FieldGeneratorAgent = TypeVar("_FieldGeneratorAgent")
_FieldGeneratorHost = TypeVar("_FieldGeneratorHost")


def _compute_plugin_fields(
    field_generators: Mapping[str, Mapping[str, Callable[[_FieldGeneratorAgent, _FieldGeneratorHost], Any]]],
    agent: _FieldGeneratorAgent,
    host: _FieldGeneratorHost,
) -> dict[str, Any]:
    """Run plugin field generators, building plugin.<plugin_name>.<field> data.

    Shared by the online path (live agent/host) and the offline path
    (DiscoveredAgent/HostDetails). Fields that evaluate to None are omitted, and
    plugins that contribute no fields are dropped.
    """
    plugin_data: dict[str, Any] = {}
    for plugin_name, generators in field_generators.items():
        plugin_fields: dict[str, Any] = {}
        for field_name, field_generator in generators.items():
            value = field_generator(agent, host)
            if value is not None:
                plugin_fields[field_name] = value
        if plugin_fields:
            plugin_data[plugin_name] = plugin_fields
    return plugin_data


def _build_agent_details_from_online_agent(
    agent: AgentInterface,
    host_details: HostDetails,
    host: OnlineHostInterface,
    ssh_activity: datetime | None,
    field_generators: Mapping[str, Mapping[str, Callable[[AgentInterface, OnlineHostInterface], Any]]],
    lifecycle_snapshot: HostLifecycleSnapshot | None,
    transcript_updated_time_by_agent_id: Mapping[str, datetime],
) -> AgentDetails:
    """Build AgentDetails from a live agent on an online host."""
    # Get activity config from host
    activity_config = host.get_activity_config()

    # Activity times from file mtimes (per-agent)
    user_activity = agent.get_reported_activity_time(ActivitySource.USER)
    agent_activity = agent.get_reported_activity_time(ActivitySource.AGENT)

    # start_time from activity/start file mtime (not the status/start_time file)
    start_time = agent.get_reported_activity_time(ActivitySource.START)

    # runtime_seconds computed from start_time
    now = datetime.now(timezone.utc)
    runtime_seconds = (now - start_time).total_seconds() if start_time else None

    # idle_seconds: include host-level ssh_activity; None if no activity was ever recorded
    # (distinct from 0s which would incorrectly imply fresh activity).
    idle_seconds = _compute_idle_seconds(user_activity, agent_activity, ssh_activity)

    # Compute plugin-specific fields from field generators
    plugin_data = _compute_plugin_fields(field_generators, agent, host)

    lifecycle = agent.probe_lifecycle_from_snapshot(lifecycle_snapshot)

    return AgentDetails(
        id=agent.id,
        name=agent.name,
        type=str(agent.agent_type),
        command=agent.get_command(),
        work_dir=agent.work_dir,
        initial_branch=agent.get_checked_out_branch_name(),
        create_time=agent.create_time,
        start_on_boot=agent.get_is_start_on_boot(),
        state=lifecycle.state,
        background_tasks=lifecycle.background_tasks,
        turn_end=lifecycle.turn_end,
        pid=lifecycle.pid,
        url=agent.get_reported_url(),
        start_time=start_time,
        runtime_seconds=runtime_seconds,
        user_activity_time=user_activity,
        agent_activity_time=agent_activity,
        transcript_updated_time=transcript_updated_time_by_agent_id.get(str(agent.id)),
        idle_seconds=idle_seconds,
        idle_mode=activity_config.idle_mode.value,
        idle_timeout_seconds=activity_config.idle_timeout_seconds,
        activity_sources=tuple(s.value for s in activity_config.activity_sources),
        labels=agent.get_labels(),
        host=host_details,
        plugin=plugin_data,
    )


def build_agent_details_from_offline_ref(
    agent_ref: DiscoveredAgent,
    host_details: HostDetails,
    offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]] | None = None,
) -> AgentDetails:
    """Build AgentDetails from a discovered agent reference when the host is offline."""
    create_time = agent_ref.create_time or datetime(1970, 1, 1, tzinfo=timezone.utc)
    plugin_data = _compute_plugin_fields(offline_field_generators or {}, agent_ref, host_details)
    return AgentDetails(
        id=agent_ref.agent_id,
        name=agent_ref.agent_name,
        type=str(agent_ref.agent_type) if agent_ref.agent_type else "unknown",
        # CommandString is NonEmptyStr, so we cannot fall back to empty when
        # the discovery data lacks a command (e.g. a host we can't reach
        # surfaced via to_offline_host with no certified data).
        command=agent_ref.command or CommandString("(unknown)"),
        work_dir=agent_ref.work_dir or Path("/"),
        initial_branch=agent_ref.checked_out_branch_name,
        create_time=create_time,
        start_on_boot=agent_ref.start_on_boot,
        state=AgentLifecycleState.STOPPED,
        url=None,
        start_time=None,
        runtime_seconds=None,
        user_activity_time=None,
        agent_activity_time=None,
        idle_seconds=None,
        idle_mode=None,
        labels=agent_ref.labels,
        host=host_details,
        plugin=plugin_data,
    )


def _build_offline_host_and_agent_details(
    provider: "ProviderInstanceInterface",
    host_ref: DiscoveredHost,
    agent_refs: Sequence[DiscoveredAgent],
    offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]] | None,
    is_authentication_failure: bool = False,
) -> tuple[HostDetails, list[AgentDetails]]:
    """Build a host's details and agents from the provider's offline view, making no live host reads.

    The listing fallback for when a host's live detail collection cannot be
    completed -- whether it is unreachable or too slow to answer within its budget.
    Reads only persisted records via ``to_offline_host`` (no SSH), so it is cheap
    and cannot itself stall. For a non-authentication failure, lets the provider
    correct the offline-derived state from an out-of-band signal it has (e.g.
    docker's daemon reports the container is still running -> UNKNOWN rather than
    CRASHED) so a live host with a dead inner sshd is not misreported as offline.
    """
    resolved_offline_field_generators = offline_field_generators or {}
    host = provider.to_offline_host(host_ref.host_id)
    host_details, _ssh_activity = _build_host_details_from_host(host, host_ref, is_authentication_failure)
    if not is_authentication_failure:
        fallback_state = provider.get_connection_error_fallback_state(host_ref.host_id)
        if fallback_state is not None:
            host_details = host_details.model_copy_update(to_update(host_details.field_ref().state, fallback_state))
    agent_details_list = [
        build_agent_details_from_offline_ref(agent_ref, host_details, resolved_offline_field_generators)
        for agent_ref in agent_refs
    ]
    return host_details, agent_details_list


@contextmanager
def connected_host(
    provider: "ProviderInstanceInterface",
    host_id: HostId,
) -> Generator[HostInterface, None, None]:
    """Connect to a host and disconnect when done, releasing the connection."""
    host = provider.get_host(host_id)
    try:
        yield host
    finally:
        host.disconnect()


def _discover_agents_on_host(
    provider: "ProviderInstanceInterface",
    host_id: HostId,
    timeout_seconds: float | None = None,
) -> HostAgentsRead:
    """Discover agents on a host (and capture its SSH endpoint), disconnecting afterward.

    When ``timeout_seconds`` is set (the per-host-bounded discovery path), the
    host's reads are bounded by that wall-clock so a wedged host self-terminates
    its reads rather than hanging the (potentially abandoned) discovery thread.

    The SSH endpoint is read from the already-connected host (no extra connection) so the
    streaming discovery poller can re-emit it as a ``HOST_SSH_INFO`` event; it is ``None``
    for local hosts.
    """
    # FIXME: wrap this in a bounded retry (e.g. tenacity) so a *transient*
    # connection failure (timeout, connection refused, SSH banner read failure) is retried
    # here rather than immediately surfacing to the caller. The retry predicate
    # must NOT retry permanent failures (HostAuthenticationError / bad key) --
    # those should fail fast. This is the right layer for it: retrying here means
    # a brief network blip never reaches discover_hosts_and_agents' offline
    # fallback at all, which matters most for providers without an offline view
    # (e.g. SSH), where a transient blip would otherwise propagate as a
    # ProviderDiscoveryError.
    with connected_host(provider, host_id) as host:
        return _read_agents_and_ssh_info(provider, host, timeout_seconds)


def _read_agents_and_ssh_info(
    provider: "ProviderInstanceInterface",
    host: HostInterface,
    timeout_seconds: float | None,
) -> HostAgentsRead:
    """Read a host's agents and SSH endpoint over whatever connection the host holds, leaving it as it was."""
    agents = host.discover_agents(timeout_seconds=timeout_seconds)
    # A successful live read is the one moment discovery can heal the
    # provider's persisted agent store (e.g. records for agents created by
    # an in-container bootstrap, which the client-side persist path never
    # sees). Diff-gated, so this is free in the steady state.
    if isinstance(host, OnlineHostInterface):
        provider.heal_persisted_agent_data(host, agents, timeout_seconds=timeout_seconds)
    ssh_info = _ssh_info_from_host(host)
    # Published endpoints ride on the host's SSH info event, so they are only read
    # (one more file read over the open connection) for a host that has SSH info.
    published_endpoints = tuple(host.get_published_endpoints()) if ssh_info is not None else ()
    return HostAgentsRead(agents=tuple(agents), ssh_info=ssh_info, published_endpoints=published_endpoints)


def _discover_agents_on_host_with_offline_fallback(
    provider: "ProviderInstanceInterface",
    host_ref: DiscoveredHost,
    timeout_seconds: float | None = None,
) -> HostAgentsRead:
    """Discover a host's agents (and its SSH endpoint), falling back to the provider's offline view on connection error.

    The host was reachable enough to be discovered, but enumerating its agents
    over SSH failed (sshd crashed, SSH banner read failure, auth failure, ...). Rather than
    fail the whole provider, recover the host's agents from the provider's
    persisted/offline records so its agents stay visible. Mirrors the
    inline recovery in ``discover_hosts_and_agents``.

    ``timeout_seconds``, when set, bounds the online read (a per-host-timeout hit
    surfaces as ``HostConnectionError`` and lands in the offline fallback, which
    is itself bounded because it reads persisted records rather than the host).
    """
    try:
        return _discover_agents_on_host(provider, host_ref.host_id, timeout_seconds)
    except HostConnectionError as e:
        # Drop any cached per-host handle so the next cycle does not re-hit the
        # wedged connection, then recover the host's agents from the offline view.
        provider.on_connection_error(host_ref.host_id)
        logger.debug(
            "Falling back to offline agent enumeration for host {} ({}) after connection error: {}",
            host_ref.host_id,
            host_ref.host_name,
            e,
        )
        # A host that just failed to connect has no reachable SSH endpoint to emit (a
        # tunnel to it would fail anyway); recover its agents but report no SSH info.
        return HostAgentsRead(
            agents=tuple(provider.to_offline_host(host_ref.host_id).discover_agents()), ssh_info=None
        )


@pure
def _bounded_host_read_from_agents_read(host_ref: DiscoveredHost, host_read: HostAgentsRead) -> BoundedHostRead:
    return BoundedHostRead(
        host=host_ref,
        agents=host_read.agents,
        ssh_info=host_read.ssh_info,
        published_endpoints=host_read.published_endpoints,
    )


@pure
def bounded_result_from_agents_by_host(
    agents_by_host: Mapping[DiscoveredHost, Sequence[DiscoveredAgent]],
    host_ssh_infos: Sequence[tuple[HostId, SSHInfo]] = (),
    host_published_endpoints: Sequence[tuple[HostId, tuple[PublishedEndpoint, ...]]] = (),
) -> BoundedProviderDiscoveryResult:
    """Flatten a host->agents map into a BoundedProviderDiscoveryResult with no unknown items.

    Used by providers that batch host+agent discovery (and therefore cannot bound
    individual host reads): their whole discovery is bounded only by the
    provider-level error timeout, so nothing is marked UNKNOWN here.

    ``host_ssh_infos`` carries any per-host SSH endpoints the provider knows at discovery
    time, so the streaming poller can re-emit them as ``HOST_SSH_INFO`` events;
    ``host_published_endpoints`` carries the published endpoints emitted beside them.
    """
    hosts = tuple(agents_by_host.keys())
    agents = tuple(agent for agent_list in agents_by_host.values() for agent in agent_list)
    return BoundedProviderDiscoveryResult(
        hosts=hosts,
        agents=agents,
        host_ssh_infos=tuple(host_ssh_infos),
        host_published_endpoints=tuple(host_published_endpoints),
    )


def bounded_result_from_cached_hosts(
    provider: "ProviderInstanceInterface",
    agents_by_host: Mapping[DiscoveredHost, Sequence[DiscoveredAgent]],
) -> BoundedProviderDiscoveryResult:
    """A batch provider's discovery result, with each running host's SSH endpoint and published endpoints.

    Batch providers (vps, modal) read hosts in bulk without the per-host connection the base
    bounded path makes, so they can't capture SSH inline. This reads the (cheap, local) SSH
    endpoint off each RUNNING host's already-cached host object, and the host's published
    endpoints beside it, so the streaming poller can re-emit both in the host's ``HOST_SSH_INFO``
    event. A host whose object can't be read (not running, offline, or uncached) contributes
    nothing -- a tunnel to it would fail anyway. Providers that already have a cheaper source
    (imbue_cloud builds both straight from the lease) do not need this.
    """
    host_ssh_infos: list[tuple[HostId, SSHInfo]] = []
    host_published_endpoints: list[tuple[HostId, tuple[PublishedEndpoint, ...]]] = []
    for host in agents_by_host:
        if host.host_state != HostState.RUNNING:
            continue
        try:
            host_obj = provider.get_host(host.host_id)
        except (MngrError, OSError) as e:
            logger.debug("Skipping SSH info for host {}: {}", host.host_id, e)
            continue
        ssh_info = _ssh_info_from_host(host_obj)
        if ssh_info is None:
            continue
        host_ssh_infos.append((host.host_id, ssh_info))
        try:
            published_endpoints = tuple(host_obj.get_published_endpoints())
        except (MngrError, OSError) as e:
            logger.debug("Skipping published endpoints for host {}: {}", host.host_id, e)
            continue
        if published_endpoints:
            host_published_endpoints.append((host.host_id, published_endpoints))
    return bounded_result_from_agents_by_host(
        agents_by_host, host_ssh_infos=host_ssh_infos, host_published_endpoints=host_published_endpoints
    )


def _set_bounded_host_read_future(
    read_host: Callable[[], BoundedHostRead],
    future: "Future[BoundedHostRead]",
) -> None:
    """Run one host's read on a daemon thread, recording the outcome on ``future``.

    Captures the expected discovery failure modes onto the future so a failed
    host can be treated as UNKNOWN rather than crashing the poll.
    """
    try:
        host_read = read_host()
    except (MngrError, OSError) as e:
        future.set_exception(e)
    else:
        future.set_result(host_read)


class HostDiscoveryReadRegistry(MutableModel):
    """Holds in-flight per-host discovery reads so a wedged host is not re-read every poll.

    A long-lived registry (owned by a provider's discovery poller) that maps a
    host to the ``Future`` of its currently-running bounded read. When a poll finds
    a host whose prior read is still in flight, it reuses that future instead of
    spawning a second read, bounding accumulation to at most one abandoned read per
    host. A per-call (fresh) registry is used for one-shot discovery, where there is
    nothing to carry across polls. The poller's between-poll re-reads of known hosts
    share the registry with its full polls, so a host is never read twice at once.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    future_by_host_id: dict[HostId, "Future[BoundedHostRead]"] = Field(
        default_factory=dict, description="In-flight per-host read futures, keyed by host id"
    )
    started_at_by_host_id: dict[HostId, float] = Field(
        default_factory=dict, description="Monotonic clock reading at which each in-flight read was started"
    )

    def start_read(
        self,
        cg: ConcurrencyGroup,
        host_id: HostId,
        read_host: Callable[[], BoundedHostRead],
    ) -> "Future[BoundedHostRead]":
        """Run one host's read on its own daemon thread and record it as in flight.

        ``read_host`` must itself bound its commands, so that an abandoned read
        self-terminates.
        """
        host_future: Future[BoundedHostRead] = Future()
        self.future_by_host_id[host_id] = host_future
        self.started_at_by_host_id[host_id] = time.monotonic()
        start_mngr_thread(
            concurrency_group=cg,
            target=_set_bounded_host_read_future,
            args=(read_host, host_future),
            daemon=True,
            is_checked=False,
            name=f"discover_host_{host_id}",
            # A read that crashes with an unexpected exception (the thread logs it) still
            # resolves its future, so the next poll reads the host again rather than
            # skipping it as still in flight.
            on_failure=host_future.set_exception,
        )
        return host_future

    def forget_read(self, host_id: HostId) -> None:
        self.future_by_host_id.pop(host_id, None)
        self.started_at_by_host_id.pop(host_id, None)

    def in_flight_seconds(self, host_id: HostId) -> float:
        """How long the host's registered read has been running; zero for a host with none."""
        started_at = self.started_at_by_host_id.get(host_id)
        return 0.0 if started_at is None else time.monotonic() - started_at


def discover_hosts_within_per_host_timeout(
    provider_name: ProviderInstanceName,
    cg: ConcurrencyGroup,
    # Each host's read, which must itself bound its commands so an abandoned read self-terminates.
    read_host_by_host_id: Mapping[HostId, Callable[[], BoundedHostRead]],
    host_discovery_timeout_seconds: float,
    registry: HostDiscoveryReadRegistry | None,
) -> BoundedProviderDiscoveryResult:
    """Run each host's read on its own daemon thread, reporting any that miss the per-host timeout as unknown.

    A host whose read does not finish within ``host_discovery_timeout_seconds`` (or
    fails) is omitted from the result and reported in ``unknown_host_ids`` -- so one
    slow or wedged host cannot stall the whole provider's snapshot. The abandoned read
    keeps running (threads cannot be killed).

    ``registry`` carries in-flight per-host reads across polls: a host whose prior read is
    still running is *not* re-spawned, so at most one abandoned read exists per host at a
    time. A read younger than the host timeout (a between-poll re-read that is merely slow)
    is waited on and harvested like one this poll started; one that has outlived the
    timeout is skipped with a warning and the host stays UNKNOWN. When ``None`` (one-shot
    discovery), a fresh per-call registry is used, so there is no cross-poll state and
    every host is read.
    """
    active_registry = registry if registry is not None else HostDiscoveryReadRegistry()

    # Decide, per host, whether to spawn a fresh read or reuse an in-flight one from a prior poll.
    future_by_host_id: dict[HostId, Future[BoundedHostRead]] = {}
    skipped_unknown_host_ids: list[HostId] = []
    for host_id, read_host in read_host_by_host_id.items():
        in_flight = active_registry.future_by_host_id.get(host_id)
        if in_flight is None:
            future_by_host_id[host_id] = active_registry.start_read(cg, host_id, read_host)
            continue
        in_flight_seconds = active_registry.in_flight_seconds(host_id)
        if not in_flight.done() and in_flight_seconds >= host_discovery_timeout_seconds:
            # A prior read for this host has outlived the per-command timeout, which should
            # essentially never happen, so warn loudly -- it is a precise "host wedged past
            # its timeout" alarm. Do not spawn a second read; the host is UNKNOWN this poll
            # (its state is retained by the consumer).
            logger.warning(
                "Skipped discovery for host {} on provider {}: prior read still in flight "
                "(host wedged past its {:.0f}s timeout)",
                host_id,
                provider_name,
                host_discovery_timeout_seconds,
            )
            skipped_unknown_host_ids.append(host_id)
            continue
        # A prior read finished (possibly late), or is still within its timeout: harvest it
        # this poll as if it were this poll's own. The harvest loop below clears it so the
        # next poll starts a fresh read.
        if not in_flight.done():
            logger.debug(
                "Adopted the in-flight read of host {} on provider {} (running for {:.1f}s)",
                host_id,
                provider_name,
                in_flight_seconds,
            )
        future_by_host_id[host_id] = in_flight

    # Wait once, up to the per-host budget, for every host's read to finish.
    wait(list(future_by_host_id.values()), timeout=host_discovery_timeout_seconds)

    discovered_hosts: list[DiscoveredHost] = []
    discovered_agents: list[DiscoveredAgent] = []
    host_ssh_infos: list[tuple[HostId, SSHInfo]] = []
    host_published_endpoints: list[tuple[HostId, tuple[PublishedEndpoint, ...]]] = []
    unknown_host_ids: list[HostId] = []
    for host_id, host_future in future_by_host_id.items():
        # A host that did not finish in time, or whose read failed, is unknown
        # (not gone): the consumer retains its previously-known state.
        if not host_future.done() or host_future.exception() is not None:
            unknown_host_ids.append(host_id)
            # A read that finished (with an exception) is cleared so the next poll retries
            # it fresh; a still-running read is kept so the next poll does not re-spawn it.
            if host_future.done():
                active_registry.forget_read(host_id)
            continue
        host_read = host_future.result()
        discovered_hosts.append(host_read.host)
        discovered_agents.extend(host_read.agents)
        # Carry the host's SSH endpoint so the streaming poller re-emits it as HOST_SSH_INFO.
        if host_read.ssh_info is not None:
            host_ssh_infos.append((host_id, host_read.ssh_info))
        if host_read.published_endpoints:
            host_published_endpoints.append((host_id, host_read.published_endpoints))
        active_registry.forget_read(host_id)

    # Drop registry entries for hosts no longer discovered (e.g. destroyed while wedged)
    # so the registry stays bounded to currently-known hosts.
    stale_host_ids = [host_id for host_id in active_registry.future_by_host_id if host_id not in read_host_by_host_id]
    for host_id in stale_host_ids:
        active_registry.forget_read(host_id)

    return BoundedProviderDiscoveryResult(
        hosts=tuple(discovered_hosts),
        agents=tuple(discovered_agents),
        host_ssh_infos=tuple(host_ssh_infos),
        host_published_endpoints=tuple(host_published_endpoints),
        unknown_host_ids=tuple(skipped_unknown_host_ids) + tuple(unknown_host_ids),
    )


class ProviderInstanceInterface(MutableModel, ABC):
    """A ProviderInstance is a configured endpoint that creates and manages hosts.

    Each provider instance is created by a ProviderBackend.
    """

    name: ProviderInstanceName = Field(frozen=True, description="Name of this provider instance")
    host_dir: Path = Field(frozen=True, description="Base directory for mngr data on hosts managed by this instance")
    mngr_ctx: MngrContext = Field(frozen=True, repr=False, description="The mngr context")
    # Per-host live-agent-id sets from the last completed healing pass, so
    # steady-state discovery (unchanged live agents) never re-reads the
    # persisted store. See heal_persisted_agent_data.
    _healed_live_agent_ids_by_host_id: dict[HostId, frozenset[AgentId]] = PrivateAttr(default_factory=dict)

    # Capability Properties

    def get_host_name(self, style: HostNameStyle) -> HostName:
        """Generate a name for a new host.

        The default implementation auto-generates a name using the given style.
        Providers whose single host already exists (e.g. the local provider,
        whose host is named by its host record) should override this to return
        that host's name.
        """
        return generate_host_name(style)

    @property
    @abstractmethod
    def supports_snapshots(self) -> bool:
        """Whether this provider supports creating and managing host snapshots."""
        ...

    @property
    @abstractmethod
    def supports_shutdown_hosts(self) -> bool:
        """Whether this provider supports directly resuming hosts (*not* from a snapshot)."""
        ...

    @property
    @abstractmethod
    def supports_volumes(self) -> bool:
        """Whether this provider supports volume management."""
        ...

    @property
    @abstractmethod
    def supports_mutable_tags(self) -> bool:
        """Whether this provider supports modifying tags after host creation.

        Some providers (like Docker) store tags as immutable labels that cannot be
        changed after container creation. Others (like local) store tags in mutable
        files that can be updated at any time.
        """
        ...

    @abstractmethod
    def reset_caches(self) -> None:
        """Reset any internal caches held by this provider instance.

        Use this if you want to ensure that the provider fetches fresh data from the underlying infrastructure on the next operation."""
        ...

    # Core Lifecycle Methods

    @abstractmethod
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
    ) -> OnlineHostInterface:
        """Create and start a new host with the given name and configuration.

        If snapshot is provided, the host is created from the snapshot image
        instead of building a new one.

        ``published_ports`` are the guest ports the host's workload listens on; the
        provider publishes each the way it can and records the resulting host-side
        endpoints on the host (``get_published_endpoints``), or raises
        ``PublishedPortUnsupportedError`` before any resource exists when it cannot
        (``specs/published-ports/spec.md``).
        """
        ...

    @abstractmethod
    def stop_host(
        self,
        host: HostInterface | HostId,
        create_snapshot: bool = True,
        timeout_seconds: float = 60.0,
    ) -> None:
        """Stop a running host, optionally creating a snapshot before stopping."""
        ...

    @abstractmethod
    def start_host(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId | None = None,
    ) -> OnlineHostInterface:
        """Start a stopped host, optionally restoring from a specific snapshot."""
        ...

    @abstractmethod
    def destroy_host(self, host: HostInterface | HostId) -> None:
        """Permanently destroy a host.

        Providers that support snapshots should preserve snapshot records and
        mark the host as DESTROYED so that gc_snapshots can age-gate their
        deletion.

        Best-effort and aggregate-and-continue: attempts every teardown step and collects
        every real failure. Returns normally on full success or benign "already gone"
        outcomes (a resource that was already absent is not a failure); raises
        ``CleanupFailedGroup`` if any real infrastructure resource was left behind. See
        specs/cleanup-error-aggregation.md.
        """
        ...

    @abstractmethod
    def delete_host(self, host: HostInterface) -> None:
        """Permanently delete all records associated with a (destroyed) host."""
        ...

    @abstractmethod
    def on_connection_error(self, host_id: HostId) -> None:
        """Handle actions to take when a connection error occurs with a host."""
        ...

    def get_outer_ssh_port(self, host_id: HostId) -> int | None:
        """Port of the host's outer/management sshd, when distinct from the agent connection.

        Returns ``None`` by default (the agent connection from
        ``get_ssh_connection_info`` is the only SSH endpoint, or the host is
        local). Providers whose host has a separate outer/management sshd on a
        non-obvious port (e.g. a slice's VM-root sshd reached via a box-forwarded
        port) override this so ``mngr create --format json`` can report it.
        """
        return None

    def get_container_loopback_ssh_port(self, host_id: HostId) -> int | None:
        """Port at which the agent's container sshd is reachable from the *outer host's own loopback*.

        Distinct from the externally-routable port in ``get_ssh_connection_info``:
        that one is how a remote client reaches the container (e.g. a slice's
        box-forwarded port), whereas this is the port the container's sshd is
        published on from the outer host's perspective (``127.0.0.1:<port>`` on
        the VPS/VM). The two coincide for a plain docker-on-VPS host but differ
        for a slice, where the container is published in the VM on a fixed port
        while reached from outside via a box-forwarded port.

        Returns ``None`` by default, meaning the externally-routable port is also
        the outer-host-loopback port (callers fall back to that). Providers whose
        topology splits publish from connect (e.g. imbue_cloud slices) override
        this so a service running *on the outer host* that still has to
        reverse-tunnel into the container (the VPS-resident latchkey gateway, for
        a container that predates its docker-bridge route) does so on the
        correct port.
        """
        return None

    def get_connection_error_fallback_state(self, host_id: HostId) -> HostState | None:
        """State to report for a host whose inner-SSH agent enumeration just failed.

        Consulted from the ``HostConnectionError`` fallback in
        ``get_host_and_agent_details``. Returns ``None`` to keep the default
        offline-state derivation (``OfflineHost.get_state()``, which yields
        ``CRASHED`` for a shutdown-capable provider with no recorded stop
        reason). A provider that can confirm out-of-band -- without inner SSH --
        that the host is actually still up returns a non-offline state (e.g.
        ``HostState.UNKNOWN``) so a live host with a dead inner sshd is
        not misreported as offline. Only consulted for non-authentication
        connection failures, since an authentication failure (a rejected
        credential or an unverifiable host key -- conditions a restart cannot
        fix) already maps to ``UNAUTHENTICATED``.
        """
        return None

    # returns (outer_host_public_key, container_host_public_key)
    def get_ssh_host_public_keys(self, host_id: HostId) -> tuple[str | None, str | None]:
        """The host's outer (VPS/VM-root) and container sshd host public keys, when known.

        Returns ``(None, None)`` by default. Providers that generate the host's
        sshd host keys at bake time (so the public keys are deterministically
        known, not scanned) override this so ``mngr create --format json`` can
        report them and downstream tooling can pin them for strict host-key
        checking.
        """
        return (None, None)

    @abstractmethod
    def get_max_destroyed_host_persisted_seconds(self) -> float:
        """
        Returns the number of seconds that a host is allowed to be in DESTROYED state.
        After this all associated data will be permanently deleted.
        """
        ...

    @abstractmethod
    def get_min_online_host_age_seconds(self) -> float:
        """Return the minimum age (in seconds) before GC will destroy an online host with no agents."""
        ...

    # Discovery Methods

    @abstractmethod
    def get_host(
        self,
        host: HostId | HostName,
    ) -> HostInterface:
        """Retrieve a host by its ID or name, raising HostNotFoundError if not found."""
        ...

    @abstractmethod
    def to_offline_host(self, host_id: HostId) -> HostInterface:
        """Return an offline representation of the given host for use when it is unreachable."""
        ...

    @abstractmethod
    def discover_hosts(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> list[DiscoveredHost]:
        """Discover all hosts managed by this provider instance."""
        ...

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        """Load hosts from this provider and fetch agent references for each host.

        Returns a mapping from DiscoveredHost to the list of DiscoveredAgents on that host.
        Providers may override this to optimize data fetching (e.g. by reading all
        host and agent data in parallel from a shared volume instead of SSH-ing into
        each host individually).

        The default implementation calls discover_hosts() and then discover_agents()
        on each host in parallel.
        """
        logger.trace("Loading hosts from provider {}", self.name)
        host_refs = self.discover_hosts(cg=cg, include_destroyed=include_destroyed)
        logger.trace("Loaded {} host(s) from provider {}", len(host_refs), self.name)

        future_by_host_ref: dict[DiscoveredHost, Future[HostAgentsRead]] = {}
        with mngr_executor(parent_cg=cg, name=f"load_agents_{self.name}", max_workers=32) as executor:
            for host_ref in host_refs:
                future_by_host_ref[host_ref] = executor.submit(
                    _discover_agents_on_host,
                    self,
                    host_ref.host_id,
                )

        results: dict[DiscoveredHost, list[DiscoveredAgent]] = {}
        for host_ref, future in future_by_host_ref.items():
            try:
                # This batch path is used by ``mngr list``, which sources SSH info separately
                # (via ``get_host_and_agent_details``), so the captured endpoint is unused here.
                results[host_ref] = list(future.result().agents)
            except HostConnectionError as e:
                # The host was reachable enough to be discovered, but enumerating
                # its agents failed (sshd crashed, SSH banner read failure, auth failure,
                # ...). Rather than let that bubble up to
                # _construct_and_discover_for_provider -- which records a
                # per-provider error and reports agents=[] / hosts=[] for the
                # WHOLE provider, making every agent on it unreachable via
                # mngr_forward -- recover the host's agents from the provider's
                # offline view.
                #
                # First mirror get_host_and_agent_details' on_connection_error
                # call so providers that cache per-host state (docker's container
                # cache, modal/lima/vps_docker host caches) drop the wedged entry;
                # otherwise the next discovery cycle keeps re-hitting the stale
                # handle.
                self.on_connection_error(host_ref.host_id)
                # The offline view recovers the host's persisted records: a docker
                # container that is RUNNING but whose sshd has died still exposes
                # its agent records via the docker daemon (labels + on-host-volume
                # data), so its agents stay visible -- matching the behavior of
                # a fully-stopped container.
                #
                # Any provider whose hosts can raise HostConnectionError is assumed
                # to implement to_offline_host: the local provider never opens a
                # connection (so it never reaches here), and every remote provider
                # persists host/agent state. If to_offline_host nonetheless fails
                # (no offline view, or no persisted record for a host we just
                # discovered), that signals a broken invariant / corrupt state, so
                # we let it propagate rather than masking it as an empty agent list.
                offline_agents = self.to_offline_host(host_ref.host_id).discover_agents()
                logger.debug(
                    "Falling back to offline agent enumeration for host {} ({}) after connection error: {}",
                    host_ref.host_id,
                    host_ref.host_name,
                    e,
                )
                results[host_ref] = offline_agents
        return results

    def discover_host_and_agents(
        self,
        cg: ConcurrencyGroup,
        host_id: HostId,
    ) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        """Read one host and its agents, as ``discover_hosts_and_agents`` would report them, without reading the others' agents.

        Raises ``HostNotFoundError`` when discovery would not report the host. The
        default takes the host from ``discover_hosts``, so it is visible exactly when
        discovery would show it, and reads only that host's agents, with the same
        offline fallback discovery uses. Providers whose ``discover_hosts`` connects to
        every host should override it.
        """
        for host_ref in self.discover_hosts(cg=cg, include_destroyed=False):
            if host_ref.host_id == host_id:
                host_read = _discover_agents_on_host_with_offline_fallback(self, host_ref)
                return host_ref, list(host_read.agents)
        raise HostNotFoundError(self.name, host_id)

    def read_host_agents_for_bounded_discovery(
        self,
        host_ref: DiscoveredHost,
        timeout_seconds: float,
    ) -> HostAgentsRead:
        """Read one host's agents and SSH endpoint (with offline fallback) for the per-host-bounded discovery path.

        A seam used by ``discover_hosts_and_agents_within_timeouts``: each host's read
        runs through this method on its own daemon thread so a slow host can be
        abandoned. ``timeout_seconds`` bounds each of the host's reads so an abandoned
        thread self-terminates rather than running forever. The SSH endpoint (``None`` for
        local hosts) lets the poller re-emit ``HOST_SSH_INFO``. Tests override it to inject
        a controllable per-host delay without a live host connection.
        """
        return _discover_agents_on_host_with_offline_fallback(self, host_ref, timeout_seconds)

    def discover_hosts_and_agents_within_timeouts(
        self,
        cg: ConcurrencyGroup,
        host_discovery_timeout_seconds: float,
        agent_discovery_timeout_seconds: float,
        include_destroyed: bool = False,
        registry: "HostDiscoveryReadRegistry | None" = None,
    ) -> BoundedProviderDiscoveryResult:
        """Discover this provider's hosts/agents, bounding each host's agent read by a timeout.

        A host whose agent read does not finish within ``host_discovery_timeout_seconds``
        (or fails) is omitted from the result and reported in ``unknown_host_ids`` -- so one
        slow or wedged host cannot stall the whole provider's snapshot. The abandoned read
        keeps running on a daemon thread (threads cannot be killed) but ``host_discovery_timeout_seconds``
        is threaded down as a per-command bound so it self-terminates instead of hanging forever.

        ``registry`` carries in-flight per-host reads across polls: a host whose prior read is
        still running is *not* re-spawned, so at most one abandoned read exists per host at a
        time. A read still within the host timeout (a between-poll re-read) is waited on and
        harvested as this poll's own; one that has outlived it is skipped with a warning. When
        ``None`` (one-shot discovery), a fresh per-call registry is used, so there is no
        cross-poll state and every host is read.

        The default per-host implementation bounds at host granularity, which already
        encompasses that host's agent enumeration, so ``agent_discovery_timeout_seconds`` is
        unused here (it exists for providers that read agents individually). Providers that
        read hosts and agents together override this: either to hand their own per-host reads
        to ``discover_hosts_within_per_host_timeout``, or to delegate to their batch
        ``discover_hosts_and_agents`` (bounded only by the provider-level error timeout).
        """
        host_ref_by_id = {
            host_ref.host_id: host_ref for host_ref in self.discover_hosts(cg=cg, include_destroyed=include_destroyed)
        }
        result = discover_hosts_within_per_host_timeout(
            provider_name=self.name,
            cg=cg,
            read_host_by_host_id={
                host_id: lambda host_ref=host_ref: self._read_host_for_bounded_discovery(
                    host_ref, host_discovery_timeout_seconds
                )
                for host_id, host_ref in host_ref_by_id.items()
            },
            host_discovery_timeout_seconds=host_discovery_timeout_seconds,
            registry=registry,
        )
        # A read harvested from an earlier poll carries that poll's listing of the host.
        return result.model_copy_update(
            to_update(result.field_ref().hosts, tuple(host_ref_by_id[host.host_id] for host in result.hosts))
        )

    def _read_host_for_bounded_discovery(self, host_ref: DiscoveredHost, timeout_seconds: float) -> BoundedHostRead:
        host_read = self.read_host_agents_for_bounded_discovery(host_ref, timeout_seconds)
        return _bounded_host_read_from_agents_read(host_ref, host_read)

    @property
    def supports_incremental_host_discovery(self) -> bool:
        """Whether one host this provider's last poll listed can be re-read on its own, without re-listing the provider.

        True for providers that read hosts one at a time, which is what the default
        bounded discovery does. Providers that read every host in one batched pass
        (and so cannot read one host any more cheaply than all of them) return False,
        and the streaming poller then re-reads nothing between its full polls.
        """
        return True

    def read_host_for_incremental_discovery(self, host_ref: DiscoveredHost, timeout_seconds: float) -> BoundedHostRead:
        """Re-read one host a prior poll listed, as that poll would have read it, without re-listing the provider.

        The streaming poller calls this between its full polls, on a faster cadence,
        for each host the last full poll listed as running, and emits per-host events
        for what changed. The read must be cheap enough to repeat every few seconds:
        it reuses whatever the provider cached about the host during the full poll
        and never re-enumerates the provider's hosts. Raises ``HostNotFoundError`` when
        the provider no longer knows the host, and ``HostConnectionError`` when the
        host cannot be read; either way the poller emits nothing for the host and
        leaves it to the next full poll, so a failed re-read never masquerades as a
        state change.

        The default reads the host live, as the bounded full poll does, with two
        differences. It leaves the host connected afterwards, so a provider that
        caches its host objects (docker, lima, ssh) answers the next re-read over the
        same SSH transport instead of a new handshake; only the full poll's read, which
        disconnects, renews the connection. And it has no offline fallback: an offline
        answer would be diffed against the last live listing, and every agent the
        persisted view lacks would be emitted as destroyed. The full poll still applies
        the fallback, so a host whose SSH is down keeps its agents listed from there.
        """
        host = self.get_host(host_ref.host_id)
        try:
            host_read = _read_agents_and_ssh_info(self, host, timeout_seconds)
        except HostConnectionError:
            # Close the dead connection and drop any cached per-host handle, as the
            # full poll's fallback does, so the next read dials afresh.
            host.disconnect()
            self.on_connection_error(host_ref.host_id)
            raise
        return _bounded_host_read_from_agents_read(host_ref, host_read)

    @abstractmethod
    def get_host_resources(self, host: HostInterface) -> HostResources:
        """Get CPU, memory, disk, and GPU resource information for a host."""
        ...

    def get_host_and_agent_details(
        self,
        host_ref: DiscoveredHost,
        agent_refs: Sequence[DiscoveredAgent],
        field_generators: Mapping[str, Mapping[str, Callable[[AgentInterface, OnlineHostInterface], Any]]]
        | None = None,
        # Field generators for offline agents, computing plugin fields from (DiscoveredAgent, HostDetails).
        offline_field_generators: Mapping[str, Mapping[str, Callable[[DiscoveredAgent, HostDetails], Any]]]
        | None = None,
        # Called when an error occurs for a specific agent or the host itself.
        # If the callback raises, the error propagates (ABORT semantics).
        # If it returns, the errored item is skipped (CONTINUE).
        # When None, errors fall back to offline data instead.
        on_error: Callable[[DiscoveredAgent | DiscoveredHost, BaseException], None] | None = None,
    ) -> tuple[HostDetails, list[AgentDetails]]:
        """Build HostDetails and AgentDetails for a host for listing.

        The default implementation connects to the host to collect data field-by-field.
        Providers can override this to collect all needed data in a single
        operation (e.g., one SSH command) instead of making many individual calls.
        """
        is_authentication_failure = False
        initial_host: HostInterface | None = None
        # Resolved before the try so the offline fallback (HostConnectionError) can use it too.
        resolved_offline_field_generators = offline_field_generators or {}
        try:
            host = self.get_host(host_ref.host_id)
            initial_host = host
            # this is inside the try block so that, if the host appears to be online but transitions to offline, we properly fall back to offline data
            host_details, ssh_activity = _build_host_details_from_host(host, host_ref, is_authentication_failure)

            # Get all agents on this host, and the tmux panes and processes their states are read from
            agents: list[AgentInterface] | None = None
            lifecycle_snapshot: HostLifecycleSnapshot | None = None
            transcript_updated_time_by_agent_id: dict[str, datetime] = {}
            if isinstance(host, OnlineHostInterface):
                agents = host.get_agents()
                lifecycle_snapshot = host.read_lifecycle_snapshot() if agents else None
                transcript_updated_time_by_agent_id = host.read_transcript_updated_time_by_agent_id() if agents else {}

            # Build AgentDetails for each agent on this host
            resolved_field_generators = field_generators or {}
            agent_details_list: list[AgentDetails] = []
            for agent_ref in agent_refs:
                try:
                    agent_details: AgentDetails | None = None
                    if agents is not None and isinstance(host, OnlineHostInterface):
                        # Find the agent in the list for running hosts
                        agent = next((a for a in agents if a.id == agent_ref.agent_id), None)
                        if agent is not None:
                            agent_details = _build_agent_details_from_online_agent(
                                agent,
                                host_details,
                                host,
                                ssh_activity,
                                resolved_field_generators,
                                lifecycle_snapshot,
                                transcript_updated_time_by_agent_id,
                            )
                        else:
                            # Agent was discovered but is no longer on the host
                            exception = AgentNotFoundOnHostError(agent_ref.agent_id, host_ref.host_id)
                            if on_error is not None:
                                on_error(agent_ref, exception)
                                continue
                            else:
                                logger.debug(
                                    "Agent {} not found on host {}, using offline data",
                                    agent_ref.agent_id,
                                    host_ref.host_id,
                                )

                    # If this host is offline, or if we failed to find the agent on the online host
                    if agent_details is None:
                        agent_details = build_agent_details_from_offline_ref(
                            agent_ref, host_details, resolved_offline_field_generators
                        )

                    agent_details_list.append(agent_details)
                except HostConnectionError:
                    # A connection failure means the whole host is unreachable,
                    # not just this one agent. Let it propagate to the outer
                    # ``except HostConnectionError`` handler, which clears the
                    # per-host connection cache and falls back to the offline
                    # view for every agent. (HostConnectionError is a MngrError
                    # subclass, so without this it would be swallowed per-agent.)
                    raise
                except MngrError as e:
                    if on_error is not None:
                        on_error(agent_ref, e)
                        # callback didn't raise, skip this agent
                    else:
                        logger.debug(
                            "Failed to build details for agent {} on host {}, using offline data: {}",
                            agent_ref.agent_id,
                            host_ref.host_id,
                            e,
                        )
                        agent_details_list.append(
                            build_agent_details_from_offline_ref(
                                agent_ref, host_details, resolved_offline_field_generators
                            )
                        )

        except HostConnectionError as e:
            self.on_connection_error(host_ref.host_id)
            logger.debug("Host {} unreachable, falling back to offline data: {}", host_ref.host_id, e)
            host_details, agent_details_list = _build_offline_host_and_agent_details(
                self,
                host_ref,
                agent_refs,
                offline_field_generators,
                is_authentication_failure=isinstance(e, HostAuthenticationError),
            )

        finally:
            if initial_host is not None:
                initial_host.disconnect()

        return host_details, agent_details_list

    # Snapshot Methods

    @abstractmethod
    def create_snapshot(
        self,
        host: HostInterface | HostId,
        name: SnapshotName | None = None,
    ) -> SnapshotId:
        """Create a snapshot of the host's current state and return its ID."""
        ...

    @abstractmethod
    def list_snapshots(
        self,
        host: HostInterface | HostId,
    ) -> list[SnapshotInfo]:
        """List all snapshots associated with a host."""
        ...

    @abstractmethod
    def delete_snapshot(
        self,
        host: HostInterface | HostId,
        snapshot_id: SnapshotId,
    ) -> None:
        """Delete a snapshot by its ID."""
        ...

    # Volume Methods

    @abstractmethod
    def list_volumes(self) -> list[VolumeInfo]:
        """List all volumes managed by this provider.

        Returns volumes with mngr- prefix in name or with mngr-managed tags.
        """
        ...

    @abstractmethod
    def delete_volume(self, volume_id: VolumeId) -> None:
        """Delete a volume.

        Raises MngrError if the volume can't be deleted. Implementations may
        silently succeed if the volume has already been deleted (idempotent).
        """
        ...

    def get_volume_for_host(self, host: HostInterface | HostId) -> HostVolume | None:
        """Get the host volume for a given host, if one exists.

        The host volume is a persistent volume that is mounted inside the
        host's sandbox and contains all data written to the host_dir. It is
        writable by untrusted code running in the sandbox.

        This is distinct from the provider's internal state volume, which is
        only accessed by mngr and contains trusted metadata.

        Returns None if the provider does not support host volumes or if
        no volume exists for the given host. Providers whose volume lookup is a
        lazy reference (e.g. Modal) confirm existence with a network probe here;
        callers that only need a reference and want to skip that probe should use
        :meth:`get_volume_reference_for_host`.
        """
        return None

    def get_volume_reference_for_host(self, host: HostInterface | HostId) -> HostVolume | None:
        """Return a host-volume *reference* without verifying it exists.

        Like :meth:`get_volume_for_host`, but skips any network existence probe:
        it returns a possibly-unverified reference (operations on a since-deleted
        volume fail at access time). Used by ``make_readable_offline_host`` to
        construct a readable offline host cheaply, with no per-host probe during
        host discovery.

        The default delegates to :meth:`get_volume_for_host` -- correct for
        providers that have no existence probe (their lookup is already cheap).
        Providers that *do* probe (Modal) override this to skip it.
        """
        return self.get_volume_for_host(host)

    # Garbage Collection Hooks

    def gc_provider_resources(self, dry_run: bool) -> list[ProviderResourceInfo]:
        """Reclaim orphaned provider-level cloud resources not attached to any live host.

        Default no-op. Providers whose create path can leave stray cloud resources
        behind override this to reclaim them at GC time -- e.g. Azure provisions a
        per-VM NIC + public IP before the VM and reserves them for 180s after a
        failed create, so they cannot be cleaned up synchronously and are instead
        reaped here. Called once per provider by ``mngr gc``; when ``dry_run`` is
        True, report what would be reclaimed without deleting anything. Returns the
        resources reclaimed (or, under dry-run, that would be).
        """
        return []

    # Host Mutation Methods

    @abstractmethod
    def get_host_tags(
        self,
        host: HostInterface | HostId,
    ) -> dict[str, str]:
        """Get all tags associated with a host as a key-value mapping."""
        ...

    @abstractmethod
    def set_host_tags(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        """Replace all tags on a host with the provided tags."""
        ...

    @abstractmethod
    def add_tags_to_host(
        self,
        host: HostInterface | HostId,
        tags: Mapping[str, str],
    ) -> None:
        """Add or update tags on a host without removing existing tags."""
        ...

    @abstractmethod
    def remove_tags_from_host(
        self,
        host: HostInterface | HostId,
        keys: Sequence[str],
    ) -> None:
        """Remove tags from a host by their keys."""
        ...

    @abstractmethod
    def rename_host(
        self,
        host: HostInterface | HostId,
        name: HostName,
    ) -> HostInterface:
        """Rename a host and return the updated host object."""
        ...

    # Connector Method

    @abstractmethod
    def get_connector(
        self,
        host: HostInterface | HostId,
    ) -> "PyinfraHost":
        """Get the pyinfra connector for executing operations on a host."""
        ...

    # Lifecycle Methods

    def close(self) -> None:
        """Clean up resources held by this provider instance.

        Providers that hold long-lived resources (like Modal app contexts) should
        override this method to release them. This method is called during shutdown
        via atexit handlers.

        The default implementation does nothing.
        """

    def list_persisted_agent_data_for_host(self, host_id: HostId) -> list[dict]:
        """List persisted agent data for a stopped host.

        Some providers (like Modal) persist agent state when hosts are stopped,
        allowing agent information to be retrieved even when the host is not running.

        Each dict in the returned list should contain at minimum an 'id' field with
        the agent ID. Returns an empty list if no persisted data exists or the
        provider doesn't support this feature.
        """
        return []

    def persist_agent_data(self, host_id: HostId, agent_data: Mapping[str, object]) -> None:
        """Persist agent data to external storage.

        Called when an agent is created or its data.json is updated. Providers
        that support persistent agent state (like Modal) should override this
        to write the agent data to their storage backend.

        The default implementation is a no-op for providers that don't need this.
        """

    def remove_persisted_agent_data(self, host_id: HostId, agent_id: AgentId) -> None:
        """Remove persisted agent data from external storage.

        Called when an agent is destroyed. Providers that support persistent
        agent state (like Modal) should override this to remove the agent data
        from their storage backend.

        The default implementation is a no-op for providers that don't need this.
        """

    @property
    def is_agent_data_persistence_supported(self) -> bool:
        """Whether this provider persists agent data for offline listing.

        Providers that override the persisted-agent-data hooks
        (``persist_agent_data``, ``remove_persisted_agent_data`` and
        ``list_persisted_agent_data_for_host``) should return True so
        discovery-time healing keeps the persisted store in sync with each
        host's live agents. The default False keeps healing a no-op.
        """
        return False

    def heal_persisted_agent_data(
        self,
        host: OnlineHostInterface,
        live_agents: Sequence[DiscoveredAgent],
        timeout_seconds: float | None = None,
    ) -> None:
        """Reconcile the persisted agent store with a host's live agent listing.

        ``persist_agent_data`` is only invoked by the client-side mngr process
        that creates or edits an agent, so agents created *inside* the host
        (e.g. by an in-container bootstrap running ``mngr create`` against its
        local provider) never reach the provider's persisted store -- any
        offline listing then structurally misses them. Called by discovery
        after a successful live agent read: persists live agents missing from
        the store and removes records whose agents no longer exist.

        Best-effort and diff-gated: when the live agent id set matches the last
        healed set for this host, no store read happens at all, so steady-state
        discovery stays read-only. Expected failure shapes (``MngrError``,
        ``OSError``) are logged and swallowed so an environmental hiccup in
        healing does not break discovery; anything else (a programming bug, a
        raw provider-SDK error) still surfaces.

        ``timeout_seconds`` bounds the pass's own live re-read the same way the
        caller's listing was bounded (the per-host-bounded discovery path must
        stay bounded through healing too).
        """
        if not self.is_agent_data_persistence_supported:
            return
        live_agent_ids = frozenset(agent.agent_id for agent in live_agents)
        if self._healed_live_agent_ids_by_host_id.get(host.id) == live_agent_ids:
            return
        try:
            self._reconcile_persisted_agent_data(host, live_agent_ids, timeout_seconds)
        except (MngrError, OSError) as e:
            logger.warning("Skipped persisted-agent healing for host {}: {}", host.id, e)

    def _reconcile_persisted_agent_data(
        self,
        host: OnlineHostInterface,
        live_agent_ids: frozenset[AgentId],
        timeout_seconds: float | None,
    ) -> None:
        """Apply one healing pass; see :meth:`heal_persisted_agent_data`.

        Deletion safety relies on strict ordering: read the persisted store,
        probe the host lock, then re-read the live listing, and only delete
        records absent from that *post-probe* listing. An in-flight create
        holds the host lock across both its persisted write and its on-host
        state write, so a held lock means "someone is mutating -- retry next
        pass", and a free lock means any record without a matching live agent
        in the post-probe listing is genuinely orphaned (its create crashed or
        its agent is gone).
        """
        persisted_agent_ids: set[AgentId] = set()
        for record in self.list_persisted_agent_data_for_host(host.id):
            record_id = record.get("id")
            if not record_id:
                # persist_agent_data implementations refuse id-less data, so such
                # a record is corrupt; healing can never reconcile or remove it,
                # and a silent skip would leave it lingering with no signal.
                logger.warning("Ignoring persisted agent record without an id field on host {}", host.id)
                continue
            try:
                persisted_agent_ids.add(AgentId(str(record_id)))
            except ValueError:
                logger.warning("Ignoring persisted agent record with malformed id {!r} on host {}", record_id, host.id)

        missing_agent_ids = live_agent_ids - persisted_agent_ids
        stale_agent_ids = persisted_agent_ids - live_agent_ids
        if not missing_agent_ids and not stale_agent_ids:
            self._healed_live_agent_ids_by_host_id[host.id] = live_agent_ids
            return

        # A held lock means a create/start/gc (possibly running inside the
        # host) is mutating agent state right now; skip without caching so the
        # next discovery pass retries.
        if host.is_lock_held():
            logger.debug("Skipped persisted-agent healing for host {}: host lock is held", host.id)
            return

        # Re-read the live listing after the probe: a create that finished
        # before the probe released the lock only after its on-host state write
        # completed, so its agent is guaranteed to appear here. The decisions
        # below are recomputed against this post-probe listing (not the
        # pre-probe one) so the store ends up consistent with exactly the set
        # that gets cached -- otherwise an agent that appeared (or vanished)
        # between the two listings would never be healed, because the next
        # pass's live listing would match the cache and skip.
        fresh_agent_by_id = {agent.agent_id: agent for agent in host.discover_agents(timeout_seconds=timeout_seconds)}
        fresh_agent_ids = frozenset(fresh_agent_by_id)

        for agent_id in sorted(fresh_agent_ids - persisted_agent_ids):
            fresh_agent = fresh_agent_by_id[agent_id]
            if not fresh_agent.certified_data.get("id"):
                # persist_agent_data implementations refuse data without an id,
                # so skip -- but loudly, or the agent silently never reaches the
                # persisted store (the healed-set cache masks the skip afterward).
                logger.warning(
                    "Not persisting live agent {} on host {}: its certified data has no id field", agent_id, host.id
                )
                continue
            logger.debug("Healing persisted store: persisting live agent {} on host {}", agent_id, host.id)
            self.persist_agent_data(host.id, dict(fresh_agent.certified_data))

        for agent_id in sorted(persisted_agent_ids - fresh_agent_ids):
            logger.debug(
                "Healing persisted store: removing orphaned record for agent {} on host {}", agent_id, host.id
            )
            self.remove_persisted_agent_data(host.id, agent_id)

        self._healed_live_agent_ids_by_host_id[host.id] = fresh_agent_ids

    # Outer Host Access

    def outer_host_id_for(self, host_id: HostId) -> str | None:
        """Return a stable identifier for the actual outer host of ``host_id``.

        Used by ``mngr exec --outer`` to dedup *before* opening any
        connections: two inner hosts whose ``outer_host_id_for`` returns the
        same string are guaranteed to share the same outer machine. For
        example, all docker containers on the same daemon share one outer
        and should produce the same id; each VPS-Docker instance has its
        own outer (per VPS IP).

        Returns ``None`` when this provider has no accessible outer (e.g.
        modal sandboxes, the local provider, the ssh provider, or
        docker-over-tcp daemons). Raises ``HostNotFoundError`` for unknown ids.

        The id is for grouping only and should be cheap to compute (no SSH
        connection). Providers that override ``outer_host_for`` MUST also
        override this method to return a non-None id so the dedup logic
        works.

        The default implementation returns ``None`` (consistent with the
        default ``outer_host_for`` returning ``None``).
        """
        return None

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        """Open the outer host for the inner host with the given id.

        Yields an ``OuterHostInterface`` for the underlying machine that hosts
        the inner host (container/sandbox), or ``None`` when no outer host is
        accessible (e.g. modal sandboxes, the local provider, the ssh provider,
        or docker-over-tcp daemons).

        Raises ``HostNotFoundError`` if the given ``host_id`` is unknown to this
        provider. Outer-host construction is a pure function of (provider,
        host_id) and does not depend on the inner host being reachable.

        Each ``with`` entry produces a fresh outer-host instance and a fresh
        SSH connection (when applicable); the connection is closed on exit.

        The default implementation yields ``None``. Providers that have an
        accessible outer host override this method (and ``outer_host_id_for``).
        """
        yield None
