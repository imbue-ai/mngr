import copy
import json
import threading
import time
from abc import ABC
from abc import abstractmethod
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import auto
from pathlib import Path
from typing import AbstractSet
from typing import Final

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_color import normalize_workspace_color
from imbue.minds.primitives import ServiceName
from imbue.mngr.api.discovery_events import DiscoveredProvider
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import PROVIDER_DISCOVERY_TIMEOUT_ERROR_TYPE_NAME
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo

SERVICES_EVENT_SOURCE_NAME: Final[str] = "services"

# Every Imbue Studio workspace runs a constant-named ``main``-type agent whose
# bootstrap execs supervisord (and thus owns the system interface). This is the
# canonical definition of that name; ``agent_creator._DEFAULT_AGENT_NAME``
# is the ``AgentName``-typed form built from it.
SYSTEM_SERVICES_AGENT_NAME: Final[str] = "system-services"

# Agent label that holds the workspace's arbitrary human-readable display name.
# It lives on the ``system-services`` (primary) agent. The host's normalized
# slug name lives on the host itself, not in a label.
WORKSPACE_DISPLAY_NAME_LABEL: Final[str] = "workspace_display_name"
# The label on a workspace's primary agent that holds its accent colour.
WORKSPACE_COLOR_LABEL: Final[str] = "color"
# Stamped ``true`` on a workspace's primary agent when its create restricted the host's outbound
# network (Modal's ``--offline`` / ``--cidr-allowlist``); the desktop's relay broker refuses such
# a workspace a TURN credential (specs/turn-relay/spec.md, section 3).
NETWORK_RESTRICTED_LABEL: Final[str] = "network_restricted"
# The compute placement a workspace was created with, stamped on its primary agent by the
# create command and read back by ``/api/v1/workspaces``: the launch mode, and for the
# cloud-VM modes the instance type. Absent on workspaces created before they were stamped.
LAUNCH_MODE_LABEL: Final[str] = "launch_mode"
INSTANCE_TYPE_LABEL: Final[str] = "instance_type"

# The chat app inside a workspace labels every agent it launches as a member of its
# chat (``chat_id=<chat id>``, ``chat_seq=<member ordinal>``). A permission request
# names the chat it belongs to, and a seeded chat's id is its seed's rather than any
# agent's, so an id that names no agent is looked up as a chat and resolves to the
# chat's newest member.
CHAT_ID_LABEL: Final[str] = "chat_id"
CHAT_SEQ_LABEL: Final[str] = "chat_seq"

# The states in which a host's machine is not there to be opened. A host that could not be observed
# (``UNKNOWN``, ``UNAUTHENTICATED``) is not among them, since it may well be up, and whatever fails against it
# says what is wrong.
DOWN_HOST_STATES: Final[frozenset[HostState]] = frozenset(
    {
        HostState.BUILDING,
        HostState.STARTING,
        HostState.STOPPING,
        HostState.STOPPED,
        HostState.PAUSED,
        HostState.CRASHED,
        HostState.FAILED,
        HostState.DESTROYED,
    }
)


class AgentDisplayInfo(FrozenModel):
    """Display-oriented information about an agent for UI rendering."""

    agent_name: str = Field(description="Human-readable agent name")
    host_id: str = Field(description="Host identifier (e.g. 'localhost' or a remote host ID)")
    create_time: datetime | None = Field(
        default=None, description="When the agent was created (UTC), if known from discovery"
    )
    provider_name: str | None = Field(
        default=None, description="Provider instance the agent's host runs on, if known from discovery"
    )


class DiscoveredAgentsSnapshot(FrozenModel):
    """The agents of one applied discovery snapshot, with the running count that tells it apart from the one before."""

    snapshot_count: int = Field(
        description="How many agent snapshots had been applied once this one was, this one included."
    )
    agents: tuple[DiscoveredAgent, ...] = Field(description="Every agent the snapshot lists.")


class ServiceLogParseError(ValueError):
    """Raised when a service log record cannot be parsed."""


class ServiceShareKind(UpperCaseStrEnum):
    """How the Share tab offers a service, as its workspace announced it."""

    # An app built on the workspace: offered as a share target of its own.
    APP = auto()
    # Part of the workspace itself: not meant to be shared on its own by default, so
    # offered only under the System group.
    SYSTEM = auto()
    # Plumbing with no page of its own: never offered on its own.
    INTERNAL = auto()


class ServiceLogRecord(FrozenModel):
    """A record of a service started by an agent, as written to services/events.jsonl.

    Each line of services/events.jsonl is a JSON object with these fields.
    Agents write these records on startup so the desktop client can discover them.
    """

    service: ServiceName = Field(description="Name of the service (e.g., 'web')")
    url: str = Field(description="URL where the service is accessible (e.g., 'http://127.0.0.1:9100')")
    label: str = Field(
        default="",
        description=(
            "The service's public origin hostname label (``<name>-<rand>``, e.g. 'terminal-x7k9q2w1'). "
            "Empty for legacy rows written before labels existed, in which case callers fall back to the "
            "service name."
        ),
    )
    icon: str = Field(
        default="",
        description=(
            "The app's registered SVG icon markup, verbatim from the workspace's registry. Written by "
            "untrusted workspace content: consumers MUST validate and sanitize before inlining. Empty "
            "when the app registered none."
        ),
    )
    share_kind: ServiceShareKind | None = Field(
        default=None,
        description=(
            "How the Share tab offers the app, from the event's 'system' and 'internal'. None when the "
            "workspace predates the fields, in which case the Share tab decides by the service name."
        ),
    )
    display_name: str = Field(
        default="",
        description=(
            "What users read for the app, from its manifest. Empty for a service registered without one, "
            "and for a workspace whose template predates the field; "
            "callers fall back to the service name."
        ),
    )


