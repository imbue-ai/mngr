import json
import sys
import threading
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from threading import Lock
from typing import Annotated
from typing import Any
from typing import Final
from typing import Literal

from loguru import logger
from pydantic import ConfigDict
from pydantic import Discriminator
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import TypeAdapter
from pydantic import ValidationError

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.event_envelope import EventEnvelope
from imbue.imbue_common.event_envelope import EventId
from imbue.imbue_common.event_envelope import EventSource
from imbue.imbue_common.event_envelope import IsoTimestamp
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import cleanup_old_rotated_files
from imbue.imbue_common.logging import format_nanosecond_iso_timestamp
from imbue.imbue_common.logging import generate_log_event_id
from imbue.imbue_common.logging import generate_rotation_timestamp
from imbue.imbue_common.logging import rotation_lock
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.api.discovery_reconciliation import RemovedItemDecision
from imbue.mngr.api.discovery_reconciliation import classify_removed_item
from imbue.mngr.api.discovery_reconciliation import is_intervening_event
from imbue.mngr.api.discovery_reconciliation import parse_event_timestamp
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import discovered_host_size_from_resources
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.utils.file_watch import DirectoryWatchGroup
from imbue.mngr.utils.file_watch import WATCHED_TAIL_FALLBACK_POLL_SECONDS
from imbue.mngr.utils.file_watch import start_event_forwarder
from imbue.mngr.utils.jsonl_warn import MalformedJsonLineWarner
from imbue.mngr.utils.jsonl_warn import iter_decoded_lines_from_offset
from imbue.mngr.utils.jsonl_warn import split_complete_lines_from_bytes
from imbue.mngr.utils.ssh import build_ssh_connect_command

DISCOVERY_EVENT_SOURCE: Final[EventSource] = EventSource("mngr/discovery")


class DiscoveryEventType(UpperCaseStrEnum):
    """Type of discovery event."""

    AGENT_DISCOVERED = auto()
    HOST_DISCOVERED = auto()
    AGENT_DESTROYED = auto()
    HOST_DESTROYED = auto()
    # DEPRECATED: the historical global "snapshot of all agents/hosts from one
    # all-providers discovery scan", emitted by the now-removed run_discovery_stream
    # and mngr list side-effect. Superseded by DISCOVERY_PROVIDER. No longer
    # produced, but kept (do not delete) so historical on-disk discovery logs that
    # contain DISCOVERY_FULL lines still parse into the legacy reset semantics
    # (_replay_discovery_events_into_maps treats them as a back-compat reset)
    # instead of being skipped as unknown-type lines with a warning.
    DISCOVERY_FULL = auto()
    # A snapshot of a single provider's agents/hosts. Each provider is discovered on
    # its own decoupled loop and emits its own snapshot, so a slow/hung provider
    # cannot block any other provider. Supersedes DISCOVERY_FULL.
    DISCOVERY_PROVIDER = auto()
    HOST_SSH_INFO = auto()
    DISCOVERY_ERROR = auto()


class AgentDiscoveryEvent(EventEnvelope):
    """A discovery event recording a single agent state change."""

    type: Literal[DiscoveryEventType.AGENT_DISCOVERED] = DiscoveryEventType.AGENT_DISCOVERED  # ty: ignore[incompatible-attribute-override]
    agent: DiscoveredAgent = Field(description="The discovered agent data")


class HostDiscoveryEvent(EventEnvelope):
    """A discovery event recording a single host state change."""

    type: Literal[DiscoveryEventType.HOST_DISCOVERED] = DiscoveryEventType.HOST_DISCOVERED  # ty: ignore[incompatible-attribute-override]
    host: DiscoveredHost = Field(description="The discovered host data")


class AgentDestroyedEvent(EventEnvelope):
    """A discovery event recording that an agent was destroyed."""

    type: Literal[DiscoveryEventType.AGENT_DESTROYED] = DiscoveryEventType.AGENT_DESTROYED  # ty: ignore[incompatible-attribute-override]
    agent_id: AgentId = Field(description="ID of the destroyed agent")
    host_id: HostId = Field(description="ID of the host the agent was on")


class HostDestroyedEvent(EventEnvelope):
    """A discovery event recording that a host was destroyed."""

    type: Literal[DiscoveryEventType.HOST_DESTROYED] = DiscoveryEventType.HOST_DESTROYED  # ty: ignore[incompatible-attribute-override]
    host_id: HostId = Field(description="ID of the destroyed host")
    agent_ids: tuple[AgentId, ...] = Field(description="IDs of agents that were on the host")


class PersistedProviderInstanceConfig(ProviderInstanceConfig):
    """The provider configuration fields carried inside persisted discovery events.

    ``ProviderInstanceConfig`` itself must stay strict (``extra="forbid"``): it
    also parses user-authored settings.toml, where an unknown field is a typo
    that must surface. This subclass carries the identical fields but tolerates
    unknown (future, additive) fields, because discovery events are re-read
    from a shared on-disk log that newer program versions also write -- see
    EventEnvelope for the full rationale.
    """

    model_config = ConfigDict(extra="ignore")


class DiscoveredProvider(FrozenModel):
    """A provider instance that successfully loaded during discovery.

    A provider appears here when ``get_provider_instance(...)`` succeeded
    (construction only). It may still have failed to enumerate any of its
    hosts -- per-host failures continue to log at warning rather than being
    surfaced on the snapshot. Providers whose construction failed end up in
    ``FullDiscoverySnapshotEvent.error_by_provider_name`` instead.
    """

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    provider_name: ProviderInstanceName = Field(description="Name of the provider instance")
    # Typed as the persisted (base-fields-only, forward-tolerant) config class
    # so subclass-specific fields are dropped on serialization. Consumers
    # (e.g. minds' providers panel) only need the base fields and shouldn't
    # see plugin-internal config details.
    config: PersistedProviderInstanceConfig = Field(description="The provider's base configuration data")


# The type name a provider's snapshot carries when its discovery ran past its
# timeout rather than failing.
PROVIDER_DISCOVERY_TIMEOUT_ERROR_TYPE_NAME: Final[str] = "ProviderDiscoveryTimeoutError"


class DiscoveryError(FrozenModel):
    """An error encountered during discovery, attributed to a provider."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale. (The addition of
    # traceback_text below is precisely what wedged v0.3.11 clients before
    # this tolerance existed.)
    model_config = ConfigDict(extra="ignore")

    type_name: str = Field(description="The type name of the exception (e.g. 'RuntimeError')")
    message: str = Field(description="The error message")
    provider_name: ProviderInstanceName = Field(description="The provider instance associated with the error")
    # Without this a provider outage is undiagnosable after the fact: the snapshot is the
    # only durable record of the failure (nothing logs a traceback around it), and a
    # message alone can be useless -- an OSError raised without a filename serializes to
    # a bare "[Errno 2] No such file or directory", which names neither the file nor the
    # code that opened it. Optional so replayed snapshots written before this field
    # existed still parse.
    traceback_text: str | None = Field(
        default=None, description="Formatted traceback of the exception, when one was available"
    )
    # A provider that cannot be reached for want of credentials knows the command that
    # fixes it (``ProviderUnavailableError.short_remediation``); carrying it here lets a
    # consumer show the fix without parsing the message. Optional so replayed snapshots
    # written before this field existed still parse.
    remediation: str | None = Field(
        default=None, description="The concise next step the provider named for this error, when it named one"
    )


class FullDiscoverySnapshotEvent(EventEnvelope):
    """DEPRECATED legacy global snapshot of all agents/hosts from one all-providers scan.

    Historically emitted on every discovery poll by ``run_discovery_stream`` and the
    ``mngr list`` side-effect, before discovery became per-provider. Superseded by
    :class:`ProviderDiscoverySnapshotEvent`: a single hung provider could stall this
    whole-world snapshot, which is exactly what per-provider discovery fixes.

    No longer produced. Kept (do NOT delete) only so historical on-disk discovery
    logs that still contain ``DISCOVERY_FULL`` lines continue to parse into the
    legacy reset semantics -- without this class, those lines would be skipped as
    unknown-type lines (with a warning) by :func:`parse_discovery_event_line`.
    The shared :class:`DiscoveryStateAggregator` ignores this event type, and
    :func:`_replay_discovery_events_into_maps` tolerates it as a back-compat reset.
    """

    type: Literal[DiscoveryEventType.DISCOVERY_FULL] = DiscoveryEventType.DISCOVERY_FULL  # ty: ignore[incompatible-attribute-override]
    agents: tuple[DiscoveredAgent, ...] = Field(description="All discovered agents")
    hosts: tuple[DiscoveredHost, ...] = Field(description="All discovered hosts")
    providers: tuple[DiscoveredProvider, ...] = Field(
        default=(),
        description="All providers whose construction succeeded during this discovery scan",
    )
    error_by_provider_name: dict[ProviderInstanceName, DiscoveryError] = Field(
        default_factory=dict,
        description=(
            "Errors keyed by provider name for providers whose discovery raised "
            "(e.g. auth, network, or total-API-failure during discover_hosts_and_agents)"
        ),
    )


class DiscoveryObserver(FrozenModel):
    """A discovery observer run: when it started and every provider it polls."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    started_at: datetime = Field(description="When the observer started")
    polled_provider_names: tuple[ProviderInstanceName, ...] = Field(
        description="Every provider the observer polls; each writes at least one snapshot per run"
    )