class BackendResolverInterface(MutableModel, ABC):
    """Resolves agent IDs and service names to their backend service URLs.

    Each agent may run multiple services (e.g. 'web', 'api'), each accessible
    at a different URL. The resolver maps (agent_id, service_name) pairs to URLs.
    """

    @abstractmethod
    def get_backend_url(self, agent_id: AgentId, service_name: ServiceName) -> str | None:
        """Return the backend URL for a specific service of an agent, or None if unknown/offline."""

    @abstractmethod
    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        """Return all known agent IDs."""

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        """Return agent IDs that are primary workspace agents (the ``is_primary`` label).

        Default implementation returns all known agent IDs (no filtering).
        Subclasses with access to agent labels should override this.

        This is the *full* set, including workspaces whose host has been
        destroyed (retained for the provider's destroyed-host persistence
        window). Active-workspace surfaces should call
        :meth:`list_active_workspace_ids` instead; a restore view that needs
        the destroyed ones uses this plus :meth:`get_host_state`.
        """
        return self.list_known_agent_ids()

    def list_active_workspace_ids(self) -> tuple[AgentId, ...]:
        """Return workspace agent IDs whose host is not in a terminal DESTROYED state.

        Default implementation has no host-state data, so it returns the same
        set as :meth:`list_known_workspace_ids`. Subclasses with discovery host
        state should override to drop agents on DESTROYED hosts.
        """
        return self.list_known_workspace_ids()

    def list_active_workspace_host_states(self) -> Mapping[AgentId, HostState | None]:
        """:meth:`list_active_workspace_ids`, with each workspace's host state resolved.

        ``None`` means unknown, not stopped; callers must treat it as reachable.
        The default implementation has no host-state data.
        """
        return {agent_id: None for agent_id in self.list_active_workspace_ids()}

    def list_restorable_workspace_ids(self) -> tuple[AgentId, ...]:
        """Workspace agent IDs known live OR from the persisted last-good topology.

        The window-restore view uses this (not :meth:`list_active_workspace_ids`):
        a workspace that simply has not been re-discovered yet this session -- e.g.
        a provider that enumerates slowly on cold start, so the first full snapshot
        is missing it -- is still recognized as known, so its restored window is
        not dropped. Absence from a partial live snapshot is not evidence of
        destruction; the live discovery flow navigates genuinely-destroyed
        workspaces away after restore, on positive evidence. Default: the live
        known set (resolvers without a persisted topology have no extra knowledge).
        """
        return self.list_known_workspace_ids()

    def list_restorable_workspace_host_ids(self) -> tuple[str, ...]:
        """Host coordinates (``host-<hex>``) of the restorable workspaces.

        Content URLs are keyed by the workspace id, but window URLs Electron
        persisted before the agent keying (``/goto/<host-id>/``) carry host
        coordinates, so the restore filter needs both to recognize an older
        persisted window. CLEANUP: drop this (and its ui_api consumer) once
        no supported install still has host-keyed persisted window state.

        Default: the display-info host ids of the restorable agents. Only
        real ``host-`` coordinates are returned -- placeholder host ids (e.g.
        the interface default's ``localhost``) are not URL coordinates.
        """
        host_ids: set[str] = set()
        for agent_id in self.list_restorable_workspace_ids():
            display_info = self.get_agent_display_info(agent_id)
            if display_info is not None and display_info.host_id.startswith("host-"):
                host_ids.add(display_info.host_id)
        return tuple(sorted(host_ids))

    def get_host_state(self, host_id: HostId) -> HostState | None:
        """Return the last-known lifecycle state of a host, or None if unknown.

        Default implementation has no host-state data and returns None.
        Subclasses fed by discovery should override this. Implementations may
        return a short-lived optimistic override set via
        :meth:`set_host_state_override` ahead of discovery catching up.
        """
        return None

    def get_host_size(self, host_id: HostId) -> DiscoveredHostSize | None:
        """The size the host's provider recorded for it, as discovery last reported it; None when unknown.

        Default implementation has no size data and returns None.
        """
        return None

    def is_host_positively_absent(self, provider_name: ProviderInstanceName, host_id: HostId) -> bool:
        """Whether the named provider's latest clean snapshot positively omits this host.

        True only on positive evidence of gone-ness: the provider that owns the
        host produced an error-free discovery snapshot this session, and the
        host is not in it. False whenever there is no such evidence -- the
        provider has not reported cleanly yet (startup warm-up), or its polls
        are erroring (hosts unreachable, not absent). Callers deciding whether
        a host is *gone* (e.g. destroy finalization) must use this rather than
        treating an unknown :meth:`get_host_state` as absence.

        Default implementation has no snapshot data and returns False (no
        evidence). Subclasses fed by discovery should override this.
        """
        return False

    def set_host_state_override(self, host_id: HostId, state: HostState) -> None:
        """Optimistically override a host's state until discovery confirms it.

        Lets a UI-initiated lifecycle action (e.g. a Start/Stop click) flip
        :meth:`get_host_state` immediately instead of waiting for the next
        discovery snapshot. The override is dropped once discovery agrees with
        it or a short TTL elapses. Default implementation is a no-op (resolvers
        without discovery host state have nothing to override).
        """

    def clear_host_state_override(self, host_id: HostId) -> None:
        """Drop any optimistic override for ``host_id`` (e.g. after a failed action).

        Default implementation is a no-op.
        """

    def mark_host_lifecycle_transition_started(self, host_id: HostId) -> None:
        """Retain ``host_id``'s workspace row across a UI-initiated stop/start.

        A cloud VM transiently leaves discovery mid-transition; capturing its
        current agents keeps the row (and its display info) on every active
        surface until discovery re-lists the host, so it survives a page reload.
        Default implementation is a no-op (resolvers without discovery have
        nothing to retain).
        """

    def clear_host_lifecycle_transition(self, host_id: HostId) -> None:
        """Drop any lifecycle-transition retention for ``host_id`` (e.g. after a failed action).

        Default implementation is a no-op.
        """

    def set_workspace_name_override(self, agent_id: AgentId, display_name: str, host_name: str | None) -> None:
        """Optimistically override a workspace's name until discovery confirms it.

        Lets a UI-initiated rename flip :meth:`get_workspace_name` (and
        :meth:`get_host_name` when the slug changed) immediately, instead of
        waiting for the next discovery snapshot to re-read the renamed labels.
        The override is dropped once discovery agrees with it or a short TTL
        elapses. ``host_name`` is None for a display-only rename (unchanged slug).
        Default implementation is a no-op.
        """

    def set_workspace_color_override(self, agent_id: AgentId, color_hex: str) -> None:
        """Optimistically report ``color_hex`` for a workspace while its color label is being written.

        Lets a color pick repaint every window at once instead of after the
        ``mngr label`` write, which can take many seconds. The override is
        dropped once discovery reports the same color, when
        :meth:`clear_workspace_color_override` is called, or after a TTL.
        Default implementation is a no-op.
        """

    def clear_workspace_color_override(self, agent_id: AgentId) -> None:
        """Drop a workspace's optimistic color (its label write failed). Default implementation is a no-op."""

    @abstractmethod
    def list_services_for_agent(self, agent_id: AgentId) -> tuple[ServiceName, ...]:
        """Return all known service names for an agent, sorted alphabetically."""

    def list_service_labels_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        """Return each known service's public origin label, keyed by service name.

        Maps a service name to its persistent origin ``label`` (``<name>-<rand>``),
        the hostname component of the service's public origin
        (``<label>.<machine domain>``). Services with no known label (legacy
        rows, or registrations that have not reached this client yet) are
        omitted: such a service has no share link yet, since only the label
        origin routes on a share. Used by the Share tab to build each share
        link. Default implementation returns an empty mapping (resolvers that
        carry no labels).
        """
        return {}

    def list_service_display_names_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        """Return the name users read for each known service, keyed by service name.

        A service absent from the result has none (it registered without a
        manifest, or the workspace's template predates the field), and callers
        show its service name instead. Default implementation returns an empty
        mapping (resolvers that carry no display names).
        """
        return {}

    def list_service_icons_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        """Return each known service's registered SVG icon markup, keyed by service name.

        The markup is verbatim from the workspace's registry -- untrusted
        workspace content that callers MUST validate and sanitize before
        inlining. Services without an icon are omitted. Default implementation
        returns an empty mapping (resolvers that carry no icons).
        """
        return {}

    def list_service_share_kinds_for_agent(self, agent_id: AgentId) -> dict[ServiceName, ServiceShareKind]:
        """Return how the Share tab offers each known service, keyed by service name.

        Services whose registration did not say (a workspace that predates the
        fields) are omitted. Default implementation returns an empty mapping
        (resolvers that carry no share kinds).
        """
        return {}

    def get_published_endpoints(self, agent_id: AgentId) -> list[PublishedEndpoint]:
        """Where each port the agent's host was created with ``--publish`` is reachable from this desktop.

        The desktop's reading of ``HostInterface.get_published_endpoints``: the host record as
        discovery last reported it (``host.published_endpoints``), which on Imbue Cloud is the
        connector's current ports. Empty for a host with none. Default implementation returns
        an empty list.
        """
        return []

    def get_ssh_info(self, agent_id: AgentId) -> RemoteSSHInfo | None:
        """Return SSH connection info for the agent's host, or None for local agents.

        Default implementation returns None (all agents treated as local).
        Subclasses that discover remote agents should override this.
        """
        return None

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        """Return display-oriented info about an agent, or None if unknown.

        Default implementation returns a minimal result using the agent_id as the name.
        Subclasses with richer agent data should override this.
        """
        if agent_id in self.list_known_agent_ids():
            return AgentDisplayInfo(agent_name=str(agent_id), host_id="localhost")
        return None

    def get_discovered_provider_name(self, agent_id: AgentId) -> str | None:
        """The provider instance this device's own discovery places an agent on, or None for one it does not know.

        Default implementation answers from :meth:`get_agent_display_info`.
        Subclasses that keep what discovery last found across restarts should
        also answer from it, for an agent discovery does not report right now.
        """
        display_info = self.get_agent_display_info(agent_id)
        return display_info.provider_name if display_info is not None else None

    def find_sole_agent_instance(self, agent_id: AgentId) -> DiscoveredAgent | None:
        """The one discovered agent whose id is ``agent_id``, or None when discovery places it on no host or several.

        Default implementation returns None. Subclasses that know which host each agent is on should override this.
        """
        return None

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        """Return the workspace's human-readable display name, or None.

        Default implementation returns None.
        Subclasses with access to agent labels should override this.
        """
        return None

    def get_host_name(self, agent_id: AgentId) -> str | None:
        """Return the normalized host name (slug) of the agent's host, or None.

        Default implementation returns None. Subclasses fed by discovery
        should override this. Used for per-provider host-name collision checks.
        """
        return None

    def get_agent_label(self, agent_id: AgentId, label_key: str) -> str | None:
        """Return the value of an arbitrary mngr label for an agent, or None.

        Default implementation returns None. Subclasses with access to agent
        labels should override this. Used by the workspace API to read
        labels like ``original_minds_version`` off the discovered agent.
        """
        return None

    def get_workspace_color(self, agent_id: AgentId) -> str | None:
        """Return the workspace color hex for an agent, or None if unset.

        Returns a normalized ``#rrggbb`` lowercase string, ``None`` if the
        agent has no ``color`` label (callers fall back to the default
        workspace color), or the default color hex if the stored label is
        malformed.

        Default implementation returns None. Subclasses with access to
        agent labels should override this.
        """
        return None

    def get_system_services_agent_id(self, workspace_agent_id: AgentId) -> AgentId | None:
        """Return the ``system-services`` agent id that shares the workspace agent's host.

        Default implementation returns None.
        Subclasses with access to per-host agent data should override this.
        """
        return None

    def resolve_agent_id(self, agent_id: AgentId) -> AgentId:
        """The discovered agent ``agent_id`` names: itself, else the newest member of the chat it identifies.

        Default implementation returns ``agent_id`` unchanged. Subclasses with access
        to agent labels should override this.
        """
        return agent_id

    def has_completed_initial_discovery(self) -> bool:
        """Whether any agent discovery data has been received.

        Before this returns True, the agent list may be incomplete. The landing
        page uses this to distinguish "still discovering" from "no agents exist."
        Default implementation returns True (appropriate for static resolvers).
        """
        return True

    def get_provider_errors(self) -> dict[ProviderInstanceName, DiscoveryError]:
        """Return errored providers keyed by name from the latest discovery snapshot.

        Default implementation returns an empty mapping (resolvers without
        provider state never report errors); ``MngrCliBackendResolver``
        overrides it. The workspace list uses this to mark a retained-but-
        unverified workspace stale when its provider's last poll errored.
        """
        return {}

    def get_freshness_timestamps(self) -> tuple[datetime | None, datetime | None]:
        """Return ``(last_event_at, aggregate_last_snapshot_at)`` from discovery.

        The aggregate snapshot time is the most recent per-provider snapshot
        across all providers. Default implementation returns ``(None, None)``
        (resolvers without discovery have no freshness to report);
        ``MngrCliBackendResolver`` overrides it. ``None`` for the aggregate means
        discovery has not (recently) confirmed state, so callers that gate on
        freshness treat it as stale.
        """
        return None, None

    def get_last_snapshot_at_for_provider(self, provider_name: ProviderInstanceName) -> datetime | None:
        """Return the most recent snapshot time for one provider, or None when it has none.

        Default implementation returns None (resolvers without discovery have
        no per-provider freshness); ``MngrCliBackendResolver`` overrides it.
        """
        return None


class StaticBackendResolver(BackendResolverInterface):
    """Resolves backend URLs from a static mapping provided at construction time.

    The mapping is structured as {agent_id: {service_name: url}}.
    """

    url_by_agent_and_service: Mapping[str, Mapping[str, str]] = Field(
        frozen=True,
        description="Mapping of agent ID to mapping of service name to backend URL",
    )
    ssh_info_by_agent_id: Mapping[str, RemoteSSHInfo] = Field(
        default_factory=dict,
        frozen=True,
        description="Optional SSH info keyed by agent ID string, for static/remote agents.",
    )
    host_size_by_host_id: Mapping[str, DiscoveredHostSize] = Field(
        default_factory=dict,
        frozen=True,
        description="Optional recorded size keyed by host ID string, for tests of the size surfaces.",
    )
    published_endpoints_by_agent_id: Mapping[str, tuple[PublishedEndpoint, ...]] = Field(
        default_factory=dict,
        frozen=True,
        description="Optional published endpoints keyed by agent ID string, for tests of the Screen routes.",
    )

    def get_backend_url(self, agent_id: AgentId, service_name: ServiceName) -> str | None:
        services = self.url_by_agent_and_service.get(str(agent_id))
        if services is None:
            return None
        return services.get(str(service_name))

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return tuple(AgentId(agent_id) for agent_id in sorted(self.url_by_agent_and_service.keys()))

    def list_services_for_agent(self, agent_id: AgentId) -> tuple[ServiceName, ...]:
        services = self.url_by_agent_and_service.get(str(agent_id))
        if services is None:
            return ()
        return tuple(ServiceName(name) for name in sorted(services.keys()))

    def get_ssh_info(self, agent_id: AgentId) -> RemoteSSHInfo | None:
        return self.ssh_info_by_agent_id.get(str(agent_id))

    def get_published_endpoints(self, agent_id: AgentId) -> list[PublishedEndpoint]:
        return list(self.published_endpoints_by_agent_id.get(str(agent_id), ()))

    def get_host_size(self, host_id: HostId) -> DiscoveredHostSize | None:
        return self.host_size_by_host_id.get(str(host_id))


# Parsing helpers


class ParsedAgentsResult(FrozenModel):
    """Result of parsing agent and SSH info from discovery events or mngr list --format json output."""

    agent_ids: tuple[AgentId, ...] = Field(default=(), description="All discovered agent IDs")
    discovered_agents: tuple[DiscoveredAgent, ...] = Field(
        default=(), description="Full DiscoveredAgent data for each agent"
    )
    ssh_info_by_agent_id: Mapping[str, RemoteSSHInfo] = Field(
        default_factory=dict,
        description="SSH info keyed by agent ID string, only for remote agents",
    )
    host_state_by_host_id: Mapping[str, HostState] = Field(
        default_factory=dict,
        description="Host lifecycle state keyed by host ID string, for hosts whose state is known",
    )
    host_ids_reported_this_session: frozenset[str] = Field(
        default=frozenset(),
        description=(
            "The hosts a provider snapshot taken since the app started has reported. Any other host is known "
            "only from the snapshots replayed at startup, which say what it was doing when the app last ran"
        ),
    )
    host_name_by_host_id: Mapping[str, str] = Field(
        default_factory=dict,
        description="Normalized host name (slug) keyed by host ID string, for hosts whose name is known",
    )
    host_size_by_host_id: Mapping[str, DiscoveredHostSize] = Field(
        default_factory=dict,
        description="The recorded size keyed by host ID string, for hosts whose provider reported one",
    )
    published_endpoints_by_agent_id: Mapping[str, tuple[PublishedEndpoint, ...]] = Field(
        default_factory=dict,
        description="The host's published endpoints keyed by agent ID string, for agents on a host that reported any",
    )