class ProviderDiscoverySnapshotEvent(EventEnvelope):
    """A snapshot of one provider's agents and hosts from a single discovery poll.

    Will supersede :class:`FullDiscoverySnapshotEvent` once every consumer migrates
    (both currently coexist). Each provider is discovered on its own decoupled loop
    and emits its own snapshot independently, so a slow or hung provider cannot delay
    any other provider's discovery.

    A snapshot is authoritative *only* for ``provider_name`` -- it says nothing
    about any other provider's agents or hosts, so a consumer must scope its
    "what disappeared" diff to this provider's prior agents/hosts only.

    ``error`` is set when this provider's discovery raised this poll; its
    previously-known agents/hosts MUST be retained by consumers (their state is
    unknown, not gone). ``unknown_host_ids`` / ``unknown_agent_ids`` mark items
    whose individual read exceeded the per-host / per-agent sub-provider timeout:
    their state is explicitly unknown, distinct from being destroyed (absent from
    the snapshot) or from a fully-errored provider.

    ``discovery_started_at`` / ``discovery_finished_at`` bound the wall-clock span
    during which this provider's state was read. A consumer must NOT let this
    snapshot overwrite an item whose own state-change / destroy event was observed
    at or after ``discovery_started_at`` -- that event reflects newer truth than
    this in-flight snapshot. See :class:`DiscoveryStateAggregator`.
    """

    type: Literal[DiscoveryEventType.DISCOVERY_PROVIDER] = DiscoveryEventType.DISCOVERY_PROVIDER  # ty: ignore[incompatible-attribute-override]
    provider_name: ProviderInstanceName = Field(description="The provider this snapshot is authoritative for")
    agents: tuple[DiscoveredAgent, ...] = Field(description="All agents discovered on this provider this poll")
    hosts: tuple[DiscoveredHost, ...] = Field(description="All hosts discovered on this provider this poll")
    provider: DiscoveredProvider | None = Field(
        default=None,
        description="The provider's base configuration, when its construction succeeded this poll",
    )
    error: DiscoveryError | None = Field(
        default=None,
        description="Set when this provider's discovery raised this poll (retain prior agents/hosts as stale)",
    )
    unknown_host_ids: tuple[HostId, ...] = Field(
        default=(),
        description="Hosts whose individual read exceeded the per-host timeout (state explicitly unknown)",
    )
    unknown_agent_ids: tuple[AgentId, ...] = Field(
        default=(),
        description="Agents whose individual read exceeded the per-agent timeout (state explicitly unknown)",
    )
    discovery_started_at: datetime = Field(description="When this provider's discovery poll began")
    discovery_finished_at: datetime = Field(description="When this provider's discovery poll completed")
    observer: DiscoveryObserver | None = Field(
        default=None,
        description=(
            "The discovery observer that wrote this snapshot, so a reader knows whose snapshots to expect "
            "and can tell this run's reads from an earlier run's; None from a writer that does not poll a "
            "fixed set of providers (e.g. `mngr list`)"
        ),
    )


class HostSSHInfoEvent(EventEnvelope):
    """Records SSH connection info for a host."""

    type: Literal[DiscoveryEventType.HOST_SSH_INFO] = DiscoveryEventType.HOST_SSH_INFO  # ty: ignore[incompatible-attribute-override]
    host_id: HostId = Field(description="ID of the host")
    ssh: SSHInfo = Field(description="SSH connection info for the host")
    published_endpoints: list[PublishedEndpoint] = Field(
        default_factory=list,
        description="Where each of the host's published ports is reachable from this client (additive; empty when none)",
    )


class DiscoveryErrorEvent(EventEnvelope):
    """Records an error encountered during discovery."""

    type: Literal[DiscoveryEventType.DISCOVERY_ERROR] = DiscoveryEventType.DISCOVERY_ERROR  # ty: ignore[incompatible-attribute-override]
    error_type: str = Field(description="The type name of the exception (e.g. 'RuntimeError')")
    error_message: str = Field(description="The error message")
    source_name: str = Field(description="Provider, host, or agent that caused the error")
    provider_name: str | None = Field(
        default=None,
        description=(
            "Provider instance whose discovery raised, when the error is attributable "
            "to a single provider. Lets consumers (e.g. minds) act per-provider without "
            "parsing source_name."
        ),
    )


DiscoveryEvent = Annotated[
    AgentDiscoveryEvent
    | HostDiscoveryEvent
    | AgentDestroyedEvent
    | HostDestroyedEvent
    | FullDiscoverySnapshotEvent
    | ProviderDiscoverySnapshotEvent
    | HostSSHInfoEvent
    | DiscoveryErrorEvent,
    Discriminator("type"),
]

_DISCOVERY_EVENT_ADAPTER: Final[TypeAdapter[DiscoveryEvent]] = TypeAdapter(DiscoveryEvent)


@pure
def get_discovery_events_dir(config: MngrConfig) -> Path:
    """Return the directory for discovery event files.

    Both the snapshot writers (the per-provider producer and the ``list_agents``
    side-effect) and the reader/tail (``run_per_provider_discovery_stream`` /
    ``tail_discovery_events_file``) derive their path from this function, so every
    mngr process on the same host dir reads and writes a single shared discovery log.
    """
    return config.default_host_dir.expanduser() / "events" / "mngr" / "discovery"


@pure
def get_discovery_events_path(config: MngrConfig) -> Path:
    """Return the path to the discovery events JSONL file."""
    return get_discovery_events_dir(config) / "events.jsonl"


@pure
def discovered_agent_from_agent_details(agent_details: AgentDetails) -> DiscoveredAgent:
    """Convert an AgentDetails to a DiscoveredAgent with full certified_data."""
    return DiscoveredAgent(
        host_id=agent_details.host.id,
        agent_id=agent_details.id,
        agent_name=agent_details.name,
        provider_name=agent_details.host.provider_name,
        certified_data={
            "type": agent_details.type,
            "work_dir": str(agent_details.work_dir),
            "command": str(agent_details.command),
            "create_time": agent_details.create_time.isoformat(),
            "start_on_boot": agent_details.start_on_boot,
            "labels": agent_details.labels,
            "plugin": dict(agent_details.plugin),
        },
    )


@pure
def discovered_host_from_agent_details(agent_details: AgentDetails) -> DiscoveredHost:
    """Extract a DiscoveredHost from an AgentDetails."""
    return DiscoveredHost(
        host_id=agent_details.host.id,
        host_name=HostName(agent_details.host.name),
        provider_name=agent_details.host.provider_name,
        host_state=agent_details.host.state,
        size=discovered_host_size_from_resources(agent_details.host.resource),
    )


def _build_ssh_info_from_host(host: OnlineHostInterface) -> SSHInfo | None:
    """Build SSHInfo from an online host's SSH connection info, or None for local hosts."""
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


@pure
def discovered_host_from_online_host(
    host: OnlineHostInterface,
    provider_name: ProviderInstanceName,
) -> DiscoveredHost:
    """Build a DiscoveredHost from an online host interface."""
    certified = host.get_certified_data()
    return DiscoveredHost(
        host_id=host.id,
        host_name=HostName(certified.host_name),
        provider_name=provider_name,
        host_state=HostState.RUNNING,
    )


def _make_envelope_fields() -> tuple[IsoTimestamp, EventId]:
    """Generate the standard envelope fields for a new event."""
    timestamp = IsoTimestamp(format_nanosecond_iso_timestamp(datetime.now(timezone.utc)))
    event_id = EventId(generate_log_event_id())
    return timestamp, event_id


def make_agent_discovery_event(agent: DiscoveredAgent) -> AgentDiscoveryEvent:
    """Build an agent discovery event."""
    timestamp, event_id = _make_envelope_fields()
    return AgentDiscoveryEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        agent=agent,
    )


def make_host_discovery_event(host: DiscoveredHost) -> HostDiscoveryEvent:
    """Build a host discovery event."""
    timestamp, event_id = _make_envelope_fields()
    return HostDiscoveryEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host=host,
    )


def make_provider_discovery_snapshot_event(
    provider_name: ProviderInstanceName,
    agents: Sequence[DiscoveredAgent],
    hosts: Sequence[DiscoveredHost],
    discovery_started_at: datetime,
    discovery_finished_at: datetime,
    provider: DiscoveredProvider | None = None,
    error: DiscoveryError | None = None,
    unknown_host_ids: Sequence[HostId] = (),
    unknown_agent_ids: Sequence[AgentId] = (),
    observer: DiscoveryObserver | None = None,
) -> ProviderDiscoverySnapshotEvent:
    """Build a per-provider discovery snapshot event."""
    timestamp, event_id = _make_envelope_fields()
    return ProviderDiscoverySnapshotEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        provider_name=provider_name,
        agents=tuple(agents),
        hosts=tuple(hosts),
        provider=provider,
        error=error,
        unknown_host_ids=tuple(unknown_host_ids),
        unknown_agent_ids=tuple(unknown_agent_ids),
        discovery_started_at=discovery_started_at,
        discovery_finished_at=discovery_finished_at,
        observer=observer,
    )


def make_discovered_provider(
    provider_name: ProviderInstanceName,
    config: ProviderInstanceConfig,
) -> DiscoveredProvider:
    """Build a DiscoveredProvider with only the base ProviderInstanceConfig fields.

    Constructs a fresh persisted-config object (base fields only) so that any
    subclass-specific fields on the input (e.g. plugin-defined credentials
    or ids) are dropped.
    Pydantic's serialization would also drop them when typed as the base, but
    constructing explicitly here makes the intent obvious and avoids relying
    on serialization-time behavior at every call site.
    """
    return DiscoveredProvider(
        provider_name=provider_name,
        config=PersistedProviderInstanceConfig(
            backend=config.backend,
            plugin=config.plugin,
            is_enabled=config.is_enabled,
            destroyed_host_persisted_seconds=config.destroyed_host_persisted_seconds,
            min_online_host_age_seconds=config.min_online_host_age_seconds,
            discovery_poll_interval_seconds=config.discovery_poll_interval_seconds,
            host_discovery_poll_interval_seconds=config.host_discovery_poll_interval_seconds,
            discovery_warn_seconds=config.discovery_warn_seconds,
            discovery_error_timeout_seconds=config.discovery_error_timeout_seconds,
            host_discovery_timeout_seconds=config.host_discovery_timeout_seconds,
            agent_discovery_timeout_seconds=config.agent_discovery_timeout_seconds,
        ),
    )


_DISCOVERY_MAX_FILE_SIZE_BYTES: Final[int] = 50 * 1024 * 1024
_DISCOVERY_MAX_ROTATED_COUNT: Final[int] = 1


def append_discovery_event(config: MngrConfig, event: EventEnvelope) -> None:
    """Append a single discovery event to the JSONL file.

    Creates parent directories if they do not exist. Uses a single write() call
    for safe concurrent appending under PIPE_BUF. Rotates the file when it
    exceeds _DISCOVERY_MAX_FILE_SIZE_BYTES.
    """
    events_path = get_discovery_events_path(config)
    events_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_discovery_events_if_needed(events_path)
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":")) + "\n"
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(line)


def _rotate_discovery_events_if_needed(events_path: Path) -> None:
    """Rotate the discovery events file if it exceeds the size limit."""
    try:
        file_size = events_path.stat().st_size
    except OSError:
        return
    if file_size < _DISCOVERY_MAX_FILE_SIZE_BYTES:
        return
    with rotation_lock(events_path.parent):
        # Re-check actual size: another process may have already rotated
        try:
            actual_size = events_path.stat().st_size
        except OSError:
            return
        if actual_size < _DISCOVERY_MAX_FILE_SIZE_BYTES:
            return
        timestamp = generate_rotation_timestamp()
        rotated = events_path.with_name(f"{events_path.name}.{timestamp}")
        try:
            events_path.rename(rotated)
        except OSError as e:
            logger.trace("Failed to rotate discovery events file: {}", e)
            return
        cleanup_old_rotated_files(events_path.parent, _DISCOVERY_MAX_ROTATED_COUNT)


def emit_agent_discovered(config: MngrConfig, agent: DiscoveredAgent) -> None:
    """Build and append an agent discovery event."""
    event = make_agent_discovery_event(agent)
    append_discovery_event(config, event)
    logger.trace("Emitted agent_discovered event for {}", agent.agent_name)


def emit_host_discovered(config: MngrConfig, host: DiscoveredHost) -> None:
    """Build and append a host discovery event."""
    event = make_host_discovery_event(host)
    append_discovery_event(config, event)
    logger.trace("Emitted host_discovered event for {}", host.host_name)


def emit_agent_destroyed(config: MngrConfig, agent_id: AgentId, host_id: HostId) -> None:
    """Build and append an agent destroyed event."""
    timestamp, event_id = _make_envelope_fields()
    event = AgentDestroyedEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        agent_id=agent_id,
        host_id=host_id,
    )
    append_discovery_event(config, event)
    logger.trace("Emitted agent_destroyed event for {}", agent_id)


def emit_host_destroyed(
    config: MngrConfig,
    host_id: HostId,
    agent_ids: Sequence[AgentId],
) -> None:
    """Build and append a host destroyed event."""
    timestamp, event_id = _make_envelope_fields()
    event = HostDestroyedEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host_id=host_id,
        agent_ids=tuple(agent_ids),
    )
    append_discovery_event(config, event)
    logger.trace("Emitted host_destroyed event for {}", host_id)


def emit_host_ssh_info(
    config: MngrConfig,
    host_id: HostId,
    ssh: SSHInfo,
    published_endpoints: Sequence[PublishedEndpoint] = (),
) -> None:
    """Build and append a host SSH info event, carrying the host's published endpoints beside its SSH info."""
    timestamp, event_id = _make_envelope_fields()
    event = HostSSHInfoEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host_id=host_id,
        ssh=ssh,
        published_endpoints=list(published_endpoints),
    )
    append_discovery_event(config, event)
    logger.trace("Emitted host_ssh_info event for {}", host_id)


def emit_discovery_error_event(
    config: MngrConfig,
    error_type: str,
    error_message: str,
    source_name: str,
    provider_name: str | None = None,
) -> None:
    """Build and append a discovery error event."""
    timestamp, event_id = _make_envelope_fields()
    event = DiscoveryErrorEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        error_type=error_type,
        error_message=error_message,
        source_name=source_name,
        provider_name=provider_name,
    )
    append_discovery_event(config, event)
    logger.trace("Emitted discovery_error event: {} from {}", error_type, source_name)


def emit_discovery_events_for_host(
    config: MngrConfig,
    host: OnlineHostInterface,
    provider_name: ProviderInstanceName | None = None,
) -> None:
    """Emit agent and host discovery events by reading current state from the host.

    Re-reads the agent data from the host's filesystem to ensure the emitted
    events contain full certified_data. Also emits a host discovery event.

    If provider_name is not provided, it is inferred from the host's discovered
    agents (each DiscoveredAgent carries its provider_name).

    Errors are caught and logged at warning level so that event emission
    never causes the parent command to fail.
    """
    try:
        # Read agent data once and reuse for both provider_name inference and event emission
        discovered_agents = host.discover_agents()

        # Infer provider_name from the host's agents if not provided
        if provider_name is None:
            if discovered_agents:
                provider_name = discovered_agents[0].provider_name
            else:
                provider_name = ProviderInstanceName("unknown")
                logger.debug("Could not infer provider_name for host {} (no agents), using 'unknown'", host.id)

        # Emit host event
        discovered_host = discovered_host_from_online_host(host, provider_name)
        emit_host_discovered(config, discovered_host)

        # Emit SSH info event if this is a remote host
        ssh_info = _build_ssh_info_from_host(host)
        if ssh_info is not None:
            emit_host_ssh_info(config, host.id, ssh_info, published_endpoints=host.get_published_endpoints())

        # Emit agent events with full certified_data from the host's filesystem
        for discovered_agent in discovered_agents:
            emit_agent_discovered(config, discovered_agent)
    except (MngrError, OSError, ValueError) as e:
        logger.warning("Failed to emit discovery events: {}", e)