def parse_agents_from_json(json_output: str | None) -> ParsedAgentsResult:
    """Parse agent IDs and SSH info from mngr list --format json output.

    Returns both agent IDs and a mapping of agent ID -> RemoteSSHInfo for agents
    that have SSH connection info (i.e., are running on remote hosts).
    """
    if json_output is None:
        return ParsedAgentsResult()
    try:
        data = json.loads(json_output)
    except json.JSONDecodeError as e:
        logger.warning("Failed to parse mngr list output: {}", e)
        return ParsedAgentsResult()

    agents = data.get("agents", [])
    agent_ids: list[AgentId] = []
    ssh_info_by_id: dict[str, RemoteSSHInfo] = {}
    published_endpoints_by_id: dict[str, tuple[PublishedEndpoint, ...]] = {}
    host_state_by_host_id: dict[str, HostState] = {}
    host_name_by_host_id: dict[str, str] = {}

    for agent in agents:
        agent_id_str = agent.get("id")
        if agent_id_str is None:
            continue
        agent_ids.append(AgentId(agent_id_str))

        host = agent.get("host")
        if host is None:
            continue

        host_id_value = host.get("id")
        state_value = host.get("state")
        if isinstance(host_id_value, str) and isinstance(state_value, str):
            try:
                host_state_by_host_id[host_id_value] = HostState(state_value)
            except ValueError:
                logger.warning("Unknown host state {!r} for host {}", state_value, host_id_value)

        name_value = host.get("name")
        if isinstance(host_id_value, str) and isinstance(name_value, str):
            host_name_by_host_id[host_id_value] = name_value

        # Absent from an older mngr's output, and from a host with nothing published.
        raw_endpoints = host.get("published_endpoints")
        if isinstance(raw_endpoints, list):
            published_endpoints_by_id[agent_id_str] = _parse_published_endpoints(agent_id_str, raw_endpoints)

        ssh = host.get("ssh")
        if ssh is None:
            continue

        # known_hosts_path is optional: older mngr versions don't emit it, and the
        # tunnel falls back to the key-sibling convention when it is absent.
        raw_known_hosts = ssh.get("known_hosts_path")
        try:
            ssh_info = RemoteSSHInfo(
                user=ssh["user"],
                host=ssh["host"],
                port=ssh["port"],
                key_path=Path(ssh["key_path"]),
                known_hosts_path=Path(raw_known_hosts) if raw_known_hosts else None,
            )
            ssh_info_by_id[agent_id_str] = ssh_info
        except (KeyError, TypeError, ValueError) as e:
            logger.warning("Failed to parse SSH info for agent {}: {}", agent_id_str, e)

    return ParsedAgentsResult(
        agent_ids=tuple(agent_ids),
        ssh_info_by_agent_id=ssh_info_by_id,
        host_state_by_host_id=host_state_by_host_id,
        host_name_by_host_id=host_name_by_host_id,
        published_endpoints_by_agent_id=published_endpoints_by_id,
    )


def _parse_published_endpoints(agent_id_str: str, raw_endpoints: Sequence[object]) -> tuple[PublishedEndpoint, ...]:
    """Every well-formed entry of a host's ``published_endpoints``; a malformed one is skipped with a warning."""
    endpoints: list[PublishedEndpoint] = []
    for raw in raw_endpoints:
        try:
            endpoints.append(PublishedEndpoint.model_validate(raw))
        except ValidationError as e:
            logger.warning("Skipping a malformed published endpoint for agent {}: {}", agent_id_str, e)
    return tuple(endpoints)


def parse_agent_ids_from_json(json_output: str | None) -> tuple[AgentId, ...]:
    """Parse agent IDs from mngr list --format json output, discarding SSH info."""
    return parse_agents_from_json(json_output).agent_ids


class ServiceDeregisteredRecord(FrozenModel):
    """A record of a service being deregistered by an agent.

    Written to services/events.jsonl when an application is removed.
    """

    service: ServiceName = Field(description="Name of the service being deregistered")


@pure
def _announced_share_kind(is_system: object, is_internal: object) -> ServiceShareKind | None:
    # Only a bool ``system`` is an announcement: anything else (an older workspace) leaves the
    # Share tab to decide by the service name.
    if not isinstance(is_system, bool):
        return None
    if is_internal is True:
        return ServiceShareKind.INTERNAL
    return ServiceShareKind.SYSTEM if is_system else ServiceShareKind.APP


def parse_service_log_record(raw: dict[str, object]) -> ServiceLogRecord | ServiceDeregisteredRecord:
    """Parse a single JSON dict into a ServiceLogRecord or ServiceDeregisteredRecord.

    Extracts the 'service' field and checks the 'type' field.
    For 'service_deregistered' events, returns a ServiceDeregisteredRecord.
    For all other events, returns a ServiceLogRecord with 'service', 'url', an
    optional 'label' (the service's public origin hostname label), an optional
    'icon', an optional 'display_name', and an optional 'share_kind' (from the
    event's 'system' and 'internal'; None unless 'system' is a bool).
    Raises ValueError if required fields are missing.
    """
    event_type = raw.get("type", "service_registered")
    service = raw.get("service")

    if not service:
        raise ServiceLogParseError("Service log record missing 'service' field")

    if event_type == "service_deregistered":
        return ServiceDeregisteredRecord(service=ServiceName(str(service)))

    url = raw.get("url")
    if not url:
        raise ServiceLogParseError(f"Service log record missing required fields (service={service!r}, url={url!r})")
    # CLEANUP: make 'label' required (and drop every downstream fall-back-to-
    # the-service-name path keyed on an empty label) once no supported
    # workspace's services event log predates minds-v0.3.12, the first release
    # whose forward_port.py mints `<name>-<rand>` origin labels -- services
    # re-register (and mint) on boot, so any workspace booted on >=0.3.12 is
    # labeled.
    label = raw.get("label")
    icon = raw.get("icon")
    display_name = raw.get("display_name")
    is_system = raw.get("system")
    return ServiceLogRecord(
        service=ServiceName(str(service)),
        url=str(url),
        label=str(label) if label else "",
        icon=str(icon) if icon else "",
        display_name=str(display_name) if display_name else "",
        share_kind=_announced_share_kind(is_system, raw.get("internal")),
    )


def parse_service_log_records(text: str) -> list[ServiceLogRecord | ServiceDeregisteredRecord]:
    """Parse JSONL text into service log records (registered or deregistered).

    Uses the 'type' field to distinguish registered from deregistered events.
    Registered events require 'service' and 'url'; deregistered events require
    only 'service'. Other envelope fields (timestamp, event_id, source) are ignored.
    Raises on malformed lines rather than silently skipping them.
    """
    records: list[ServiceLogRecord | ServiceDeregisteredRecord] = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        raw = json.loads(line)
        records.append(parse_service_log_record(raw))
    return records


# Last-good agent topology (system-services fallback)


class _AgentRecord(FrozenModel):
    """The minimal agent-topology fields needed to resolve the system-services agent.

    A trimmed projection of ``DiscoveredAgent`` (id, host, name, provider) --
    the fields ``get_system_services_agent_id`` consults plus the provider
    attribution that lets a clean provider snapshot authoritatively prune
    remembered hosts it no longer reports. Kept small so the persisted
    last-good snapshot carries no more than the fallback needs.

    ``provider_name`` is required: a persisted file from before it existed
    fails validation on load and the topology resets empty (see
    ``_read_last_good_agent_topology``), which is the intended migration --
    unattributed records could never be pruned by a clean snapshot, and any
    real workspace re-enters the topology on its next discovery.
    """

    agent_id: AgentId = Field(description="The agent's id")
    host_id: HostId = Field(description="The id of the host the agent runs on")
    agent_name: AgentName = Field(description="The agent's name (the system-services agent is constant-named)")
    provider_name: ProviderInstanceName = Field(description="The provider instance managing the agent's host")


class _LastGoodAgentTopology(FrozenModel):
    """The most recent *complete* per-host agent topology, persisted to disk.

    Maps host id -> the agents discovered on that host, recorded only for
    hosts whose snapshot included the system-services agent (a complete
    enumeration). Hosts whose enumeration was incomplete -- or that dropped
    out of discovery entirely (the SSH-dead failure mode) -- retain their
    last complete record rather than being clobbered by a partial view. This
    is what lets the system-services fallback survive a discovery loss.

    Unknown fields are ignored rather than rejected: this is a persisted cache
    read back across app versions, and a file written by a build with an extra
    field must not void the whole topology (losing the system-services
    fallback exactly on the first launch after an upgrade).
    """

    # Pydantic merges this with FrozenModel's config, so frozen=True is kept.
    model_config = ConfigDict(extra="ignore")

    agents_by_host: Mapping[str, tuple[_AgentRecord, ...]] = Field(
        default_factory=dict, description="Host id -> the agents last seen on that host with a complete enumeration"
    )


def _to_agent_record(agent: DiscoveredAgent) -> _AgentRecord:
    """Trim a ``DiscoveredAgent`` down to the topology fields the fallback needs."""
    return _AgentRecord(
        agent_id=agent.agent_id,
        host_id=agent.host_id,
        agent_name=agent.agent_name,
        provider_name=agent.provider_name,
    )


@pure
def _chat_member_ordinal(agent: DiscoveredAgent) -> int:
    raw = agent.labels.get(CHAT_SEQ_LABEL, "")
    return int(raw) if raw.isdigit() else 0


@pure
def agents_named_by_id(agents: Sequence[DiscoveredAgent], agent_id: AgentId) -> list[DiscoveredAgent]:
    """The agents ``agent_id`` names: those with that id, else the members of the chat it identifies, newest first."""
    direct = [agent for agent in agents if agent.agent_id == agent_id]
    if direct:
        return direct
    members = [agent for agent in agents if agent.labels.get(CHAT_ID_LABEL) == str(agent_id)]
    return sorted(members, key=_chat_member_ordinal, reverse=True)


@pure
def find_host_system_services_agent(host_agents: Iterable[DiscoveredAgent]) -> DiscoveredAgent | None:
    """The ``system-services`` agent among one host's discovered agents, or ``None`` when the listing lacks it.

    Its presence is what makes a host's listing a complete enumeration: a
    workspace runs it for as long as it exists, so a listing without it is a
    partial read, or a host that is stopped, and says nothing about which
    agents the host still has. The readers of a host's discovery listing that
    need to know whether it is complete decide by this.
    """
    return next((agent for agent in host_agents if str(agent.agent_name) == SYSTEM_SERVICES_AGENT_NAME), None)


def _display_info_from_agent(agent: DiscoveredAgent) -> AgentDisplayInfo:
    """Project a ``DiscoveredAgent`` into the display fields the UI reads."""
    return AgentDisplayInfo(
        agent_name=str(agent.agent_name),
        host_id=str(agent.host_id),
        create_time=agent.create_time,
        provider_name=str(agent.provider_name),
    )


def _warn_if_agent_id_spans_machines(agent_id: AgentId, sorted_host_ids: Sequence[HostId]) -> None:
    """Warn when a workspace agent id resolves to more than one machine.

    Agent ids are unique per host, not globally, so an id can span machines
    (e.g. mid-migration). Imbue Studio has no workspace-level policy for that yet, so
    callers pick the first machine of the sorted list deterministically and
    this warns rather than silently first-matching. No-op for a single (or no)
    machine.
    """
    if len(sorted_host_ids) <= 1:
        return
    logger.warning(
        "Workspace agent id {} resolved to {} machines ({}); using the first",
        agent_id,
        len(sorted_host_ids),
        ", ".join(str(host_id) for host_id in sorted_host_ids),
    )