def write_provider_discovery_snapshot(
    config: MngrConfig,
    provider_name: ProviderInstanceName,
    agents: Sequence[DiscoveredAgent],
    hosts: Sequence[DiscoveredHost],
    discovery_started_at: datetime,
    discovery_finished_at: datetime,
    provider: DiscoveredProvider | None = None,
    error: DiscoveryError | None = None,
    unknown_host_ids: Sequence[HostId] = (),
    unknown_agent_ids: Sequence[AgentId] = (),
    observer: DiscoveryObserver | None = None,
) -> ProviderDiscoverySnapshotEvent:
    """Build and append a per-provider discovery snapshot event. Returns the event."""
    event = make_provider_discovery_snapshot_event(
        provider_name,
        agents,
        hosts,
        discovery_started_at,
        discovery_finished_at,
        provider=provider,
        error=error,
        unknown_host_ids=unknown_host_ids,
        unknown_agent_ids=unknown_agent_ids,
        observer=observer,
    )
    append_discovery_event(config, event)
    logger.trace(
        "Emitted discovery_provider event for {} with {} agent(s), {} host(s), error={}",
        provider_name,
        len(agents),
        len(hosts),
        error is not None,
    )
    return event


_SCHEMA_MISMATCH_DETAIL_TRUNCATION: Final[int] = 500


class _DiscoveryLineParseFailure(FrozenModel):
    """Why one discovery event line failed schema validation, in both keyed and readable form."""

    event_type: str = Field(
        description=(
            "The line's declared event type, '<missing>' when the object has no type, "
            "or '<non-object>' for non-object JSON"
        )
    )
    # A compact, stable identity for the failure (sorted "loc: error-type" pairs),
    # used to deduplicate warnings: every line written by the same foreign program
    # version fails identically, and must not warn 1000 times.
    signature: str = Field(description="Stable identity of the validation failure, for warning deduplication")
    detail: str = Field(description="Truncated human-readable validation error text")


@pure
def _validation_failure_signature(error: ValidationError) -> str:
    location_and_type_pairs = {
        "{}: {}".format(".".join(str(part) for part in single_error["loc"]) or "(root)", single_error["type"])
        for single_error in error.errors()
    }
    return "; ".join(sorted(location_and_type_pairs))


def _try_parse_discovery_event_line(
    line: str,
) -> tuple[DiscoveryEvent | None, _DiscoveryLineParseFailure | None]:
    """Parse one JSONL line, returning ``(event, None)``, ``(None, failure)``, or ``(None, None)`` for blank lines.

    Raises ``json.JSONDecodeError`` for malformed JSON; every structurally-valid
    JSON line that does not match the current schema is reported as a failure
    value instead of an exception (see :func:`parse_discovery_event_line`).
    """
    stripped = line.strip()
    if not stripped:
        return None, None

    data = json.loads(stripped)

    if not isinstance(data, dict):
        event_type = "<non-object>"
    elif data.get("type") is None:
        event_type = "<missing>"
    else:
        event_type = str(data["type"])
    try:
        return _DISCOVERY_EVENT_ADAPTER.validate_python(data), None
    except ValidationError as e:
        failure = _DiscoveryLineParseFailure(
            event_type=event_type,
            signature=_validation_failure_signature(e),
            detail=str(e)[:_SCHEMA_MISMATCH_DETAIL_TRUNCATION],
        )
        return None, failure


def parse_discovery_event_line(line: str) -> DiscoveryEvent | None:
    """Parse a single JSONL line into the appropriate discovery event type.

    Returns None for fully empty / whitespace-only lines (a routine artifact of
    trailing newlines and EOF) and for structurally-valid JSON lines that do
    not match the current schema -- an unknown event type, or a payload whose
    fields have evolved past what this version knows. Mismatching lines are
    skipped with a warning rather than raised on: the discovery log is shared,
    append-only, and written concurrently by other (possibly newer or older)
    mngr versions, so a per-line schema mismatch is an expected cross-version
    condition, and failing the whole read on one line is exactly the
    downgrade/rollback wedge this tolerance exists to prevent. Callers that
    read many lines (replays, tails) should prefer
    :class:`DiscoverySchemaMismatchWarner`, which deduplicates the warnings.

    Raises ``json.JSONDecodeError`` for malformed JSON; callers reading streams
    where partial writes are expected should pre-filter lines with
    ``MalformedJsonLineWarner``.
    """
    event, failure = _try_parse_discovery_event_line(line)
    if failure is not None:
        logger.warning(
            "Skipping discovery event line of type {!r} that does not match the current schema "
            "(written by a different mngr version?): {}",
            failure.event_type,
            failure.detail,
        )
    return event


class DiscoverySchemaMismatchWarner(MutableModel):
    """Parses discovery event lines, skipping schema mismatches with deduplicated warnings.

    Use one instance per logical reading session (a replay, or a long-lived
    stream). The first line exhibiting each distinct failure (same event type
    and validation-failure signature) logs a warning immediately; identical
    repeats are only counted, so a log poisoned by thousands of foreign-version
    lines surfaces as a handful of warnings instead of one per line. Bounded
    reads (e.g. an attach-time replay) should call :meth:`log_summary` at the
    end to report the repeat counts.

    parse() is safe to call from multiple threads concurrently.
    """

    source_description: str = Field(
        frozen=True, description="Human-readable source used in warning messages, e.g. a file path"
    )

    _count_by_failure_key: dict[tuple[str, str], int] = PrivateAttr(default_factory=dict)
    _lock: Lock = PrivateAttr(default_factory=Lock)

    def parse(self, line: str) -> DiscoveryEvent | None:
        """Parse one line like :func:`parse_discovery_event_line`, deduplicating mismatch warnings."""
        event, failure = _try_parse_discovery_event_line(line)
        if failure is None:
            return event
        failure_key = (failure.event_type, failure.signature)
        with self._lock:
            prior_count = self._count_by_failure_key.get(failure_key, 0)
            self._count_by_failure_key[failure_key] = prior_count + 1
        if prior_count == 0:
            logger.warning(
                "Skipping discovery event line of type {!r} in {} that does not match the current schema "
                "(written by a different mngr version?); identical mismatches will be counted, not re-warned: {}",
                failure.event_type,
                self.source_description,
                failure.detail,
            )
        return None

    def log_summary(self) -> None:
        """Log one counted warning per distinct failure that repeated (the first occurrence already warned)."""
        with self._lock:
            count_by_failure_key = dict(self._count_by_failure_key)
        for (event_type, signature), count in count_by_failure_key.items():
            if count > 1:
                logger.warning(
                    "Skipped {} discovery event line(s) of type {!r} in {} not matching the current schema ({})",
                    count,
                    event_type,
                    self.source_description,
                    signature,
                )


class _DiscoverySnapshotScan(FrozenModel):
    """What one pass over the events file learned about its ``DISCOVERY_PROVIDER`` snapshots."""

    earliest_window_start: datetime | None = Field(
        description=(
            "Earliest discovery-span start that a correct replay must reach back to, "
            "or None when the file holds no snapshot of either kind"
        )
    )
    superseded_snapshot_event_ids: frozenset[str] = Field(
        description=(
            "Event ids of the scanned provider snapshots whose entire effect on final "
            "reconstructed state is reproduced by that provider's kept snapshots; an "
            "attach-time replay may skip these lines"
        )
    )


def _scan_discovery_snapshots(events_path: Path) -> _DiscoverySnapshotScan:
    """One pass over the events file: the replay window start, and which snapshots it may skip.

    Window: for each provider, a ``DISCOVERY_PROVIDER`` snapshot is authoritative back to
    its ``discovery_started_at`` (when its read began), which is *earlier* than its own
    line position (written at ``discovery_finished_at``). So the window start is the
    minimum, across every provider, of that provider's *latest non-errored* snapshot's
    ``discovery_started_at`` (falling back to its latest snapshot when the file holds
    only errored ones). An errored snapshot carries no membership -- its read failed --
    so a window starting there would reconstruct the provider as empty for as long as
    its outage lasts; the last non-errored snapshot is where its membership actually is.

    The legacy ``DISCOVERY_FULL`` timestamp participates only when the file holds no
    per-provider snapshot at all (a pure pre-migration log). Nothing writes
    ``DISCOVERY_FULL`` anymore and consumers drop its content, so once any per-provider
    snapshot exists the full line is pure history; letting it participate in the minimum
    would permanently pin the replay window at the last pre-migration write, replaying
    days of stale events on every attach.

    Superseded snapshots: within the window, only three snapshots per provider can still
    affect the final reconstructed state -- its latest non-errored one (membership: later
    errored snapshots retain-and-mark-unknown, never drop), its latest one (current
    error/clear status and snapshot freshness), and its latest one carrying a ``provider``
    config (the config merge only applies non-None values). Every other snapshot's effect
    is overwritten by one of those three before the replay ends, so a stream that skips
    them, while keeping every non-snapshot event, folds to the identical final state. The
    window may still reach far back -- a provider that stopped writing (removed from
    config, or erroring for days) pins it at its last healthy snapshot -- and without
    skipping, every attach would replay one interleaved world-state per discovery cycle
    of that gap, minutes of parse-and-fold work whose net effect is nil.
    """
    latest_start_by_provider: dict[str, datetime] = {}
    latest_non_errored_start_by_provider: dict[str, datetime] = {}
    latest_full_started_at: datetime | None = None
    all_snapshot_event_ids: set[str] = set()
    latest_event_id_by_provider: dict[str, str] = {}
    latest_non_errored_event_id_by_provider: dict[str, str] = {}
    latest_with_provider_event_id_by_provider: dict[str, str] = {}
    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    for _line_start, decoded in iter_decoded_lines_from_offset(events_path):
        parsed = warner.parse(decoded)
        if parsed is None:
            continue
        data, _ = parsed
        event_type = data.get("type")
        if event_type == DiscoveryEventType.DISCOVERY_PROVIDER:
            provider_name = str(data.get("provider_name", ""))
            event_id = data.get("event_id")
            if event_id is not None:
                event_id_str = str(event_id)
                all_snapshot_event_ids.add(event_id_str)
                latest_event_id_by_provider[provider_name] = event_id_str
                if data.get("error") is None:
                    latest_non_errored_event_id_by_provider[provider_name] = event_id_str
                if data.get("provider") is not None:
                    latest_with_provider_event_id_by_provider[provider_name] = event_id_str
            started_at_raw = data.get("discovery_started_at")
            if started_at_raw is not None:
                started_at = parse_event_timestamp(IsoTimestamp(str(started_at_raw)))
                latest_start_by_provider[provider_name] = started_at
                if data.get("error") is None:
                    latest_non_errored_start_by_provider[provider_name] = started_at
        elif event_type == DiscoveryEventType.DISCOVERY_FULL:
            # The legacy global snapshot has no span; its own write time is the
            # furthest back its (whole-world) reset needs replaying from.
            timestamp_raw = data.get("timestamp")
            if timestamp_raw is not None:
                latest_full_started_at = parse_event_timestamp(IsoTimestamp(str(timestamp_raw)))
        else:
            pass

    if latest_start_by_provider:
        earliest_window_start = min(
            latest_non_errored_start_by_provider.get(provider_name, latest_start)
            for provider_name, latest_start in latest_start_by_provider.items()
        )
    else:
        earliest_window_start = latest_full_started_at
    kept_event_ids = (
        set(latest_event_id_by_provider.values())
        | set(latest_non_errored_event_id_by_provider.values())
        | set(latest_with_provider_event_id_by_provider.values())
    )
    return _DiscoverySnapshotScan(
        earliest_window_start=earliest_window_start,
        superseded_snapshot_event_ids=frozenset(all_snapshot_event_ids - kept_event_ids),
    )


def _find_offset_of_first_event_at_or_after(events_path: Path, start: datetime) -> int:
    """Byte offset of the first event line whose timestamp is at or after ``start`` (0 if none)."""
    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    for line_start, decoded in iter_decoded_lines_from_offset(events_path):
        parsed = warner.parse(decoded)
        if parsed is None:
            continue
        data, _ = parsed
        timestamp_raw = data.get("timestamp")
        if timestamp_raw is None:
            continue
        if parse_event_timestamp(IsoTimestamp(str(timestamp_raw))) >= start:
            return line_start
    return 0


def find_discovery_snapshot_replay_offset(events_path: Path) -> int:
    """Byte offset to replay from so a reader reconstructs current state without re-reading the whole file.

    A per-provider snapshot's authority window reaches back to its ``discovery_started_at``
    (when its read began), which is *earlier* than its own line position (written at
    ``discovery_finished_at``). Incremental events that landed during that window -- e.g.
    an agent created mid-discovery -- sit before the snapshot line but reflect newer truth
    than the snapshot. Starting the replay at the snapshot line would skip them (a
    read-after-write gap), so instead we start at the earliest such window across all
    providers.

    Returns the offset of the first event line at or after the earliest
    ``discovery_started_at`` among every provider's latest non-errored
    ``DISCOVERY_PROVIDER`` snapshot -- its latest snapshot when the file holds only
    errored ones for it (falling back to the latest legacy ``DISCOVERY_FULL``
    timestamp only when no per-provider snapshot exists). Returns 0 when the file is absent or holds no snapshot
    (read the whole file). Starting a little early is harmless: per-provider snapshots
    reset only their own provider, and the per-item span rule keeps a stale snapshot from
    clobbering newer in-span events.
    """
    if not events_path.exists():
        return 0
    earliest_window_start = _scan_discovery_snapshots(events_path).earliest_window_start
    if earliest_window_start is None:
        return 0
    return _find_offset_of_first_event_at_or_after(events_path, earliest_window_start)


class ResolvedAgentHost(FrozenModel):
    """The host an agent identifier resolves to, as reconstructed from the event stream.

    Carries only what ``mngr stop --stop-host`` needs to fetch and stop the
    host without SSH: the ``provider_name`` to obtain the provider instance and
    the ``host_id`` to look the host up. The host's name and its continued
    existence both come from the provider's (SSH-free) ``get_host`` at stop
    time, so they are not reconstructed here.
    """

    host_id: HostId = Field(description="ID of the host the agent runs on")
    provider_name: ProviderInstanceName = Field(description="Provider instance that owns the host")


class _ResolutionMaps(MutableModel):
    """Bundle of the maps built (and mutated in place) while replaying discovery events.

    Keyed by :class:`AgentInstanceKey` (the ``(host, agent)`` pair), never by
    the bare agent id: the same agent id may exist on multiple hosts at once
    (e.g. mid-migration), and each instance resolves independently.
    """

    # agent instance -> provider_name
    provider_by_agent_instance: dict[AgentInstanceKey, str] = Field(default_factory=dict)
    # agent instance -> agent_name
    name_by_agent_instance: dict[AgentInstanceKey, str] = Field(default_factory=dict)
    # agent instances known to be destroyed
    destroyed_agent_instances: set[AgentInstanceKey] = Field(default_factory=set)

    def reset(self) -> None:
        """Clear every map -- used when a full snapshot supersedes prior state."""
        self.provider_by_agent_instance.clear()
        self.name_by_agent_instance.clear()
        self.destroyed_agent_instances.clear()

    def forget_agent(self, instance_key: AgentInstanceKey) -> None:
        """Drop a single agent instance from every map (it is confirmed gone)."""
        self.provider_by_agent_instance.pop(instance_key, None)
        self.name_by_agent_instance.pop(instance_key, None)
        self.destroyed_agent_instances.discard(instance_key)


def _record_agent(maps: _ResolutionMaps, agent: DiscoveredAgent) -> None:
    """Record a single discovered agent into the resolution maps."""
    instance_key = agent.instance_key
    maps.provider_by_agent_instance[instance_key] = str(agent.provider_name)
    maps.name_by_agent_instance[instance_key] = str(agent.agent_name)
    maps.destroyed_agent_instances.discard(instance_key)


def _apply_provider_snapshot_to_maps(
    maps: _ResolutionMaps,
    event: ProviderDiscoverySnapshotEvent,
    last_event_time_by_agent_instance: Mapping[AgentInstanceKey, datetime],
) -> None:
    """Fold one per-provider snapshot into the resolution maps, span-aware.

    A per-provider snapshot is authoritative only for its own provider, and only for
    agents with no newer incremental event during its discovery span. Mirrors the
    rules in :class:`DiscoveryStateAggregator` so the resolution replay does not
    resurrect an agent destroyed mid-span, nor drop one created mid-span (the
    read-after-write case): the snapshot's read began at ``discovery_started_at``, so
    any event at/after that instant reflects newer truth than the snapshot. An
    errored snapshot retains the provider's known agents: their absence reflects
    the failed read, not a confirmed removal.
    """
    span_start = event.discovery_started_at
    provider_str = str(event.provider_name)
    is_errored = event.error is not None
    snapshot_agent_instances = {agent.instance_key for agent in event.agents}

    # Reconcile agents previously attributed to this provider but absent from the
    # snapshot: forget them only when the omission is a confirmed removal (the
    # provider's read succeeded and no newer in-span event contradicts it).
    prior_provider_instances = [
        instance_key for instance_key, name in maps.provider_by_agent_instance.items() if name == provider_str
    ]
    for instance_key in prior_provider_instances:
        if instance_key in snapshot_agent_instances:
            continue
        has_intervening = is_intervening_event(last_event_time_by_agent_instance.get(instance_key), span_start)
        if classify_removed_item(is_errored, has_intervening) is RemovedItemDecision.DROP:
            maps.forget_agent(instance_key)

    # Apply each snapshot agent unless a newer in-span event already superseded it
    # (e.g. a destroy during the span must not be undone by this stale snapshot).
    for agent in event.agents:
        if is_intervening_event(last_event_time_by_agent_instance.get(agent.instance_key), span_start):
            continue
        _record_agent(maps, agent)