def _find_system_services_agent(records: Iterable[_AgentRecord], workspace_agent_id: AgentId) -> AgentId | None:
    """Resolve the system-services agent that shares the workspace agent's host.

    The single lookup behind both the live-snapshot and last-good-fallback
    paths: locate the workspace agent to learn its host, then return the
    system-services agent on that same host. ``None`` if either is absent.
    """
    records = tuple(records)
    matching_host_ids = sorted({record.host_id for record in records if record.agent_id == workspace_agent_id})
    _warn_if_agent_id_spans_machines(workspace_agent_id, matching_host_ids)
    host_id: HostId | None = matching_host_ids[0] if matching_host_ids else None
    if host_id is None:
        return None
    for record in records:
        if record.host_id == host_id and str(record.agent_name) == SYSTEM_SERVICES_AGENT_NAME:
            return record.agent_id
    return None


def _read_last_good_agent_topology(path: Path) -> _LastGoodAgentTopology:
    """Read the persisted last-good topology from ``path``.

    Returns an empty topology for a missing file, a malformed file, or any
    content that fails validation; we never want a corrupt cache to break
    Imbue Studio startup. The next complete discovery snapshot rewrites the file.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _LastGoodAgentTopology()
    except OSError as exc:
        logger.warning("Could not read last-good agent topology from {}: {}", path, exc)
        return _LastGoodAgentTopology()
    try:
        return _LastGoodAgentTopology.model_validate_json(raw)
    except ValueError as exc:
        logger.warning("Last-good agent topology at {} is not valid: {}", path, exc)
        return _LastGoodAgentTopology()


def _write_last_good_agent_topology(path: Path, topology: _LastGoodAgentTopology) -> None:
    """Persist the last-good topology atomically to ``path``.

    Writes to a sibling ``.tmp`` file then renames to defend against a crash
    mid-write leaving a truncated file. A write failure logs a warning but
    does not propagate -- the topology is a best-effort fallback, and crashing
    the discovery thread over a transient I/O error would be worse than
    losing one update.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(topology.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("Could not write last-good agent topology to {}: {}", path, exc)


# MngrCliBackendResolver


# How long an optimistic host-state override is trusted before discovery is
# believed instead. A UI lifecycle action's command has already returned by the
# time the override is set, so the next discovery snapshot (~10s) normally
# confirms it well within this window; the TTL only bounds how long a *stuck*
# discovery (e.g. a provider erroring) can keep showing a stale optimistic state.
_HOST_STATE_OVERRIDE_TTL_SECONDS: Final[float] = 90.0


class _HostStateOverride(FrozenModel):
    """A short-lived optimistic host state set by a UI-initiated lifecycle action."""

    state: HostState = Field(description="The optimistic state to report until discovery confirms it")
    set_at_monotonic: float = Field(description="time.monotonic() when the override was set, for TTL expiry")


def _does_discovery_confirm_override(override_state: HostState, discovery_state: HostState | None) -> bool:
    """Whether a fresh discovery reading confirms (and thus retires) an optimistic override.

    Exact agreement always confirms. A STOPPED override is additionally
    confirmed by a discovery reading of STOPPING: an imbue_cloud host stop
    returns once the stop is accepted while the workspace reports STOPPING
    for as long as its upload runs, so the backend has observed the stop and
    its reading is strictly fresher than the optimistic settle -- keeping the
    override would mask the honest "Stopping" as an already-startable
    "Stopped" until the TTL. The RUNNING override has no such case: a start
    only returns once the workspace is running, so a STARTING reading there
    is stale, not fresher.
    """
    if discovery_state == override_state:
        return True
    return override_state is HostState.STOPPED and discovery_state is HostState.STOPPING


_WORKSPACE_NAME_OVERRIDE_TTL_SECONDS: Final[float] = 90.0

# Outlasts the slowest ``mngr label`` write (its 120s command timeout) plus a
# discovery tick; purely a backstop, since the write's outcome clears or
# confirms the override first.
_WORKSPACE_COLOR_OVERRIDE_TTL_SECONDS: Final[float] = 180.0


class _WorkspaceColorOverride(FrozenModel):
    """A short-lived optimistic workspace color set by a UI color pick."""

    color_hex: str = Field(description="The normalized hex color to report until discovery confirms it")
    set_at_monotonic: float = Field(description="time.monotonic() when the override was set, for TTL expiry")


class _WorkspaceNameOverride(FrozenModel):
    """A short-lived optimistic workspace name set by a UI-initiated rename."""

    display_name: str = Field(
        description="The optimistic human-readable display name to report until discovery confirms it"
    )
    host_name: str | None = Field(
        description="The optimistic normalized host-name slug, or None when only the display name changed"
    )
    set_at_monotonic: float = Field(description="time.monotonic() when the override was set, for TTL expiry")


# Sized for the slowest legitimate stop/start round-trip (a cloud VM's first stop
# can run ~20 min; see workspace_lifecycle.HOST_STOP_TIMEOUT_SECONDS) plus
# discovery reconcile headroom. Purely a backstop: a retention is normally dropped
# the moment discovery re-lists the host, long before this.
_HOST_TRANSITION_RETENTION_CAP_SECONDS: Final[float] = 1500.0


class _HostTransitionRetention(FrozenModel):
    """A host's agents captured when a UI-initiated stop/start began.

    A cloud VM briefly leaves the discovery snapshot mid stop/start (deallocating,
    not yet in the provider's offline bucket). During that window its workspace
    would vanish from every ``list_active_workspace_ids`` surface -- and, unlike a
    frontend grace timer, that loss survives a page reload. Retaining the
    pre-transition agents keeps the row (and its display info) present until
    discovery re-lists the host or the cap elapses.
    """

    agents: tuple[DiscoveredAgent, ...] = Field(
        description="The host's discovered agents at the moment the action began"
    )
    set_at_monotonic: float = Field(description="time.monotonic() when captured, for the safety cap")


# Private attributes that are machinery rather than state the resolver answers
# from, so changing them never wakes the change callbacks.
_UNOBSERVED_PRIVATE_ATTRS: Final[frozenset[str]] = frozenset(
    {"_lock", "_on_change_callbacks", "_logged_malformed_color_agents", "_agents_snapshot_count"}
)


class MngrCliBackendResolver(BackendResolverInterface):
    """Resolves backend URLs from continuously-updated state.

    State is updated externally via update_agents() and update_services() methods.
    In production, a MngrStreamManager calls these methods from background threads
    that stream data from `mngr observe --discovery-only` and `mngr event --follow`.

    All reads are thread-safe via an internal lock.
    """

    last_good_agents_path: Path | None = Field(
        default=None,
        description=(
            "Optional JSON file recording the last-good per-host agent topology. "
            "Updated as discovery completely enumerates a host (the system-services "
            "agent is present); consulted by ``get_system_services_agent_id`` when "
            "live discovery has dropped the host (the SSH-dead failure mode). When "
            "None, the topology is in-memory only."
        ),
    )

    _agents_result: ParsedAgentsResult = PrivateAttr(default_factory=ParsedAgentsResult)
    # How many agent snapshots have been applied, including ones that changed
    # nothing (and so fired no change callback): a listing read beside a higher
    # count than an earlier one is from a newer snapshot even when it reads the
    # same. Unobserved, so applying an unchanged snapshot still wakes nobody.
    _agents_snapshot_count: int = PrivateAttr(default=0)
    _services_by_agent: dict[str, dict[str, str]] = PrivateAttr(default_factory=dict)
    # agent_id_str -> {service_name: registered SVG icon markup}. Parallel to
    # _services_by_agent; untrusted workspace content, sanitized by consumers.
    _icons_by_agent: dict[str, dict[str, str]] = PrivateAttr(default_factory=dict)
    # agent_id_str -> {service_name: how the Share tab offers it}; a service whose
    # registration did not say (an older workspace) is absent.
    _share_kinds_by_agent: dict[str, dict[str, ServiceShareKind]] = PrivateAttr(default_factory=dict)
    # agent_id_str -> {service_name: origin label}. Parallel to _services_by_agent,
    # carrying each service's public origin hostname label (``<name>-<rand>``).
    # A service missing here (a legacy row with no label) falls back to its name.
    _labels_by_agent: dict[str, dict[str, str]] = PrivateAttr(default_factory=dict)
    # agent_id_str -> {service_name: display name}. Parallel to _services_by_agent,
    # carrying what users read for each service; a service missing here has none.
    _display_names_by_agent: dict[str, dict[str, str]] = PrivateAttr(default_factory=dict)
    _initial_discovery_done: bool = PrivateAttr(default=False)
    _provider_by_name: dict[ProviderInstanceName, DiscoveredProvider] = PrivateAttr(default_factory=dict)
    _error_by_provider_name: dict[ProviderInstanceName, DiscoveryError] = PrivateAttr(default_factory=dict)
    # Timestamp (UTC) of the most recently received discovery event of any kind.
    # Carried by the providers frame as its "time since last discovery event" and used
    # by the discovery-health watchdog's stall detection.
    _last_event_at: datetime | None = PrivateAttr(default=None)
    # Most recent per-provider snapshot time, keyed by provider name. Each provider
    # is discovered on its own decoupled loop and emits its own snapshot, so
    # freshness is tracked per provider rather than via a single global snapshot:
    # the aggregate (max across providers) is the providers frame's "time since
    # last full discovery event" counter, while a workspace's recovery redirect
    # gates on its own provider's entry.
    _last_snapshot_at_by_provider: dict[ProviderInstanceName, datetime] = PrivateAttr(default_factory=dict)
    # Per-provider time of the latest state-current snapshot whose poll ran to
    # completion (clean, or failed at the provider). A poll that only timed out
    # did not complete, so it does not advance this.
    _last_completed_poll_at_by_provider: dict[ProviderInstanceName, datetime] = PrivateAttr(default_factory=dict)
    # Per-provider host ids that the poll behind ``_last_completed_poll_at_by_provider``
    # could not read within its per-host timeout, so their state predates it.
    _unread_host_ids_by_provider: dict[ProviderInstanceName, frozenset[str]] = PrivateAttr(default_factory=dict)
    # Host-id set of each provider's latest CLEAN (error-free, state-current)
    # snapshot this session. Positive evidence for ``is_host_positively_absent``:
    # only a clean snapshot enumerates everything its provider manages, so only
    # absence from one proves a host is gone rather than unreachable or simply
    # not yet discovered. Errored snapshots never land here, and neither do the
    # errored pre-start replay and the errored sleep-straddling poll, whose
    # errors (and state-current claims) ``forward_cli`` drops; a CLEAN pre-start
    # replay does land here -- it is a real poll from while Imbue Studio was closed, so
    # it postdates every host this client could hold a destroy marker for -- and
    # so does a clean sleep-straddling poll, which completed after the wake.
    _clean_snapshot_host_ids_by_provider: dict[ProviderInstanceName, frozenset[str]] = PrivateAttr(
        default_factory=dict
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _on_change_callbacks: list[Callable[[], None]] = PrivateAttr(default_factory=list)
    # host_id_str -> a short-lived optimistic state set by a UI lifecycle action, masking discovery
    # in ``get_host_state`` until discovery agrees or the TTL elapses. Guarded by _lock. Only ever
    # holds a real RUNNING/STOPPED-style transition -- never DESTROYED -- so it cannot affect the
    # DESTROYED-only filtering in ``list_active_workspace_ids``.
    _host_state_override_by_host_id: dict[str, _HostStateOverride] = PrivateAttr(default_factory=dict)
    # agent_id_str -> a short-lived optimistic workspace name set by a UI-initiated
    # rename, masking discovery in ``get_workspace_name`` / ``get_host_name`` until
    # discovery re-reads the renamed labels (or the TTL elapses). Guarded by _lock.
    _workspace_name_override_by_agent_id: dict[str, _WorkspaceNameOverride] = PrivateAttr(default_factory=dict)
    # agent_id_str -> the color a UI pick is writing, masking discovery in
    # ``get_workspace_color`` until discovery re-reads the label, the write
    # fails, or the TTL elapses. Guarded by _lock.
    _workspace_color_override_by_agent_id: dict[str, _WorkspaceColorOverride] = PrivateAttr(default_factory=dict)
    # host_id_str -> the host's agents captured when a UI-initiated stop/start
    # began, so the workspace row survives the brief discovery gap while the VM
    # transitions (see _HostTransitionRetention). Guarded by _lock; swept once
    # discovery re-lists the host or the safety cap elapses.
    _transition_retention_by_host_id: dict[str, _HostTransitionRetention] = PrivateAttr(default_factory=dict)
    # host_id_str -> the agents last completely enumerated on that host (the
    # in-memory image of the persisted last-good topology). Updated under
    # _lock by update_agents; read by get_system_services_agent_id as the
    # fallback when live discovery has lost the host.
    _last_good_agents_by_host: dict[str, tuple[_AgentRecord, ...]] = PrivateAttr(default_factory=dict)
    # Set of agent ids for which we've already logged a malformed-color-label
    # warning, so the log line fires once per agent rather than on every SSE
    # tick. Plain set is fine -- get_workspace_color holds ``_lock`` while
    # mutating it.
    _logged_malformed_color_agents: set[str] = PrivateAttr(default_factory=set)

    def model_post_init(self, __context: object) -> None:
        """Load the persisted last-good agent topology from disk, if configured."""
        if self.last_good_agents_path is not None:
            self._last_good_agents_by_host = dict(
                _read_last_good_agent_topology(self.last_good_agents_path).agents_by_host
            )

    def add_on_change_callback(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked whenever agent or service data changes.

        Callbacks are invoked synchronously from the thread that made the change
        (typically a MngrStreamManager background thread). Keep callbacks fast
        and non-blocking -- they should just signal an event, not do real work.

        Call remove_on_change_callback() with the same callable to unregister it.
        """
        with self._lock:
            self._on_change_callbacks.append(callback)

    def remove_on_change_callback(self, callback: Callable[[], None]) -> None:
        """Unregister a previously registered change callback.

        Safe to call even if the callback is not currently registered (no-op).
        """
        with self._lock:
            try:
                self._on_change_callbacks.remove(callback)
            except ValueError:
                pass

    def _fire_on_change(self) -> None:
        """Invoke all registered change callbacks.

        Takes a snapshot of the callbacks list under the lock, then calls each
        callback outside the lock to avoid holding the lock during potentially
        blocking operations.
        """
        with self._lock:
            callbacks = list(self._on_change_callbacks)
        for callback in callbacks:
            try:
                callback()
            except (OSError, RuntimeError) as e:
                logger.warning("Resolver change callback failed: {}", e)

    def _observable_state_locked(self) -> dict[str, object]:
        """Copy every private attribute except ``_UNOBSERVED_PRIVATE_ATTRS`` for comparison. Must hold ``self._lock``.

        Covering every private attribute by default means new state needs no
        registration to wake listeners. The copy is one level deep, so state
        must be updated by replacing a container's entries, never by editing a
        nested value in place.
        """
        private_state = self.__pydantic_private__
        assert private_state is not None
        return {
            name: copy.copy(value) for name, value in private_state.items() if name not in _UNOBSERVED_PRIVATE_ATTRS
        }

    @contextmanager
    def _changing_state(self) -> Generator[None, None, None]:
        """Hold ``self._lock`` for a mutation, then fire change callbacks if observable state differs."""
        with self._lock:
            state_before = self._observable_state_locked()
            yield
            is_changed = self._observable_state_locked() != state_before
        if is_changed:
            self._fire_on_change()

    def notify_change(self) -> None:
        """Public wake-up for the chrome listeners after an external state mutation.

        ``_fire_on_change`` is fired internally on agent/service updates, but
        some state the chrome derives from lives outside this resolver (the
        request inbox, the signed-in accounts). Producers of that state call
        this so the listeners re-derive now instead of at the next poll tick.
        """
        self._fire_on_change()

    def update_agents(self, result: ParsedAgentsResult) -> None:
        """Replace the known agent list and SSH info. Thread-safe.

        Also folds the new agent list into the last-good per-host topology:
        each host whose snapshot includes the ``system-services`` agent (a
        complete enumeration) has its record refreshed and written through to
        the on-disk topology (if configured). Hosts with an incomplete view --
        or absent from the snapshot entirely (transient discovery loss) --
        keep their last complete record; that is the entire point of the
        topology. A host observed in a terminal ``DESTROYED`` state is pruned
        from the topology (and never re-added), so a workspace the user
        destroyed stops counting as restorable. (Absence from a *clean
        per-provider snapshot* also prunes, via :meth:`update_providers`.)
        """
        path = self.last_good_agents_path
        topology_to_write: _LastGoodAgentTopology | None = None
        with self._changing_state():
            self._agents_result = result
            self._agents_snapshot_count += 1
            self._initial_discovery_done = True
            self._sweep_host_state_overrides_locked(result.host_state_by_host_id)
            self._sweep_transition_retentions_locked(result)
            self._sweep_workspace_name_overrides_locked()
            self._sweep_workspace_color_overrides_locked()
            if (
                self._merge_last_good_topology_locked(result.discovered_agents, result.host_state_by_host_id)
                and path is not None
            ):
                topology_to_write = _LastGoodAgentTopology(agents_by_host=dict(self._last_good_agents_by_host))
        if path is not None and topology_to_write is not None:
            _write_last_good_agent_topology(path, topology_to_write)

    def _sweep_host_state_overrides_locked(self, discovery_state_by_host_id: Mapping[str, HostState]) -> None:
        """Drop optimistic overrides that the fresh snapshot has confirmed or that have expired.

        Keeps the override map bounded to genuinely-still-pending overrides (so a
        host that has since left discovery never lingers) without firing on-change
        itself -- the surrounding ``update_agents`` fires at most once. Must be
        called with ``self._lock`` held.
        """
        now = time.monotonic()
        for host_id_str in tuple(self._host_state_override_by_host_id):
            override = self._host_state_override_by_host_id[host_id_str]
            discovery_state = discovery_state_by_host_id.get(host_id_str)
            agreed = _does_discovery_confirm_override(override.state, discovery_state)
            expired = (now - override.set_at_monotonic) > _HOST_STATE_OVERRIDE_TTL_SECONDS
            if agreed or expired:
                del self._host_state_override_by_host_id[host_id_str]
                logger.info(
                    "host-state override for {} dropped by sweep ({}): override={} discovery={} age={:.1f}s",
                    host_id_str,
                    "discovery-agreed" if agreed else "ttl-expired",
                    override.state.value,
                    discovery_state.value if discovery_state is not None else None,
                    now - override.set_at_monotonic,
                )

    def _sweep_transition_retentions_locked(self, result: ParsedAgentsResult) -> None:
        """Drop retentions whose host discovery has re-listed, or that hit the safety cap.

        Once the fresh snapshot again includes the host -- as a live agent or a
        known host state (e.g. the provider's offline bucket now reporting it
        STOPPED) -- the real row is back and the retention is unnecessary. The cap
        bounds a retention whose host never returns so it cannot linger forever.
        Must hold ``self._lock``.
        """
        present_host_ids = {str(agent.host_id) for agent in result.discovered_agents}
        present_host_ids.update(result.host_state_by_host_id)
        now = time.monotonic()
        for host_id_str in tuple(self._transition_retention_by_host_id):
            retention = self._transition_retention_by_host_id[host_id_str]
            if (
                host_id_str in present_host_ids
                or (now - retention.set_at_monotonic) > _HOST_TRANSITION_RETENTION_CAP_SECONDS
            ):
                del self._transition_retention_by_host_id[host_id_str]

    def _sweep_workspace_name_overrides_locked(self) -> None:
        """Drop name overrides that the current snapshot has confirmed or that have expired.

        Reads ``self._agents_result`` (already replaced with the fresh snapshot by
        the caller), so an override is dropped once discovery reports the same
        display name (and host name, if the slug changed). Keeps the map bounded to
        genuinely-still-pending renames without firing on-change itself -- the
        surrounding ``update_agents`` fires at most once. Must hold ``self._lock``.
        """
        now = time.monotonic()
        for agent_id_str in tuple(self._workspace_name_override_by_agent_id):
            override = self._workspace_name_override_by_agent_id[agent_id_str]
            agent_id = AgentId(agent_id_str)
            display_agrees = self._discovery_workspace_display_name_locked(agent_id) == override.display_name
            host_agrees = (
                override.host_name is None or self._discovery_host_name_locked(agent_id) == override.host_name
            )
            if (display_agrees and host_agrees) or (
                now - override.set_at_monotonic
            ) > _WORKSPACE_NAME_OVERRIDE_TTL_SECONDS:
                del self._workspace_name_override_by_agent_id[agent_id_str]

    def _sweep_workspace_color_overrides_locked(self) -> None:
        """Drop color overrides the current snapshot has confirmed or that have expired. Must hold self._lock."""
        now = time.monotonic()
        for agent_id_str in tuple(self._workspace_color_override_by_agent_id):
            override = self._workspace_color_override_by_agent_id[agent_id_str]
            is_confirmed = self._discovery_workspace_color_locked(AgentId(agent_id_str)) == override.color_hex
            if is_confirmed or (now - override.set_at_monotonic) > _WORKSPACE_COLOR_OVERRIDE_TTL_SECONDS:
                del self._workspace_color_override_by_agent_id[agent_id_str]

    def _merge_last_good_topology_locked(
        self, agents: tuple[DiscoveredAgent, ...], host_state_by_host_id: Mapping[str, HostState]
    ) -> bool:
        """Fold a fresh discovery snapshot into the last-good per-host topology.

        Only hosts whose snapshot includes the system-services agent are
        treated as completely enumerated and overwrite their prior record;
        hosts with an incomplete view (or absent from the snapshot) keep their
        last complete record. Must be called with ``self._lock`` held.

        A host observed in a terminal ``HostState.DESTROYED`` state is instead
        dropped from the topology (and skipped by the add path, so a lingering
        destroyed host that is still enumerated during the provider's
        destroyed-host persistence window does not thrash it back in). A host
        that is merely absent from this (aggregated) snapshot is deliberately
        retained -- a transient discovery loss must not erase it; the other
        removal path is ``_prune_last_good_for_clean_snapshot_locked``, where a
        clean per-provider snapshot authoritatively drops its provider's
        vanished hosts.

        Returns True if any host record changed (so the caller persists).
        """
        agents_by_host: dict[str, list[DiscoveredAgent]] = {}
        for agent in agents:
            agents_by_host.setdefault(str(agent.host_id), []).append(agent)
        changed = False
        for host_id_str, host_agents in agents_by_host.items():
            # Never (re-)record a host observed DESTROYED; the prune below owns removal.
            if host_state_by_host_id.get(host_id_str) is HostState.DESTROYED:
                continue
            if find_host_system_services_agent(host_agents) is None:
                continue
            new_records = tuple(_to_agent_record(agent) for agent in host_agents)
            if self._last_good_agents_by_host.get(host_id_str) != new_records:
                self._last_good_agents_by_host[host_id_str] = new_records
                changed = True
        # Prune any remembered host now observed DESTROYED -- and ONLY DESTROYED,
        # never a host merely missing from this snapshot (see the docstring).
        for host_id_str in tuple(self._last_good_agents_by_host):
            if host_state_by_host_id.get(host_id_str) is HostState.DESTROYED:
                del self._last_good_agents_by_host[host_id_str]
                changed = True
        return changed

    def update_providers(
        self,
        provider_name: ProviderInstanceName,
        provider: DiscoveredProvider | None,
        error: DiscoveryError | None,
        last_snapshot_at: datetime,
        clean_snapshot_host_ids: tuple[str, ...] | None = None,
        # False when this snapshot tells us nothing current about the provider, so its
        # time must not advance the provider's freshness. Only the errored pre-start
        # replay and the errored poll that straddled a sleep pass False -- see the
        # caller in ``forward_cli`` for why.
        is_snapshot_state_current: bool = True,
        # The hosts this poll could not read within its per-host timeout (the
        # snapshot's ``unknown_host_ids``): their state is an earlier poll's.
        unread_host_ids: tuple[str, ...] = (),
    ) -> None:
        """Merge one provider's discovery snapshot into provider state. Thread-safe.

        Per-provider MERGE, not a wholesale replace: a ``ProviderDiscoverySnapshotEvent``
        is authoritative only for ``provider_name``, so this touches just that
        provider's entry in the providers list, its error state, its
        last-snapshot time and (unless the poll only timed out) its
        last-completed-poll time and the hosts that poll could not read,
        leaving every other provider untouched (a snapshot for
        one provider must never erase another provider's error). A provider that
        errored this poll (``provider`` is None, ``error`` set) keeps any prior
        ``DiscoveredProvider`` entry -- the panel renders it from the error map --
        and records its error; a clean poll clears any prior error for it.
        ``_last_event_at`` is bumped to the latest snapshot time since a snapshot is
        also a discovery event. Incremental events update ``_last_event_at`` only,
        via :meth:`record_discovery_event_received`.

        ``clean_snapshot_host_ids`` is the full host-id set an error-free
        snapshot reported for this provider (unknown-state hosts included by
        the caller). A clean snapshot is authoritative for its provider, so any
        remembered last-good host attributed to this provider and absent from
        the set is positively gone and pruned (and the pruned topology
        persisted). Callers MUST pass None for an errored snapshot -- the
        provider's hosts are unreachable, not absent.

        ``is_snapshot_state_current=False`` records everything except the
        provider's freshness. ``last_snapshot_at`` answers "has discovery had
        its chance to report this provider yet", and consumers read a recorded
        time as proof that it has -- so a snapshot that carries no usable state
        must not set it, or the provider reads as healthy-and-empty rather than
        not-yet-known. It still bumps ``_last_event_at``, which only tracks that
        *some* discovery traffic arrived.
        """
        path = self.last_good_agents_path
        topology_to_write: _LastGoodAgentTopology | None = None
        with self._changing_state():
            if provider is not None:
                self._provider_by_name[provider_name] = provider
            if error is not None:
                self._error_by_provider_name[provider_name] = error
            else:
                self._error_by_provider_name.pop(provider_name, None)
            if is_snapshot_state_current:
                self._last_snapshot_at_by_provider[provider_name] = last_snapshot_at
                if error is None or error.type_name != PROVIDER_DISCOVERY_TIMEOUT_ERROR_TYPE_NAME:
                    self._last_completed_poll_at_by_provider[provider_name] = last_snapshot_at
                    self._unread_host_ids_by_provider[provider_name] = frozenset(unread_host_ids)
            # Record positive-evidence host sets only from clean, state-current
            # snapshots: an errored snapshot's hosts are unreachable (not
            # absent), and a snapshot whose state-current claim the caller
            # dropped (the errored pre-start replay or the errored
            # sleep-straddling poll -- see ``forward_cli``) carries no usable
            # state -- either would let absence be mistaken for gone-ness. A
            # clean pre-start replay stays eligible: it is a real enumeration
            # from while Imbue Studio was closed.
            if error is None and clean_snapshot_host_ids is not None and is_snapshot_state_current:
                self._clean_snapshot_host_ids_by_provider[provider_name] = frozenset(clean_snapshot_host_ids)
            if self._last_event_at is None or last_snapshot_at > self._last_event_at:
                self._last_event_at = last_snapshot_at
            if (
                error is None
                and clean_snapshot_host_ids is not None
                and self._prune_last_good_for_clean_snapshot_locked(provider_name, clean_snapshot_host_ids)
                and path is not None
            ):
                topology_to_write = _LastGoodAgentTopology(agents_by_host=dict(self._last_good_agents_by_host))
        if path is not None and topology_to_write is not None:
            _write_last_good_agent_topology(path, topology_to_write)

    def list_last_good_provider_names(self) -> set[str]:
        """The provider instances the persisted last-good topology attributes hosts to."""
        with self._lock:
            return {
                str(record.provider_name) for records in self._last_good_agents_by_host.values() for record in records
            }

    def forget_providers(self, provider_names: AbstractSet[str]) -> None:
        """Drop every trace of provider instances that no longer exist on this device.

        A connection that was removed (or re-homed to another device) or an
        account that signed out takes its ``[providers.*]`` block with it, so
        no snapshot for the instance ever arrives again: nothing would otherwise
        prune its hosts from the last-good topology, and they would keep
        rendering as running machines of this device forever (and surviving
        restarts through the persisted topology).
        """
        if not provider_names:
            return
        names = {ProviderInstanceName(name) for name in provider_names}
        path = self.last_good_agents_path
        topology_to_write: _LastGoodAgentTopology | None = None
        with self._changing_state():
            for name in names:
                self._provider_by_name.pop(name, None)
                self._error_by_provider_name.pop(name, None)
                self._last_snapshot_at_by_provider.pop(name, None)
                self._last_completed_poll_at_by_provider.pop(name, None)
                self._unread_host_ids_by_provider.pop(name, None)
                self._clean_snapshot_host_ids_by_provider.pop(name, None)
            is_topology_changed = False
            for host_id_str in tuple(self._last_good_agents_by_host):
                records = self._last_good_agents_by_host[host_id_str]
                if not any(record.provider_name in names for record in records):
                    continue
                del self._last_good_agents_by_host[host_id_str]
                is_topology_changed = True
                logger.info("Forgot last-good host {}: its provider instance no longer exists here", host_id_str)
            if is_topology_changed and path is not None:
                topology_to_write = _LastGoodAgentTopology(agents_by_host=dict(self._last_good_agents_by_host))
        if path is not None and topology_to_write is not None:
            _write_last_good_agent_topology(path, topology_to_write)

    def _prune_last_good_for_clean_snapshot_locked(
        self, provider_name: ProviderInstanceName, snapshot_host_ids: tuple[str, ...]
    ) -> bool:
        """Drop remembered last-good hosts a clean provider snapshot no longer reports.

        An error-free snapshot enumerates everything its provider manages, so a
        remembered host attributed to that provider and absent from it is
        positively gone (destroyed or reaped while this client was not
        watching), not merely un-enumerated -- unlike absence from an errored
        or partial view, which never reaches this path. This complements the
        DESTROYED-observation prune in ``_merge_last_good_topology_locked``,
        covering hosts that vanish without this client ever seeing a DESTROYED
        state. Hosts of other providers are untouched. Must hold ``self._lock``.

        Returns True if any host record was removed (so the caller persists).
        """
        present = set(snapshot_host_ids)
        changed = False
        for host_id_str in tuple(self._last_good_agents_by_host):
            if host_id_str in present:
                continue
            records = self._last_good_agents_by_host[host_id_str]
            if not any(record.provider_name == provider_name for record in records):
                continue
            del self._last_good_agents_by_host[host_id_str]
            changed = True
            logger.info(
                "Pruned last-good host {}: absent from a clean {} discovery snapshot", host_id_str, provider_name
            )
        return changed

    def record_discovery_event_received(self, event_at: datetime) -> None:
        """Bump ``_last_event_at`` for an incremental (non-snapshot) discovery event."""
        with self._changing_state():
            if self._last_event_at is None or event_at > self._last_event_at:
                self._last_event_at = event_at

    def list_providers(self) -> tuple[DiscoveredProvider, ...]:
        """Return the providers from the most recent per-provider discovery snapshots."""
        with self._lock:
            return tuple(self._provider_by_name.values())

    def get_provider_errors(self) -> dict[ProviderInstanceName, DiscoveryError]:
        """Return errored providers keyed by provider name."""
        with self._lock:
            return dict(self._error_by_provider_name)

    def get_freshness_timestamps(self) -> tuple[datetime | None, datetime | None]:
        """Return ``(last_event_at, aggregate_last_snapshot_at)`` for the providers frame.

        The aggregate is the most recent per-provider snapshot time across all
        providers (``None`` until any snapshot has arrived). Callers that need the
        freshness of a *single* workspace's provider must use
        :meth:`get_last_snapshot_at_for_provider` instead.
        """
        with self._lock:
            aggregate = max(self._last_snapshot_at_by_provider.values(), default=None)
            return self._last_event_at, aggregate

    def get_last_snapshot_at_for_provider(self, provider_name: ProviderInstanceName) -> datetime | None:
        """Return the most recent snapshot time for ``provider_name``, or None if it has none yet."""
        with self._lock:
            return self._last_snapshot_at_by_provider.get(provider_name)

    def get_last_completed_poll_at_for_provider(self, provider_name: ProviderInstanceName) -> datetime | None:
        """Return when ``provider_name``'s discovery last ran to completion, or None if it has not yet.

        A completed poll is a clean one or one that failed at the provider; either
        reports what the provider said. A poll that ran past its timeout did not
        complete and leaves this where it was.
        """
        with self._lock:
            return self._last_completed_poll_at_by_provider.get(provider_name)

    def is_host_unread_by_last_completed_poll(self, provider_name: ProviderInstanceName, host_id: HostId) -> bool:
        """Whether ``provider_name``'s last completed poll could not read ``host_id`` within its per-host timeout.

        Such a poll completes, but the host's state it leaves in place was read by an earlier one.
        """
        with self._lock:
            return str(host_id) in self._unread_host_ids_by_provider.get(provider_name, frozenset())

    def update_services(
        self,
        agent_id: AgentId,
        services: dict[str, str],
        labels: dict[str, str] | None = None,
        icons: dict[str, str] | None = None,
        display_names: dict[str, str] | None = None,
        share_kinds: dict[str, ServiceShareKind] | None = None,
    ) -> None:
        """Replace the known services (and their origin labels, icons, display names, and share kinds) for one agent.

        Thread-safe.

        ``labels`` maps each service name to its public origin hostname label
        (``<name>-<rand>``). Services absent from it (legacy rows written before
        labels existed) have no label and therefore no share link.
        ``icons`` maps each service name to its registered SVG icon markup;
        services absent from it have none.
        ``display_names`` maps each service name to what users read for it;
        services absent from it have none and are shown by their service name.
        ``share_kinds`` maps each service name to how the Share tab offers it;
        services absent from it did not say.
        """
        with self._changing_state():
            self._services_by_agent[str(agent_id)] = dict(services)
            self._labels_by_agent[str(agent_id)] = dict(labels or {})
            self._icons_by_agent[str(agent_id)] = dict(icons or {})
            self._display_names_by_agent[str(agent_id)] = dict(display_names or {})
            self._share_kinds_by_agent[str(agent_id)] = dict(share_kinds or {})

    def get_backend_url(self, agent_id: AgentId, service_name: ServiceName) -> str | None:
        with self._lock:
            services = self._services_by_agent.get(str(agent_id), {})
            return services.get(str(service_name))

    def list_services_for_agent(self, agent_id: AgentId) -> tuple[ServiceName, ...]:
        with self._lock:
            services = self._services_by_agent.get(str(agent_id), {})
            return tuple(ServiceName(name) for name in sorted(services.keys()))

    def list_service_labels_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        with self._lock:
            labels = self._labels_by_agent.get(str(agent_id), {})
            return {ServiceName(name): label for name, label in labels.items() if label}

    def list_service_icons_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        with self._lock:
            icons = self._icons_by_agent.get(str(agent_id), {})
            return {ServiceName(name): icon for name, icon in icons.items() if icon}

    def list_service_share_kinds_for_agent(self, agent_id: AgentId) -> dict[ServiceName, ServiceShareKind]:
        with self._lock:
            share_kinds = self._share_kinds_by_agent.get(str(agent_id), {})
            return {ServiceName(name): share_kind for name, share_kind in share_kinds.items()}

    def list_service_display_names_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        with self._lock:
            display_names = self._display_names_by_agent.get(str(agent_id), {})
            return {ServiceName(name): value for name, value in display_names.items() if value}

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        with self._lock:
            return self._agents_result.agent_ids

    def list_discovered_agents(self) -> tuple[DiscoveredAgent, ...]:
        """Return the full ``DiscoveredAgent`` records from the latest discovery snapshot.

        Unlike :meth:`list_known_agent_ids`, this exposes the typed
        ``host_id`` / ``agent_name`` / ``labels`` alongside each id so
        callers that need to act on agent-host pairs (e.g. the latchkey
        auto-register callback) do not have to do N+1 lookups via
        :meth:`get_agent_display_info` and re-parse stringified ids.
        """
        with self._lock:
            return self._agents_result.discovered_agents

    def get_discovered_agents_snapshot(self) -> DiscoveredAgentsSnapshot:
        """The latest discovery snapshot's agents together with the count of snapshots applied so far.

        For a caller that acts on a listing only once a *newer* snapshot has
        confirmed it: two reads whose counts differ came from two different
        snapshots, however alike their agents read, which
        :meth:`list_discovered_agents` alone cannot tell.
        """
        with self._lock:
            return DiscoveredAgentsSnapshot(
                snapshot_count=self._agents_snapshot_count, agents=self._agents_result.discovered_agents
            )

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        """Return agent IDs that are primary workspace agents.

        Filters for agents with the ``is_primary`` label (the per-host
        services agent that identifies a workspace). Includes workspaces on
        DESTROYED hosts; see the interface docstring.
        """
        with self._lock:
            return tuple(
                agent.agent_id for agent in self._agents_result.discovered_agents if "is_primary" in agent.labels
            )

    def list_active_workspace_ids(self) -> tuple[AgentId, ...]:
        """Return primary workspace agent IDs whose host is not DESTROYED.

        A destroyed host lingers in discovery for the provider's destroyed-host
        persistence window; its workspace agents stay in the snapshot but should
        drop off every active surface. Filtering here (rather than removing the
        agents from the snapshot) keeps the full set available via
        :meth:`list_known_workspace_ids` for a future restore view.
        """
        return tuple(self.list_active_workspace_host_states())

    def list_active_workspace_host_states(self) -> Mapping[AgentId, HostState | None]:
        """The active primary workspace agents, each with its host's state, in one locked pass."""
        with self._lock:
            host_state_by_host_id = self._agents_result.host_state_by_host_id
            active: dict[AgentId, HostState | None] = {
                agent.agent_id: self._resolve_host_state_locked(str(agent.host_id))
                for agent in self._agents_result.discovered_agents
                if "is_primary" in agent.labels
                and host_state_by_host_id.get(str(agent.host_id)) is not HostState.DESTROYED
            }
            # Rows for hosts mid UI-initiated stop/start that have transiently
            # left the live snapshot are kept from the captured pre-transition
            # agents, so the row survives a page reload until discovery re-lists
            # the host (then the retention is swept). Only hosts absent from the
            # live snapshot need this; a still-listed host is already in active.
            live_host_ids = {str(agent.host_id) for agent in self._agents_result.discovered_agents}
            for host_id_str, retention in self._transition_retention_by_host_id.items():
                if host_id_str in live_host_ids:
                    continue
                for agent in retention.agents:
                    if "is_primary" in agent.labels:
                        active[agent.agent_id] = self._resolve_host_state_locked(host_id_str)
            return active

    def list_restorable_workspace_ids(self) -> tuple[AgentId, ...]:
        """Union of live primary-workspace agents and last-good workspace agents.

        The live set is the ``is_primary`` agents in the current snapshot whose
        host is not observed DESTROYED: a restore view declines to drop a
        workspace on mere absence (a slow cold-start snapshot), but a host
        positively observed DESTROYED -- which lingers in discovery for the
        provider's destroyed-host persistence window -- is genuinely gone and
        must not be restored. This mirrors the DESTROYED filter in
        :meth:`list_active_workspace_ids`. The last-good set is the persisted
        topology's system-services agents (the machines' primary agents, which
        carry that label live); ``_merge_last_good_topology_locked`` has already
        pruned any DESTROYED host from it. Unioning them means a workspace that
        exists but hasn't been re-discovered this session yet -- a slow provider
        on cold start -- stays recognized, so its window isn't dropped before
        discovery catches up, while a destroyed workspace drops out entirely.
        """
        with self._lock:
            host_state_by_host_id = self._agents_result.host_state_by_host_id
            ids: set[AgentId] = {
                agent.agent_id
                for agent in self._agents_result.discovered_agents
                if "is_primary" in agent.labels
                and host_state_by_host_id.get(str(agent.host_id)) is not HostState.DESTROYED
            }
            for records in self._last_good_agents_by_host.values():
                for record in records:
                    if str(record.agent_name) == SYSTEM_SERVICES_AGENT_NAME:
                        ids.add(record.agent_id)
            return tuple(ids)

    def list_restorable_workspace_host_ids(self) -> tuple[str, ...]:
        """Host coordinates of the restorable workspaces (see :meth:`list_restorable_workspace_ids`).

        Mirrors that method's union exactly, in host coordinates: the hosts of
        live ``is_primary`` agents that are not observed DESTROYED, plus the
        last-good topology's hosts whose records include the system-services
        agent. Persisted window URLs are host-keyed (``/goto/<host-id>/``), so
        the restore filter needs this set alongside the agent-keyed one.
        """
        with self._lock:
            host_state_by_host_id = self._agents_result.host_state_by_host_id
            host_ids: set[str] = {
                str(agent.host_id)
                for agent in self._agents_result.discovered_agents
                if "is_primary" in agent.labels
                and host_state_by_host_id.get(str(agent.host_id)) is not HostState.DESTROYED
            }
            for host_id_str, records in self._last_good_agents_by_host.items():
                if any(str(record.agent_name) == SYSTEM_SERVICES_AGENT_NAME for record in records):
                    host_ids.add(host_id_str)
            return tuple(sorted(host_ids))

    def get_host_state(self, host_id: HostId) -> HostState | None:
        """Return the host's lifecycle state, preferring a fresh optimistic override.

        Discovery is authoritative: an optimistic override (set by a UI-initiated
        Start/Stop) wins only until discovery agrees with it or its TTL elapses, at
        which point it is dropped here and discovery is returned. Returns None when
        neither an override nor discovery knows the host.
        """
        with self._lock:
            return self._resolve_host_state_locked(str(host_id))

    def is_host_reported_this_session(self, host_id: HostId) -> bool:
        """Whether a provider snapshot taken since the app started has reported ``host_id``.

        Until one has, what is known of the host is replayed from before the
        app started, so :meth:`get_host_state` may say it is running when it
        has stopped since.
        """
        with self._lock:
            return str(host_id) in self._agents_result.host_ids_reported_this_session

    def get_host_size(self, host_id: HostId) -> DiscoveredHostSize | None:
        with self._lock:
            return self._agents_result.host_size_by_host_id.get(str(host_id))

    def _resolve_host_state_locked(self, host_id_str: str) -> HostState | None:
        """The state of one host, override-aware. Must hold ``self._lock``."""
        discovery_state = self._agents_result.host_state_by_host_id.get(host_id_str)
        override = self._host_state_override_by_host_id.get(host_id_str)
        if override is None:
            return discovery_state
        agreed = _does_discovery_confirm_override(override.state, discovery_state)
        expired = (time.monotonic() - override.set_at_monotonic) > _HOST_STATE_OVERRIDE_TTL_SECONDS
        if agreed or expired:
            del self._host_state_override_by_host_id[host_id_str]
            logger.info(
                "host-state override for {} dropped ({}): override={} discovery={}",
                host_id_str,
                "discovery-agreed" if agreed else "ttl-expired",
                override.state.value,
                discovery_state.value if discovery_state is not None else None,
            )
            return discovery_state
        return override.state

    def is_host_positively_absent(self, provider_name: ProviderInstanceName, host_id: HostId) -> bool:
        """Whether ``provider_name``'s latest clean snapshot this session omits ``host_id``.

        See the interface docstring: no clean snapshot from the provider yet
        means no evidence, so False.
        """
        with self._lock:
            clean_host_ids = self._clean_snapshot_host_ids_by_provider.get(provider_name)
        if clean_host_ids is None:
            return False
        return str(host_id) not in clean_host_ids

    def set_host_state_override(self, host_id: HostId, state: HostState) -> None:
        """Optimistically override ``host_id``'s state until discovery confirms it; fires on-change."""
        logger.info("set_host_state_override({}, {})", host_id, state.value)
        with self._changing_state():
            self._host_state_override_by_host_id[str(host_id)] = _HostStateOverride(
                state=state, set_at_monotonic=time.monotonic()
            )

    def clear_host_state_override(self, host_id: HostId) -> None:
        """Drop any optimistic override for ``host_id``; fires on-change only if one was present."""
        with self._changing_state():
            self._host_state_override_by_host_id.pop(str(host_id), None)

    def set_workspace_name_override(self, agent_id: AgentId, display_name: str, host_name: str | None) -> None:
        """Optimistically override ``agent_id``'s workspace name until discovery confirms it; fires on-change."""
        with self._changing_state():
            self._workspace_name_override_by_agent_id[str(agent_id)] = _WorkspaceNameOverride(
                display_name=display_name, host_name=host_name, set_at_monotonic=time.monotonic()
            )

    def _fresh_workspace_name_override_locked(self, agent_id_str: str) -> _WorkspaceNameOverride | None:
        """Return the still-fresh name override for an agent, dropping it if its TTL has elapsed. Must hold self._lock."""
        override = self._workspace_name_override_by_agent_id.get(agent_id_str)
        if override is None:
            return None
        if (time.monotonic() - override.set_at_monotonic) > _WORKSPACE_NAME_OVERRIDE_TTL_SECONDS:
            del self._workspace_name_override_by_agent_id[agent_id_str]
            return None
        return override

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        """Return the workspace's human-readable display name, or None.

        Prefers a fresh optimistic override (set by a UI-initiated rename) over
        discovery so a just-renamed workspace shows its new name immediately.
        Otherwise reads the ``workspace_display_name`` label, falling back to the
        host name for legacy workspaces created before the display label existed.
        The host name (the normalized slug) is the canonical name; only the
        display label may diverge from it.
        """
        with self._lock:
            discovery_name = self._discovery_workspace_display_name_locked(agent_id)
            override = self._fresh_workspace_name_override_locked(str(agent_id))
            if override is None or discovery_name == override.display_name:
                return discovery_name
            return override.display_name

    def _discovery_workspace_display_name_locked(self, agent_id: AgentId) -> str | None:
        """Return the display name from the discovery snapshot alone (ignoring any override). Must hold self._lock."""
        for agent in agents_named_by_id(self._agents_result.discovered_agents, agent_id):
            display_name = agent.labels.get(WORKSPACE_DISPLAY_NAME_LABEL)
            if display_name:
                return display_name
            # Backwards-compat fallback for workspaces created before the
            # display label existed. Removable ~Sept 2026.
            return self._agents_result.host_name_by_host_id.get(str(agent.host_id))
        return None

    def get_host_name(self, agent_id: AgentId) -> str | None:
        """Return the normalized host name (slug) of the agent's host, or None.

        Prefers a fresh optimistic override (set by a UI-initiated rename that
        changed the slug) over discovery. This is the canonical, per-provider-
        unique name used for collision checks -- distinct from the human-readable
        display name returned by :meth:`get_workspace_name`.
        """
        with self._lock:
            discovery_host_name = self._discovery_host_name_locked(agent_id)
            override = self._fresh_workspace_name_override_locked(str(agent_id))
            if override is None or override.host_name is None or discovery_host_name == override.host_name:
                return discovery_host_name
            return override.host_name

    def _discovery_host_name_locked(self, agent_id: AgentId) -> str | None:
        """Return the host name from the discovery snapshot alone (ignoring any override). Must hold self._lock."""
        for agent in agents_named_by_id(self._agents_result.discovered_agents, agent_id):
            return self._agents_result.host_name_by_host_id.get(str(agent.host_id))
        return None

    def get_agent_label(self, agent_id: AgentId, label_key: str) -> str | None:
        """Return the value of an arbitrary mngr label for an agent, or None."""
        with self._lock:
            for agent in agents_named_by_id(self._agents_result.discovered_agents, agent_id):
                return agent.labels.get(label_key)
            return None

    def get_workspace_color(self, agent_id: AgentId) -> str | None:
        """Return the normalized ``#rrggbb`` color label for an agent.

        Prefers a fresh optimistic override (set while a UI color pick is being
        written) over discovery, so a pick shows everywhere at once. Otherwise
        returns ``None`` when the agent has no ``color`` label (callers
        fall back to the default workspace color). Defensively parses the stored
        value: if it is non-empty but not a recognized hex literal, logs
        once at WARNING and returns the default workspace color so the
        UI never crashes on a bad label. Mngr itself does not validate
        label values, so a hand-edited or future-version label might
        carry junk.
        """
        with self._lock:
            override = self._workspace_color_override_by_agent_id.get(str(agent_id))
            if override is not None:
                if (time.monotonic() - override.set_at_monotonic) <= _WORKSPACE_COLOR_OVERRIDE_TTL_SECONDS:
                    return override.color_hex
                del self._workspace_color_override_by_agent_id[str(agent_id)]
            return self._discovery_workspace_color_locked(agent_id)

    def _discovery_workspace_color_locked(self, agent_id: AgentId) -> str | None:
        """Return the color from the discovery snapshot alone (ignoring any override). Must hold self._lock."""
        for agent in agents_named_by_id(self._agents_result.discovered_agents, agent_id):
            raw = agent.labels.get(WORKSPACE_COLOR_LABEL)
            if raw is None:
                return None
            normalized = normalize_workspace_color(raw)
            if normalized is None:
                if str(agent_id) not in self._logged_malformed_color_agents:
                    logger.warning(
                        "Ignoring malformed color label {!r} for agent {}; "
                        "rendering as default. Repick in Workspace settings to fix.",
                        raw,
                        agent_id,
                    )
                    self._logged_malformed_color_agents.add(str(agent_id))
                return DEFAULT_WORKSPACE_COLOR
            return normalized
        return None

    def set_workspace_color_override(self, agent_id: AgentId, color_hex: str) -> None:
        """Optimistically report ``color_hex`` for ``agent_id`` until discovery confirms it; fires on-change."""
        with self._changing_state():
            self._workspace_color_override_by_agent_id[str(agent_id)] = _WorkspaceColorOverride(
                color_hex=color_hex, set_at_monotonic=time.monotonic()
            )

    def clear_workspace_color_override(self, agent_id: AgentId) -> None:
        """Drop ``agent_id``'s optimistic color, firing on-change when there was one."""
        with self._changing_state():
            self._workspace_color_override_by_agent_id.pop(str(agent_id), None)

    def set_workspace_color_locally(self, agent_id: AgentId, color_hex: str) -> bool:
        """Optimistically update the cached ``color`` label for an agent.

        Called by the settings POST handler after a successful ``mngr label``
        write so the SSE workspaces payload reflects the new color on the
        next emit -- without having to wait the ~10s discovery tick for
        the change to propagate back through ``mngr observe``.

        ``color_hex`` must already be normalized (``#rrggbb`` lowercase);
        the caller is responsible for validation. Returns True if the
        agent's cached label now reads ``color_hex``, False
        if the agent is not in the current snapshot (in which case the
        next discovery emit will pick up the on-disk label anyway).
        """
        with self._changing_state():
            updated_agents: list[DiscoveredAgent] = []
            found = False
            for agent in self._agents_result.discovered_agents:
                if agent.agent_id == agent_id:
                    found = True
                    new_labels = {**agent.labels, WORKSPACE_COLOR_LABEL: color_hex}
                    new_certified_data = {**agent.certified_data, "labels": new_labels}
                    updated_agents.append(
                        agent.model_copy_update(to_update(agent.field_ref().certified_data, new_certified_data))
                    )
                else:
                    updated_agents.append(agent)
            if not found:
                return False
            self._agents_result = self._agents_result.model_copy_update(
                to_update(self._agents_result.field_ref().discovered_agents, tuple(updated_agents))
            )
            self._logged_malformed_color_agents.discard(str(agent_id))
        return True

    def get_ssh_info(self, agent_id: AgentId) -> RemoteSSHInfo | None:
        """Return SSH info for the agent's host, or None for local agents."""
        with self._lock:
            return self._agents_result.ssh_info_by_agent_id.get(str(self._resolve_agent_id_locked(agent_id)))

    def get_published_endpoints(self, agent_id: AgentId) -> list[PublishedEndpoint]:
        with self._lock:
            resolved = str(self._resolve_agent_id_locked(agent_id))
            return list(self._agents_result.published_endpoints_by_agent_id.get(resolved, ()))

    def resolve_agent_id(self, agent_id: AgentId) -> AgentId:
        with self._lock:
            return self._resolve_agent_id_locked(agent_id)

    def _resolve_agent_id_locked(self, agent_id: AgentId) -> AgentId:
        """The agent ``agent_id`` names in the snapshot, else ``agent_id`` itself. Must hold ``self._lock``."""
        named = agents_named_by_id(self._agents_result.discovered_agents, agent_id)
        return named[0].agent_id if named else agent_id

    def get_system_services_agent_id(self, workspace_agent_id: AgentId) -> AgentId | None:
        """Return the ``system-services`` agent sharing the workspace agent's host.

        The workspace (claude) agent and the system-services agent run in the
        same container, so they share a host id. The lookup runs the same
        host-and-name search over the current discovery snapshot first; if that
        snapshot does not contain the host, it runs the identical search over
        the persisted last-good topology so a restart can still address the
        system-services agent.
        """
        with self._lock:
            workspace_agent_id = self._resolve_agent_id_locked(workspace_agent_id)
            live = _find_system_services_agent(
                (_to_agent_record(agent) for agent in self._agents_result.discovered_agents),
                workspace_agent_id,
            )
            if live is not None:
                return live
            last_good = (record for records in self._last_good_agents_by_host.values() for record in records)
            return _find_system_services_agent(last_good, workspace_agent_id)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        """Return display info from discovered agent data.

        Falls back to a lifecycle-transition retention when the agent has
        transiently left the live snapshot (its host is mid stop/start), so the
        retained row still renders name/provider/host until discovery returns.
        """
        with self._lock:
            # Sorted by host id so a duplicated agent id (unique per host, not
            # globally, e.g. mid-migration) resolves to the same machine on
            # every refresh rather than flapping with discovery order.
            live_matches = sorted(
                agents_named_by_id(self._agents_result.discovered_agents, agent_id),
                key=lambda agent: str(agent.host_id),
            )
            _warn_if_agent_id_spans_machines(agent_id, [agent.host_id for agent in live_matches])
            if live_matches:
                return _display_info_from_agent(live_matches[0])
            for retention in self._transition_retention_by_host_id.values():
                for agent in retention.agents:
                    if agent.agent_id == agent_id:
                        return _display_info_from_agent(agent)
            return None

    def get_discovered_provider_name(self, agent_id: AgentId) -> str | None:
        """The provider the live snapshot places the agent on, else the one its host's last complete enumeration did.

        The live snapshot holds nothing before the first discovery of a run of
        the app, and nothing of a provider that cannot be reached (a Docker
        daemon that is not running), for as long as that lasts. The last-good
        topology is read from disk at startup and loses a host only on positive
        evidence that it is gone, so it still places such an agent.
        """
        display_info = self.get_agent_display_info(agent_id)
        if display_info is not None:
            return display_info.provider_name
        with self._lock:
            remembered = sorted(
                (
                    record
                    for records in self._last_good_agents_by_host.values()
                    for record in records
                    if record.agent_id == agent_id
                ),
                key=lambda record: str(record.host_id),
            )
        return str(remembered[0].provider_name) if remembered else None

    def find_sole_agent_instance(self, agent_id: AgentId) -> DiscoveredAgent | None:
        """The one discovered agent with this exact id, from the live snapshot or else a lifecycle-transition retention.

        Unlike :meth:`get_agent_display_info`, a chat id never stands in for one of its members here, and an id
        on more than one host (e.g. mid-migration) yields None rather than a pick.
        """
        with self._lock:
            live_instances = [agent for agent in self._agents_result.discovered_agents if agent.agent_id == agent_id]
            instances = live_instances or [
                agent
                for retention in self._transition_retention_by_host_id.values()
                for agent in retention.agents
                if agent.agent_id == agent_id
            ]
        if len({agent.host_id for agent in instances}) != 1:
            return None
        return instances[0]

    def mark_host_lifecycle_transition_started(self, host_id: HostId) -> None:
        """Capture ``host_id``'s current agents so its row survives the transition; fires on-change."""
        host_id_str = str(host_id)
        with self._changing_state():
            captured = tuple(
                agent for agent in self._agents_result.discovered_agents if str(agent.host_id) == host_id_str
            )
            self._transition_retention_by_host_id[host_id_str] = _HostTransitionRetention(
                agents=captured, set_at_monotonic=time.monotonic()
            )

    def clear_host_lifecycle_transition(self, host_id: HostId) -> None:
        """Drop any transition retention for ``host_id``; fires on-change only if one was present."""
        with self._changing_state():
            self._transition_retention_by_host_id.pop(str(host_id), None)

    def has_completed_initial_discovery(self) -> bool:
        with self._lock:
            return self._initial_discovery_done


def resolve_workspace_display_name(
    backend_resolver: BackendResolverInterface,
    agent_id: AgentId,
    fallback: str,
) -> str:
    """The agent's workspace name, else its display name, else ``fallback``."""
    ws_name = backend_resolver.get_workspace_name(agent_id) or ""
    if ws_name:
        return ws_name
    info = backend_resolver.get_agent_display_info(agent_id)
    return info.agent_name if info else fallback