def _replay_discovery_events_into_maps(events_path: Path) -> _ResolutionMaps:
    """Replay events from the latest snapshot window into a span-aware :class:`_ResolutionMaps`.

    Starts from :func:`find_discovery_snapshot_replay_offset` -- early enough to include
    every provider's latest snapshot *and* the incremental events that landed during that
    snapshot's discovery span -- then folds events in order, applying the same span rule
    the shared aggregator uses so an in-flight snapshot never clobbers newer events.

    Lines that do not match the current event schema (e.g. written by a newer or
    older mngr version sharing this log) are skipped with deduplicated warnings
    rather than failing the replay. Raises OSError on file I/O failure.
    """
    offset = find_discovery_snapshot_replay_offset(events_path)
    maps = _ResolutionMaps()
    # Most recent incremental-event time per agent instance, used to refuse clobbering
    # by an in-flight snapshot whose span the event falls within. Snapshots do not
    # update it (only AGENT_DISCOVERED / AGENT_DESTROYED do), matching the aggregator.
    last_event_time_by_agent_instance: dict[AgentInstanceKey, datetime] = {}

    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    schema_warner = DiscoverySchemaMismatchWarner(source_description=f"discovery events file '{events_path}'")
    for _line_start, decoded in iter_decoded_lines_from_offset(events_path, offset):
        parsed = warner.parse(decoded)
        if parsed is None:
            continue
        _data, stripped_line = parsed
        event = schema_warner.parse(stripped_line)
        if event is None:
            continue
        if isinstance(event, FullDiscoverySnapshotEvent):
            # Legacy global snapshot: supersedes everything before it.
            maps.reset()
            last_event_time_by_agent_instance.clear()
            for agent in event.agents:
                _record_agent(maps, agent)
        elif isinstance(event, ProviderDiscoverySnapshotEvent):
            _apply_provider_snapshot_to_maps(maps, event, last_event_time_by_agent_instance)
        elif isinstance(event, AgentDiscoveryEvent):
            _record_agent(maps, event.agent)
            last_event_time_by_agent_instance[event.agent.instance_key] = parse_event_timestamp(event.timestamp)
        elif isinstance(event, AgentDestroyedEvent):
            # Host-scoped: destroying (host A, id X) must not make a same-id
            # agent on another host unresolvable.
            instance_key = AgentInstanceKey.build(event.agent_id, event.host_id)
            maps.destroyed_agent_instances.add(instance_key)
            last_event_time_by_agent_instance[instance_key] = parse_event_timestamp(event.timestamp)
        else:
            # Host, SSH info, and error events are not relevant for resolution. A
            # host's continued existence (and its name) come from provider.get_host
            # when the caller fetches the host to stop it, so host events are skipped.
            pass
    schema_warner.log_summary()

    return maps


def _drop_destroyed_instances(maps: _ResolutionMaps) -> None:
    """Drop every destroyed instance from the replayed maps (in place) so it cannot resolve."""
    for destroyed_instance in tuple(maps.destroyed_agent_instances):
        maps.provider_by_agent_instance.pop(destroyed_instance, None)
        maps.name_by_agent_instance.pop(destroyed_instance, None)


def _build_instance_lookup_maps(
    maps: _ResolutionMaps,
) -> tuple[dict[str, set[AgentInstanceKey]], dict[str, set[AgentInstanceKey]]]:
    """Build id- and name-based lookup maps over the surviving instances.

    Returns ``(instances_by_agent_id, instances_by_name)``. An identifier of
    either kind can match instances on multiple hosts, so both map to instance
    sets; the caller enforces any single-host requirement.
    """
    instances_by_agent_id: dict[str, set[AgentInstanceKey]] = {}
    instances_by_name: dict[str, set[AgentInstanceKey]] = {}
    for instance_key, name_str in maps.name_by_agent_instance.items():
        instances_by_agent_id.setdefault(str(instance_key.agent_id), set()).add(instance_key)
        instances_by_name.setdefault(name_str, set()).add(instance_key)
    return instances_by_agent_id, instances_by_name


def resolve_provider_names_for_identifiers(
    mngr_ctx: MngrContext,
    identifiers: Sequence[str],
) -> tuple[str, ...] | None:
    """Resolve agent identifiers to the provider names that own them using the event stream.

    Reads the latest DISCOVERY_FULL snapshot and replays incremental events to build
    agent_name -> set[provider_name] and agent_id -> set[provider_name] mappings.
    An agent id can match instances on multiple hosts (and thus multiple providers),
    so ids resolve to the union of their instances' providers, exactly like names.

    Returns the deduplicated union of provider names for all identifiers, or None if
    any identifier cannot be resolved (meaning a full scan is needed).

    Event lines that do not match the current schema (e.g. written by a different
    mngr version sharing the log) are skipped during the replay; an identifier
    whose events were all skipped simply fails to resolve, and the caller falls
    back to a full scan.
    """
    events_path = get_discovery_events_path(mngr_ctx.config)
    if not events_path.exists():
        return None

    maps = _replay_discovery_events_into_maps(events_path)

    _drop_destroyed_instances(maps)

    # Build the id -> providers and name -> providers maps from surviving instances.
    providers_by_agent_id: dict[str, set[str]] = {}
    providers_by_agent_name: dict[str, set[str]] = {}
    for instance_key, prov in maps.provider_by_agent_instance.items():
        providers_by_agent_id.setdefault(str(instance_key.agent_id), set()).add(prov)
        name_str = maps.name_by_agent_instance.get(instance_key)
        if name_str is not None:
            providers_by_agent_name.setdefault(name_str, set()).add(prov)

    # Resolve each identifier
    resolved_providers: set[str] = set()
    for identifier in identifiers:
        # Try as agent ID first
        if identifier in providers_by_agent_id:
            resolved_providers.update(providers_by_agent_id[identifier])
        # Then try as agent name
        elif identifier in providers_by_agent_name:
            resolved_providers.update(providers_by_agent_name[identifier])
        else:
            # Unknown identifier -- fall back to full scan
            logger.debug(
                f"Could not resolve provider for identifier '{identifier}' from discovery events; full scan needed"
            )
            return None

    return tuple(sorted(resolved_providers))


def resolve_hosts_for_identifiers(
    mngr_ctx: MngrContext,
    identifiers: Sequence[str],
    live_discovery_fallback: Callable[[Sequence[str]], Sequence[DiscoveredAgent]] | None = None,
) -> dict[str, ResolvedAgentHost]:
    """Resolve agent identifiers to the single host each runs on, without any SSH.

    The one-host form of :func:`resolve_candidate_hosts_for_identifiers`: an
    identifier spanning more than one host raises :class:`AgentNotFoundError`
    (it must be disambiguated with ``NAME@HOST.PROVIDER``).
    """
    candidates_by_identifier = resolve_candidate_hosts_for_identifiers(mngr_ctx, identifiers, live_discovery_fallback)
    resolved: dict[str, ResolvedAgentHost] = {}
    for identifier, candidates in candidates_by_identifier.items():
        if len(candidates) > 1:
            raise ambiguous_hosts_error(identifier, candidates)
        resolved[identifier] = candidates[0]
    return resolved


def ambiguous_hosts_error(identifier: str, candidates: Sequence[ResolvedAgentHost]) -> AgentNotFoundError:
    """The error for an identifier whose agents run on several hosts."""
    host_ids = ", ".join(sorted(str(candidate.host_id) for candidate in candidates))
    return AgentNotFoundError(
        f"Agent identifier '{identifier}' matches agents on multiple hosts ({host_ids}); "
        "disambiguate using NAME@HOST.PROVIDER (or ID@HOST)"
    )


def resolve_candidate_hosts_for_identifiers(
    mngr_ctx: MngrContext,
    identifiers: Sequence[str],
    live_discovery_fallback: Callable[[Sequence[str]], Sequence[DiscoveredAgent]] | None = None,
) -> dict[str, tuple[ResolvedAgentHost, ...]]:
    """Resolve agent identifiers to every host that runs them, without any SSH.

    Reads the latest DISCOVERY_FULL snapshot and replays incremental events to
    map each agent identifier (name or ID) to the ``host_id`` and provider
    recorded for it. This deliberately avoids :func:`discover_hosts_and_agents`
    / the base ``discover_agents`` path, which reads each host's agent
    directory over SSH and therefore fails when a host is up but unreachable
    over SSH (e.g. a dead sshd) -- one of the cases ``mngr stop --stop-host``
    is meant to handle, though not the only reason the flag exists.

    Existence of the resolved host is *not* checked here. The caller fetches it
    via the provider's (also SSH-free) ``get_host``, which raises if the host
    is gone and supplies the authoritative host name -- so a single SSH-free
    lookup against the one relevant provider both validates and names the host,
    with no need to scan every provider's hosts up front.

    Returns a map from each input identifier to the :class:`ResolvedAgentHost` of
    every host it runs on (more than one when the same name or id exists on
    several hosts, e.g. mid-migration; the caller decides how to disambiguate).

    ``live_discovery_fallback`` (injected by the caller to avoid a circular import on
    the live discovery path) is consulted for any identifier the event stream cannot
    resolve -- so an agent created during an in-flight discovery span (and thus missing
    from the latest snapshot), or one created before any stream exists, still resolves.

    Raises :class:`AgentNotFoundError` if any identifier is absent from both the event
    stream and the live fallback, or has been destroyed.

    Event lines that do not match the current schema (e.g. written by a different
    mngr version sharing the log) are skipped during the replay; an identifier
    whose events were all skipped resolves through the live fallback instead.
    """
    events_path = get_discovery_events_path(mngr_ctx.config)
    if not events_path.exists():
        # No stream yet (e.g. a fresh install where nothing has listed/observed): start
        # from empty maps and rely entirely on the live fallback below.
        maps = _ResolutionMaps()
    else:
        maps = _replay_discovery_events_into_maps(events_path)

    # Drop destroyed instances so they cannot resolve.
    _drop_destroyed_instances(maps)

    # Build id- and name-based lookup maps over the surviving instances; every
    # host an identifier runs on is collected below (the one-host contract is
    # resolve_hosts_for_identifiers's).
    instances_by_agent_id, instances_by_name = _build_instance_lookup_maps(maps)

    # Read-after-write fallback: an agent created during an in-flight discovery span may
    # be absent from the latest on-disk snapshot, so the stream alone can miss it. For any
    # identifier the stream cannot resolve, ``live_discovery_fallback`` (injected by the
    # caller to avoid a circular import on the live discovery path) is consulted and its
    # agents folded in before giving up, so a just-created agent is still resolvable.
    if live_discovery_fallback is not None:
        unresolved_identifiers = [
            identifier
            for identifier in identifiers
            if identifier not in instances_by_agent_id and identifier not in instances_by_name
        ]
        if unresolved_identifiers:
            for agent in live_discovery_fallback(unresolved_identifiers):
                _record_agent(maps, agent)
            instances_by_agent_id, instances_by_name = _build_instance_lookup_maps(maps)

    resolved: dict[str, tuple[ResolvedAgentHost, ...]] = {}
    for identifier in identifiers:
        if identifier in instances_by_agent_id:
            candidate_instances = instances_by_agent_id[identifier]
        elif identifier in instances_by_name:
            candidate_instances = instances_by_name[identifier]
        else:
            raise AgentNotFoundError(
                f"Could not resolve a host for agent '{identifier}' from the discovery event stream"
            )

        # Collect the distinct hosts the candidate instance(s) run on.
        candidate_hosts: dict[str, ResolvedAgentHost] = {}
        for instance_key in candidate_instances:
            provider_str = maps.provider_by_agent_instance.get(instance_key)
            if provider_str is None:
                continue
            candidate_hosts[str(instance_key.host_id)] = ResolvedAgentHost(
                host_id=instance_key.host_id,
                provider_name=ProviderInstanceName(provider_str),
            )

        if not candidate_hosts:
            raise AgentNotFoundError(
                f"Could not resolve a host for agent '{identifier}' from the discovery event stream"
            )
        resolved[identifier] = tuple(candidate_hosts[host_id] for host_id in sorted(candidate_hosts))
    return resolved


class HostSSHInfoEmission(FrozenModel):
    """One host's SSH info event as a full listing emits it: the endpoint plus the host's published endpoints."""

    host_id: HostId = Field(description="The host the event is about")
    ssh: SSHInfo = Field(description="The host's SSH endpoint")
    published_endpoints: tuple[PublishedEndpoint, ...] = Field(
        default=(), description="Where the host's published ports are reachable; empty when it has none"
    )


def extract_agents_and_hosts_from_full_listing(
    agent_details_list: Sequence[AgentDetails],
) -> tuple[tuple[DiscoveredAgent, ...], tuple[DiscoveredHost, ...], tuple[HostSSHInfoEmission, ...]]:
    """Extract deduplicated DiscoveredAgent, DiscoveredHost, and SSH info emissions from AgentDetails."""
    discovered_agents = tuple(discovered_agent_from_agent_details(a) for a in agent_details_list)

    # Deduplicate hosts by host_id, collecting SSH info along the way
    seen_host_ids: set[HostId] = set()
    discovered_hosts: list[DiscoveredHost] = []
    host_ssh_infos: list[HostSSHInfoEmission] = []
    for agent_details in agent_details_list:
        if agent_details.host.id not in seen_host_ids:
            seen_host_ids.add(agent_details.host.id)
            discovered_hosts.append(discovered_host_from_agent_details(agent_details))
            if agent_details.host.ssh is not None:
                host_ssh_infos.append(
                    HostSSHInfoEmission(
                        host_id=agent_details.host.id,
                        ssh=agent_details.host.ssh,
                        published_endpoints=tuple(agent_details.host.published_endpoints),
                    )
                )

    return discovered_agents, tuple(discovered_hosts), tuple(host_ssh_infos)


# Baseline cadence consumers (e.g. minds) use to derive a freshness threshold for the
# discovery stream as a whole: if NO discovery event of any kind has landed in a small
# multiple of this, the pipeline has stalled (vs. a single provider being down, which
# rides along as that provider's own per-provider snapshot ``error``). This is a
# consumer-side constant; each provider's actual re-poll cadence is its configurable
# ``discovery_poll_interval_seconds``.
DISCOVERY_STREAM_POLL_INTERVAL_SECONDS: Final[float] = 10.0


class _SkippedSnapshotTally(MutableModel):
    """Running tally of one provider's superseded snapshots skipped during an attach replay."""

    count: int = Field(description="How many of this provider's snapshot lines were skipped")
    errored_count: int = Field(description="How many of the skipped snapshots carried an error")
    first_timestamp: str = Field(description="Envelope timestamp of the earliest skipped snapshot")
    last_timestamp: str = Field(description="Envelope timestamp of the latest skipped snapshot")
    # Keyed by (error type_name, error message) so a provider whose outage alternated
    # between failures (a timeout and its underlying error, say) keeps each on record.
    count_by_error: dict[tuple[str, str], int] = Field(
        default_factory=dict, description="How many skipped snapshots carried each distinct error"
    )


class _SupersededSnapshotFilter(MutableModel):
    """Skips superseded provider snapshots during the attach-time replay, tallying what it skipped.

    Pass :meth:`should_emit` to the attach read only -- never to the live tail loop,
    where every arriving snapshot is the newest for its provider. The skipped lines'
    net effect on reconstructed state is nil (see :func:`_scan_discovery_snapshots`),
    but they are the on-disk record of the gap while no consumer was attached, so
    :meth:`log_skipped` ends the replay with one counted line per provider plus one
    per distinct error its skipped snapshots carried -- everything the full replay
    used to surface about the gap, minus the per-cycle repetition.

    Not thread-safe: the attach read runs on a single thread before the tail starts.
    """

    superseded_event_ids: frozenset[str] = Field(
        frozen=True, description="Event ids of the snapshot lines to skip, from the attach-time scan"
    )
    _tally_by_provider_name: dict[str, _SkippedSnapshotTally] = PrivateAttr(default_factory=dict)

    def should_emit(self, data: dict[str, Any]) -> bool:
        """False for a superseded provider snapshot (tallying it); True for everything else."""
        if data.get("type") != DiscoveryEventType.DISCOVERY_PROVIDER:
            return True
        event_id = data.get("event_id")
        if event_id is None or str(event_id) not in self.superseded_event_ids:
            return True
        provider_name = str(data.get("provider_name", ""))
        timestamp = str(data.get("timestamp", ""))
        error = data.get("error")
        tally = self._tally_by_provider_name.get(provider_name)
        if tally is None:
            tally = _SkippedSnapshotTally(
                count=0, errored_count=0, first_timestamp=timestamp, last_timestamp=timestamp
            )
            self._tally_by_provider_name[provider_name] = tally
        tally.count += 1
        tally.last_timestamp = timestamp
        if isinstance(error, dict):
            tally.errored_count += 1
            error_key = (str(error.get("type_name", "")), str(error.get("message", "")))
            tally.count_by_error[error_key] = tally.count_by_error.get(error_key, 0) + 1
        return False

    def log_skipped(self) -> None:
        """Log one counted line per provider, plus one per distinct error its skipped snapshots carried."""
        for provider_name, tally in self._tally_by_provider_name.items():
            logger.info(
                "Attach replay: skipped {} superseded discovery snapshot(s) for provider {} "
                "({} errored, spanning {} -> {}); the provider's latest snapshot(s) still replayed",
                tally.count,
                provider_name,
                tally.errored_count,
                tally.first_timestamp,
                tally.last_timestamp,
            )
            for (type_name, message), count in tally.count_by_error.items():
                logger.info(
                    "Attach replay: {}x of the snapshots skipped for provider {} carried {}: {}",
                    count,
                    provider_name,
                    type_name,
                    message,
                )


def _discovery_stream_emit_line(
    line: str,
    warner: MalformedJsonLineWarner,
    emitted_event_ids: set[str],
    emit_lock: Lock,
    on_line: Callable[[str], None] | None,
    should_emit: Callable[[dict[str, Any]], bool] | None = None,
) -> None:
    """Parse and emit a single JSONL line, deduplicating by event_id."""
    parsed = warner.parse(line)
    if parsed is None:
        return
    data, stripped = parsed
    if should_emit is not None and not should_emit(data):
        return
    event_id = data.get("event_id")
    event_type = data.get("type", "unknown")
    with emit_lock:
        if event_id and event_id in emitted_event_ids:
            logger.trace("Discovery stream: skipping already-emitted event {} (type={})", event_id, event_type)
            return
        if event_id:
            emitted_event_ids.add(event_id)
        if on_line is not None:
            on_line(stripped)
        else:
            sys.stdout.write(stripped + "\n")
            sys.stdout.flush()


def tail_discovery_events_from_offset(
    events_path: Path,
    initial_offset: int,
    stop_event: threading.Event,
    emitted_event_ids: set[str],
    emit_lock: Lock,
    warner: MalformedJsonLineWarner,
    on_line: Callable[[str], None] | None,
) -> None:
    """Tail the events file for new content written by other mngr processes.

    This tail is the low-latency channel for incremental discovery events
    (``mngr create`` / ``mngr destroy`` append here), so its wake-up is
    event-driven: a directory watch fires the moment the file grows, and the
    poll interval only covers filesystem events the watch missed. When no watch
    can be established the loop falls back to the short fixed poll, which is
    then its delivery latency. Setting ``stop_event`` wakes and stops the loop
    immediately (a parked forwarder thread bridges it to the wake event).
    """
    wake_event = threading.Event()
    watch_group = DirectoryWatchGroup()
    events_dir = events_path.parent
    # The file (and its directory) may not exist yet at attach time; create the
    # directory so the watch can bind now and see the file appear. Writers
    # create it the same way before appending.
    try:
        events_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.debug("Could not create discovery events directory {}: {}", events_dir, e)
    is_watching = watch_group.watch(events_dir, wake_event)
    if is_watching:
        # Only the watched loop sleeps on wake_event; the polling fallback
        # waits on stop_event directly and needs no bridge.
        start_event_forwarder(stop_event, wake_event, name="discovery-tail-stop-forwarder")

    current_offset = initial_offset
    try:
        while not stop_event.is_set():
            try:
                if events_path.exists():
                    file_size = events_path.stat().st_size
                    # Handle file truncation (reset to start). Drop any malformed
                    # line still buffered in the warner: it came from the
                    # pre-truncation file's tail, so treating it as mid-file
                    # corruption in the new content would be misleading.
                    if file_size < current_offset:
                        logger.debug(
                            "Discovery events file truncated (size {} < offset {}), resetting",
                            file_size,
                            current_offset,
                        )
                        current_offset = 0
                        warner.reset()
                    if file_size > current_offset:
                        # Binary, since current_offset counts raw bytes.
                        with open(events_path, "rb") as f:
                            f.seek(current_offset)
                            new_content = f.read()
                        # Hold back any trailing partial line so a mid-flush write
                        # doesn't get split across polls and silently lost.
                        new_lines, bytes_consumed = split_complete_lines_from_bytes(new_content)
                        current_offset += bytes_consumed
                        logger.trace(
                            "Discovery tail: consumed {} new bytes, {} lines from events file",
                            bytes_consumed,
                            len(new_lines),
                        )
                        for file_line in new_lines:
                            if stop_event.is_set():
                                break
                            _discovery_stream_emit_line(file_line, warner, emitted_event_ids, emit_lock, on_line)
            except Exception as e:
                logger.opt(exception=e).error("Error while tailing discovery events file")
            if is_watching:
                # A write landing between the clear and the next read sets the
                # event again, so the next wait returns immediately -- no loss.
                wake_event.wait(timeout=WATCHED_TAIL_FALLBACK_POLL_SECONDS)
                wake_event.clear()
            else:
                stop_event.wait(timeout=1.0)
    finally:
        watch_group.stop()


def _emit_lines_from_offset(
    events_path: Path,
    offset: int,
    warner: MalformedJsonLineWarner,
    emitted_event_ids: set[str],
    emit_lock: Lock,
    on_line: Callable[[str], None] | None,
    should_emit: Callable[[dict[str, Any]], bool] | None = None,
) -> int:
    """Read the events file from `offset` to EOF and feed every complete line through the warner.

    Used for the synchronous attach-time read in ``tail_discovery_events_file`` so it
    shares a single warner instance with the tail thread, which lets a malformed line
    buffered at attach still surface a warning when the tail reads more data after it.

    Holds back any trailing partial line (no terminating newline) so a
    mid-flush write doesn't get split between this phase and the tail thread,
    which would silently lose the event and produce misleading mid-file
    corruption warnings about its two halves. Returns the byte position up to
    which the file was actually consumed; callers should use this as the
    starting offset for subsequent reads (e.g. the tail thread).
    """
    with open(events_path, "rb") as f:
        f.seek(offset)
        new_content = f.read()
    # ``offset`` indexes the file's raw bytes, so the consumed count must too.
    lines, bytes_consumed = split_complete_lines_from_bytes(new_content)
    for line in lines:
        _discovery_stream_emit_line(line, warner, emitted_event_ids, emit_lock, on_line, should_emit)
    return offset + bytes_consumed


def tail_discovery_events_file(
    events_path: Path,
    stop_event: threading.Event,
    on_line: Callable[[str], None],
    # Called once, after the attach replay and before the first tailed line: what
    # follows was written after this reader attached.
    on_replay_finished: Callable[[], None],
) -> None:
    """Emit the latest cached discovery snapshot(s), then tail the file for appended events.

    A pure *consumer* of an existing discovery event log: it never polls providers or
    writes snapshots. Intended for a process that observes the discovery stream
    produced by a ``mngr observe --discovery-only`` (e.g. ``mngr forward
    --observe-via-file``). Blocks until ``stop_event`` is set, so callers run it on a
    dedicated thread.

    Tolerates the file being absent when called (the tail loop waits for it to appear)
    and being truncated/rotated while tailing (it resets and re-reads). On attach it
    replays from the earliest offset that still includes every provider's latest
    non-errored per-provider snapshot (or, for a pure pre-migration log, the legacy
    full snapshot) -- so a consumer attaching mid-stream is populated immediately
    without re-reading the whole file. Provider snapshots inside that window whose
    effect is fully reproduced by their provider's latest one(s) are skipped rather
    than emitted (see :func:`_scan_discovery_snapshots`) and summarized in one counted
    log line per provider, so an attach after a long gap does not re-fold one stale
    world-state per discovery cycle of the gap. The dedup set keeps a later real
    snapshot from double-emitting.
    """
    emitted_event_ids: set[str] = set()
    emit_lock = Lock()
    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    if events_path.exists():
        scan = _scan_discovery_snapshots(events_path)
        if scan.earliest_window_start is None:
            snapshot_offset = 0
        else:
            snapshot_offset = _find_offset_of_first_event_at_or_after(events_path, scan.earliest_window_start)
        snapshot_filter = _SupersededSnapshotFilter(superseded_event_ids=scan.superseded_snapshot_event_ids)
        initial_offset = _emit_lines_from_offset(
            events_path, snapshot_offset, warner, emitted_event_ids, emit_lock, on_line, snapshot_filter.should_emit
        )
        snapshot_filter.log_skipped()
    else:
        initial_offset = 0
    on_replay_finished()
    tail_discovery_events_from_offset(
        events_path, initial_offset, stop_event, emitted_event_ids, emit_lock, warner, on_line
    )
