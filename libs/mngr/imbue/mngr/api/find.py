import shlex
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from typing import NoReturn
from typing import assert_never

from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_call
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr.api.discover import DiscoveryOutcome
from imbue.mngr.api.discover import discover_by_address
from imbue.mngr.api.discover import discover_by_addresses
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.discover import discover_pinned_hosts
from imbue.mngr.api.discover import filter_discovery_outcome_to_address_host
from imbue.mngr.api.discover import pinned_hosts_for_addresses
from imbue.mngr.api.discover import required_provider_names_for_addresses
from imbue.mngr.api.discovery_events import ResolvedAgentHost
from imbue.mngr.api.providers import get_local_host
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentIdNotFoundError
from imbue.mngr.errors import AgentNameNotFoundError
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import AgentNotFoundOnHostError
from imbue.mngr.errors import AgentStateInconsistencyError
from imbue.mngr.errors import HostError
from imbue.mngr.errors import HostNameNotFoundError
from imbue.mngr.errors import LockNotHeldError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import NoMatchingHostsError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.errors import UserInputError
from imbue.mngr.errors import parse_provider_unavailable_reason
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.tmux import TmuxSessionTarget
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import UpgradableAgentMixin
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentNameOrId
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostLocationAddress
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostNameOrId
from imbue.mngr.primitives import LOCAL_PROVIDER_NAME
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import RUNNING_AGENT_LIFECYCLE_STATES
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME

# Bound on waiting for the host lock before a start: long enough to outlast any healthy
# holder (a ``create`` on the same host -- git transfer plus provisioning -- is the long
# pole and normally finishes within a few minutes), so a wait this long means the holder
# is wedged, and a loud failure beats queueing behind it forever. Boot-time callers are
# re-run by their systemd unit and interactive callers can simply retry.
START_HOST_LOCK_TIMEOUT_SECONDS: Final[float] = 600.0

_READY_SIGNAL_REMOVAL_TIMEOUT_SECONDS: Final[float] = 30.0


@pure
def determine_resolved_path(
    parsed_path: Path | None,
    resolved_agent: DiscoveredAgent | None,
    agent_work_dir_if_available: Path | None,
) -> Path:
    """Determine the final path from parsed components.

    Pure function that determines which path to use based on what's available.
    Raises UserInputError if path cannot be determined.

    A *relative* path supplied alongside an agent reference is resolved against
    that agent's work_dir: ``agent:foo/bar`` means ``foo/bar`` inside the
    agent's worktree, not ``foo/bar`` relative to wherever the command happens
    to be running. An *absolute* path is honored verbatim. When no path is given
    at all, the agent's work_dir itself is used.
    """
    if parsed_path is not None:
        if not parsed_path.is_absolute() and resolved_agent is not None and agent_work_dir_if_available is not None:
            return agent_work_dir_if_available / parsed_path
        return parsed_path
    if resolved_agent is not None and agent_work_dir_if_available is not None:
        return agent_work_dir_if_available
    if resolved_agent is not None:
        raise UserInputError(f"Could not find agent {resolved_agent.agent_id} on host")
    raise UserInputError("Must specify a path if no agent is specified")


@pure
def _find_matching_hosts(
    host: HostNameOrId | None,
    provider: ProviderInstanceName | None,
    all_hosts: Sequence[DiscoveredHost],
) -> list[DiscoveredHost]:
    """Find hosts whose name/ID and provider match the given filter components.

    Either component may be ``None`` to skip that filter; if both are ``None``,
    returns ``all_hosts`` unchanged. Matching by ``host`` dispatches on its
    runtime type: a :class:`HostId` matches by ID, a :class:`HostName` by name.
    """
    if host is None and provider is None:
        return list(all_hosts)

    matches = list(all_hosts)
    if host is not None:
        if isinstance(host, HostId):
            matches = [h for h in matches if h.host_id == host]
        else:
            matches = [h for h in matches if h.host_name == host]
    if provider is not None:
        matches = [h for h in matches if h.provider_name == provider]
    return matches


@pure
def filter_all_hosts(
    address: HostAddress,
    all_hosts: Sequence[DiscoveredHost],
) -> list[DiscoveredHost]:
    """Find all hosts matching a :class:`HostAddress` filter."""
    return _find_matching_hosts(address.host, address.provider, all_hosts)


@pure
def filter_one_host(
    address: HostAddress,
    all_hosts: Sequence[DiscoveredHost],
) -> DiscoveredHost:
    """Find the single host matching a :class:`HostAddress` filter.

    Raises :class:`NoMatchingHostsError` when a host *id* matches nothing (an id
    is machine-generated, so a miss means the host is gone),
    :class:`HostNameNotFoundError` when a user-typed host name matches nothing, and
    :class:`UserInputError` when more than one host matches.
    """
    matches = filter_all_hosts(address, all_hosts)
    if len(matches) == 0:
        if isinstance(address.host, HostId):
            raise NoMatchingHostsError(f"Could not find host with ID: {address}")
        raise HostNameNotFoundError(f"Could not find host with ID or name: {address}")
    if len(matches) > 1:
        raise UserInputError(f"Multiple hosts found with name: {address}")
    return matches[0]


@pure
def _filter_all_agents(
    agent: AgentNameOrId,
    agents_by_host: Mapping[DiscoveredHost, Sequence[DiscoveredAgent]],
    resolved_host: DiscoveredHost | None = None,
) -> list[tuple[DiscoveredHost, DiscoveredAgent]]:
    """Find all agents matching the given identifier (by ID or name)."""
    matches: list[tuple[DiscoveredHost, DiscoveredAgent]] = []
    for host_ref, agent_refs in agents_by_host.items():
        if resolved_host is not None and host_ref.host_id != resolved_host.host_id:
            continue
        for agent_ref in agent_refs:
            is_match = agent_ref.agent_id == agent if isinstance(agent, AgentId) else agent_ref.agent_name == agent
            if is_match:
                matches.append((host_ref, agent_ref))
    return matches


@pure
def filter_one_agent(
    agent: AgentNameOrId,
    resolved_host: DiscoveredHost | None,
    agents_by_host: Mapping[DiscoveredHost, Sequence[DiscoveredAgent]],
) -> tuple[DiscoveredHost, DiscoveredAgent]:
    """Find the single agent matching the given identifier (by ID or name).

    Raises :class:`AgentIdNotFoundError` when ``agent`` is an :class:`AgentId`
    and no agent has that ID. Raises :class:`AgentNameNotFoundError` when an
    :class:`AgentName` has no match, or :class:`UserInputError` when more than one agent matches
    (an agent id is unique per host, not globally, so an id can match one
    instance per host -- e.g. mid-migration). If ``resolved_host`` is given,
    only agents on that host are considered.

    The multi-match error lists each matching agent in ``NAME@HOST.PROVIDER``
    form so the user can disambiguate.
    """
    matches = _filter_all_agents(agent, agents_by_host, resolved_host)
    if len(matches) == 0:
        if isinstance(agent, AgentId):
            raise AgentIdNotFoundError(str(agent))
        # A name miss keeps the generic exit code: a name is user-typed, so not matching
        # is as likely a typo as a gone agent. An id is machine-generated, so a miss
        # there really does mean the target is gone, and reserves the target-not-found code.
        raise AgentNameNotFoundError(f"Could not find agent with ID or name: {agent}")
    if len(matches) > 1:
        match_lines = "\n".join(
            f"  - {agent_ref.agent_name}@{host_ref.host_name}.{host_ref.provider_name} (ID: {agent_ref.agent_id})"
            for host_ref, agent_ref in matches
        )
        if isinstance(agent, AgentId):
            raise UserInputError(
                f"Agent id '{agent}' exists on multiple hosts:\n{match_lines}\n\n"
                "Disambiguate using ID@HOST or ID@HOST.PROVIDER."
            )
        raise UserInputError(
            f"Multiple agents found with name '{agent}':\n{match_lines}\n\n"
            "Disambiguate using NAME@HOST.PROVIDER, or use the agent ID directly "
            "(ID@HOST if that id itself exists on multiple hosts)."
        )
    return matches[0]


class ResolvedHostLocationAddress(FrozenModel):
    """Result of resolving a :class:`HostLocationAddress`, including the discovered agent when available."""

    model_config = {"arbitrary_types_allowed": True}

    location: HostLocation = Field(description="The resolved host and path")
    agent: DiscoveredAgent | None = Field(default=None, description="The resolved agent, if the location named one")


@log_call
def resolve_host_location_address(
    parsed: HostLocationAddress,
    agents_by_host: Mapping[DiscoveredHost, Sequence[DiscoveredAgent]],
    mngr_ctx: MngrContext,
    *,
    is_start_desired: bool = True,
) -> ResolvedHostLocationAddress:
    """Resolve a :class:`HostLocationAddress` to a concrete host, path, and optional agent.

    Resolves agent/host references against the discovered hosts and agents.
    If the resolved host is offline, it will be started if ``is_start_desired``
    is True (the default); otherwise raises :class:`UserInputError`.
    """
    logger.trace(
        "Resolving hosted location: agent={} host={} path={}",
        parsed.agent,
        parsed.host,
        parsed.path,
    )

    all_hosts = list(agents_by_host.keys())
    resolved_host: DiscoveredHost | None
    if parsed.host is None:
        resolved_host = None
    else:
        with log_span("Resolving host reference"):
            resolved_host = filter_one_host(parsed.host, all_hosts)

    resolved_agent: DiscoveredAgent | None = None
    if parsed.agent is not None:
        with log_span("Resolving agent reference"):
            resolved_host, resolved_agent = filter_one_agent(parsed.agent, resolved_host, agents_by_host)

    with log_span("Getting host interface from provider"):
        if resolved_host is None:
            provider = get_provider_instance(ProviderInstanceName(LOCAL_PROVIDER_NAME), mngr_ctx)
            host_interface = provider.get_host(HostName(LOCAL_HOST_NAME))
        else:
            provider = get_provider_instance(resolved_host.provider_name, mngr_ctx)
            host_interface = provider.get_host(resolved_host.host_id)

    if not isinstance(host_interface, OnlineHostInterface):
        online_host, _was_started = ensure_host_started(
            host_interface, is_start_desired=is_start_desired, provider=provider
        )
    else:
        online_host = host_interface

    agent_work_dir: Path | None = None
    if resolved_agent is not None:
        for agent_ref in online_host.discover_agents():
            if agent_ref.agent_id == resolved_agent.agent_id:
                agent_work_dir = agent_ref.work_dir
                break

    resolved_path = determine_resolved_path(
        parsed_path=parsed.path,
        resolved_agent=resolved_agent,
        agent_work_dir_if_available=agent_work_dir,
    )

    return ResolvedHostLocationAddress(
        location=HostLocation(host=online_host, path=resolved_path),
        agent=resolved_agent,
    )


def resolve_host_location(
    parsed: HostLocationAddress,
    mngr_ctx: MngrContext,
    *,
    is_start_desired: bool = True,
) -> ResolvedHostLocationAddress:
    """Resolve a :class:`HostLocationAddress` to a host, path, and optional agent.

    Convenience wrapper that drives discovery on the caller's behalf:

    - If ``parsed`` has no agent and no host, the path is returned with the
      local host (no discovery is performed, so unrelated providers like
      Docker or Modal are not touched).
    - Otherwise, performs discovery narrowed to the address's provider (when
      pinned) and delegates to :func:`resolve_host_location_address`.

    Callers that need to drive discovery themselves (e.g. ``mngr create``,
    which caches a single discovery result across multiple address
    resolutions) should call :func:`resolve_host_location_address` directly.

    Raises :class:`UserInputError` if ``parsed`` has no path, no agent, and
    no host.
    """
    if parsed.agent is None and parsed.host is None:
        if parsed.path is None:
            raise UserInputError("Location must include an agent, a host, or a path")
        return ResolvedHostLocationAddress(location=HostLocation(host=get_local_host(mngr_ctx), path=parsed.path))

    # Narrow discovery to the address's provider (when pinned) and feed the
    # event-stream optimization with the agent name/ID (when present).
    provider_names: tuple[str, ...] | None = None
    if parsed.host is not None and parsed.host.provider is not None:
        provider_names = (str(parsed.host.provider),)
    agent_identifiers: tuple[str, ...] | None = None
    if parsed.agent is not None:
        agent_identifiers = (str(parsed.agent),)
    outcome = discover_hosts_and_agents(
        mngr_ctx,
        provider_names=provider_names,
        agent_identifiers=agent_identifiers,
        include_destroyed=False,
        reset_caches=False,
    )
    agents_by_host = outcome.agents_by_host
    return resolve_host_location_address(
        parsed,
        agents_by_host,
        mngr_ctx,
        is_start_desired=is_start_desired,
    )


@pure
def get_host_from_list_by_id(host_id: HostId, all_hosts: Sequence[DiscoveredHost]) -> DiscoveredHost | None:
    for host in all_hosts:
        if host.host_id == host_id:
            return host
    return None


@pure
def get_unique_host_from_list_by_name(
    host_name: HostName, all_hosts: Sequence[DiscoveredHost]
) -> DiscoveredHost | None:
    matching_hosts = [host for host in all_hosts if host.host_name == host_name]
    if len(matching_hosts) == 1:
        return matching_hosts[0]
    elif len(matching_hosts) > 1:
        raise UserInputError(f"Multiple hosts found with name: {host_name}")
    else:
        return None


def ensure_host_started(
    host: HostInterface, is_start_desired: bool, provider: BaseProviderInstance
) -> tuple[Host, bool]:
    """Ensure the host is online and started.

    If the host is already online, returns it directly.
    If offline and start is desired, starts the host and returns the online host.
    If offline and start is not desired, raises UserInputError.

    Also returns a boolean indicating whether the host was started.
    """
    match host:
        case Host() as online_host:
            return online_host, False
        case HostInterface() as offline_host:
            if is_start_desired:
                logger.info("Host is offline, starting it...", host_id=offline_host.id, provider=provider.name)
                started_host = provider.start_host(offline_host)
                return started_host, True
            else:
                raise UserInputError(
                    f"Host '{offline_host.id}' is offline and automatic starting is disabled. "
                    "Enable automatic host starting to proceed."
                )
        case _ as unreachable:
            assert_never(unreachable)


def ensure_agent_started(agent: AgentInterface, host: OnlineHostInterface, is_start_desired: bool) -> None:
    """Ensure an agent is started, starting it if needed and desired.

    If the agent is stopped and is_start_desired is True, starts the agent.
    If the agent is stopped and is_start_desired is False, raises UserInputError.
    If the agent's state could not be read, it is started when is_start_desired is True (a no-op
    for one that is running, below) and otherwise left as it is.

    Purely additive: ``start_agents`` no-ops on an existing tmux session, so a DONE
    agent's lingering session (and its pane content) is left exactly as it was, and
    no readiness wait follows, since nothing was launched to become ready.
    Callers that need a DONE agent actually relaunched (e.g. to deliver a message)
    must use ``revive_done_agent`` instead.

    The start runs under the host lock (``start_agents_locked``): two concurrent
    unlocked starts of the same stopped agent -- e.g. two ``mngr message`` calls
    -- could otherwise both see no session, and the slower one's pre-launch reap
    would kill the tree the faster one had just launched.
    """
    lifecycle_state = agent.get_lifecycle_state()
    if lifecycle_state == AgentLifecycleState.UNKNOWN and not is_start_desired:
        return
    if lifecycle_state not in RUNNING_AGENT_LIFECYCLE_STATES:
        if is_start_desired:
            if lifecycle_state == AgentLifecycleState.DONE:
                logger.info("Agent {} is DONE; leaving its lingering session as it is", agent.name)
                start_agents_locked(host, [agent.id], is_restart=False)
                return
            if lifecycle_state == AgentLifecycleState.UNKNOWN:
                logger.info("Could not read whether agent {} is running; starting it if it is not", agent.name)
            else:
                logger.info("Agent {} is stopped, starting it", agent.name)
            agent.wait_for_ready_signal(
                is_readiness_awaited=False,
                start_action=lambda: start_agents_locked(host, [agent.id], is_restart=False),
                timeout=agent.get_ready_timeout_seconds(),
            )
        else:
            raise UserInputError(
                f"Agent '{agent.name}' is stopped and automatic starting is disabled. "
                "Enable automatic agent starting to proceed."
            )


def start_agents_locked(host: OnlineHostInterface, agent_ids: Sequence[AgentId], is_restart: bool) -> None:
    """Start (optionally stop-then-start) agents under the host's cooperative lock.

    The lock serializes the (re)launch against any other operation on this host --
    e.g. the minds desktop client (remote, over SSH) racing a VM/container boot
    hook (local), or a concurrent ``mngr gc``. gc shares it, so a gc that tore down
    an agent is serialized before us, and the state-dir check below makes a doomed
    (re)launch fail with a clear error instead of trying to boot an agent gc already
    removed. The wait is bounded (``START_HOST_LOCK_TIMEOUT_SECONDS``): a holder
    that never releases surfaces as a ``LockNotHeldError`` naming the host, rather
    than a silent hang that (for a boot-time oneshot) leaves the host's agents down for good.

    When ``is_restart`` is False the launch is purely additive: an already-running
    agent's start is a no-op (the start command exits early when its tmux session
    exists), so a racing loser cleanly does nothing. When True, agents are stopped
    first -- destructive: each agent's lingering session and every window in it are
    killed.
    """
    with _start_lock(host, agent_ids):
        _launch_agents_holding_start_lock(host, agent_ids, is_restart, ready_signal_agents=())


def start_agents_locked_for_readiness_wait(
    host: OnlineHostInterface, agents: Sequence[AgentInterface], is_restart: bool
) -> None:
    """``start_agents_locked`` for ``agents``, first removing the readiness markers the previous launch left for each one whose session is not up."""
    agent_ids = [agent.id for agent in agents]
    with _start_lock(host, agent_ids):
        _launch_agents_holding_start_lock(host, agent_ids, is_restart, ready_signal_agents=agents)


def wait_for_started_agent_ready(agent: AgentInterface) -> None:
    """Block until ``agent``, just started, can take input as its type defines it, raising the harness's start error when it cannot; returns at once for a type with no readiness signal."""
    if isinstance(agent, UpgradableAgentMixin):
        agent.wait_for_ready_after_restart(timeout=agent.get_ready_timeout_seconds())


def _launch_agents_holding_start_lock(
    host: OnlineHostInterface,
    agent_ids: Sequence[AgentId],
    is_restart: bool,
    # Agents whose readiness markers are removed before the launch when their session is not up.
    ready_signal_agents: Sequence[AgentInterface],
) -> None:
    if is_restart:
        with log_span("Stopping {} agent(s) for restart", len(agent_ids)):
            host.stop_agents(agent_ids)

    removal_command = build_ready_signal_removal_command(
        {agent.session_name: _get_ready_signal_paths_on_host(host, agent) for agent in ready_signal_agents}
    )
    if removal_command is not None:
        with log_span("Removing the readiness markers left by the previous launch"):
            result = host.execute_idempotent_command(
                removal_command, timeout_seconds=_READY_SIGNAL_REMOVAL_TIMEOUT_SECONDS
            )
        if not result.success:
            raise HostError(
                f"Could not remove the readiness markers of agent(s) on host {host.id} before starting them: "
                f"{result.stderr.strip() or 'the command failed without output'}"
            )

    with log_span("Starting {} agent(s)", len(agent_ids)):
        host.start_agents(agent_ids)


def _get_ready_signal_paths_on_host(host: OnlineHostInterface, agent: AgentInterface) -> tuple[Path, ...]:
    if not isinstance(agent, UpgradableAgentMixin):
        return ()
    state_dir = get_agent_state_dir_path(host.host_dir, agent.id)
    return tuple(state_dir / relative_path for relative_path in agent.get_ready_signal_paths())


@pure
def build_ready_signal_removal_command(marker_paths_by_session_name: Mapping[str, Sequence[Path]]) -> str | None:
    """The host command that removes each agent's readiness markers unless its tmux session is up; None when no agent has any."""
    removals = [
        f"{{ tmux has-session -t {TmuxSessionTarget(session_name=session_name).as_shell_arg()} 2>/dev/null"
        f" || rm -f {' '.join(shlex.quote(str(path)) for path in marker_paths)}; }}"
        for session_name, marker_paths in marker_paths_by_session_name.items()
        if marker_paths
    ]
    return " && ".join(removals) if removals else None


def restart_done_agent_locked(host: OnlineHostInterface, agent: AgentInterface) -> None:
    """Stop-then-start ``agent`` under the host's lock if it still reads DONE once the lock is held.

    Two callers that each read DONE (two sends to an agent the memory guard shed) would otherwise both
    restart it, the second killing the agent the first had just brought back. Reading the state again
    inside the lock makes the later caller see the relaunched agent, and its start is then the additive
    one: a no-op for the running agent.
    """
    with _start_lock(host, [agent.id]):
        if agent.get_lifecycle_state() == AgentLifecycleState.DONE:
            with log_span("Stopping agent {} for restart", agent.name):
                host.stop_agents([agent.id])
        else:
            logger.info("Agent {} is no longer DONE; leaving it running instead of restarting it", agent.name)
        with log_span("Starting agent {}", agent.name):
            host.start_agents([agent.id])


@contextmanager
def _start_lock(host: OnlineHostInterface, agent_ids: Sequence[AgentId]) -> Generator[None, None, None]:
    """Hold the host's cooperative lock for a (re)launch of ``agent_ids``, after checking gc has not removed them."""
    try:
        with host.lock_cooperatively(timeout_seconds=START_HOST_LOCK_TIMEOUT_SECONDS):
            for agent_id in agent_ids:
                agent_state_dir = get_agent_state_dir_path(host.host_dir, agent_id)
                if not host.path_exists(agent_state_dir):
                    raise AgentNotFoundOnHostError(agent_id, host.id)
            yield
    except LockNotHeldError as e:
        agent_id_list = ", ".join(str(agent_id) for agent_id in agent_ids)
        raise LockNotHeldError(
            f"Could not acquire the host lock on host {host.id} within "
            f"{START_HOST_LOCK_TIMEOUT_SECONDS:.0f}s to start agent(s) {agent_id_list}: another mngr "
            "operation (create, start, or gc) is holding it. If that operation is wedged, stop it and retry."
        ) from e


def revive_done_agent(agent: AgentInterface, host: OnlineHostInterface) -> None:
    """Tear down a DONE agent's lingering tmux session and relaunch it, waiting for readiness.

    A DONE agent's main process has exited but tmux still holds the session open
    (e.g. after a ctrl-c, a crash, or an OOM shed). ``start_agents``
    short-circuits on an existing session, so truly reviving the agent requires
    tearing the husk down first -- the same locked stop-then-start that
    ``mngr start --restart`` performs, skipped (``restart_done_agent_locked``) for an
    agent another caller already relaunched. The teardown is destructive (it kills the
    lingering session and every window in it), so callers that only need the
    husk's pane content (e.g. ``capture``) must use ``ensure_agent_started``
    instead, which leaves an existing session untouched.
    """
    logger.info("Agent {} is DONE with a lingering tmux session; restarting it", agent.name)
    agent.wait_for_ready_signal(
        is_readiness_awaited=False,
        start_action=lambda: restart_done_agent_locked(host, agent),
        timeout=agent.get_ready_timeout_seconds(),
    )


def start_agent_for_delivery(
    agent: AgentInterface, host: OnlineHostInterface, lifecycle_state: AgentLifecycleState
) -> None:
    """Bring an agent up so a message can be delivered to it, given the lifecycle state the caller just read.

    A DONE agent is relaunched with its lingering session torn down (``revive_done_agent``),
    since a plain start leaves that session as it is and so would leave nothing to deliver to.
    Every other state gets the additive ``ensure_agent_started``: a start for a STOPPED or
    unreadable agent, a no-op for a running one.
    """
    if lifecycle_state == AgentLifecycleState.DONE:
        revive_done_agent(agent, host)
    else:
        ensure_agent_started(agent, host, is_start_desired=True)


class AgentMatch(FrozenModel):
    """Information about an agent that matched a search query."""

    agent_id: AgentId = Field(description="Id of the matched agent (unique per host, not globally)")
    agent_name: AgentName = Field(description="Human-readable name of the matched agent")
    host_id: HostId = Field(description="Unique identifier for the host the agent runs on")
    host_name: HostName = Field(description="Human-readable name of the host the agent runs on")
    provider_name: ProviderInstanceName = Field(description="Name of the provider instance that owns the host")


def _raise_for_unmatched_identifiers(
    unmatched_identifiers: Collection[AgentNameOrId],
    outcome: DiscoveryOutcome,
    # The hosts the lookup was restricted to, when the addresses pinned them
    pinned_hosts: Sequence[ResolvedAgentHost] | None,
) -> NoReturn:
    """Fail a lookup whose identifiers matched nothing, naming the reason we have.

    "Not found" is only honest when discovery could actually see everywhere the
    agent might be. A provider that failed to construct -- a Docker daemon that
    is not running, a cloud provider we cannot reach -- is silently absent from
    the snapshot, so an agent living on it looks exactly like an agent that does
    not exist. Reporting that as "not found" sends the reader looking for a
    deleted machine when the real problem is a backend that is down, and it is
    the one case where the *provider's* error is the useful message.

    Note this deliberately reports an outage even when the unreachable provider
    is not known to be the agent's: with the provider unreachable, which agents
    it holds is exactly what cannot be established.
    """
    unmatched_list = ", ".join(sorted(str(i) for i in unmatched_identifiers))
    # Name what discovery DID return before failing: "not found" can also be a
    # gap within a provider that *did* answer (a host whose record reads failed
    # reports its agents as absent), and this summary is what tells those apart
    # after the fact.
    discovered_summary = (
        "; ".join(
            f"{host_ref.provider_name}/{host_ref.host_name} ({host_ref.host_id}, "
            f"state={host_ref.host_state.value if host_ref.host_state is not None else 'unknown'}): "
            f"{len(agent_refs)} agent(s)"
            for host_ref, agent_refs in sorted(outcome.agents_by_host.items(), key=lambda kv: str(kv[0].host_id))
        )
        or "no hosts"
    )
    logger.warning("Agent lookup failed for {}; discovery returned: {}", unmatched_list, discovered_summary)
    unavailable_providers = outcome.unavailable_providers
    if unavailable_providers:
        unreachable = unavailable_providers[0]
        # The skip carries the provider's *rendered* error, not its bare reason,
        # so it is unwrapped before being wrapped again -- otherwise the provider
        # is named twice and mngr's marker sentence trails the message twice.
        # A subclass with its own message shape carries no marker, and keeps it.
        reason = (
            parse_provider_unavailable_reason(unreachable.error_message, str(unreachable.provider_name))
            or unreachable.error_message
        )
        # The provider's own remediation rides along, because the default this
        # constructor would otherwise supply tells the user to start Docker --
        # wrong advice for the cloud credential failures that curate their own.
        # The exception's *class* does not survive the skip (a name is all it
        # holds), so a ProviderNotAuthorizedError arrives as its base here; no
        # caller on this path branches on that, and the text is what is read.
        raise ProviderUnavailableError(
            unreachable.provider_name,
            f"{reason} (so mngr cannot tell whether {unmatched_list} exists)",
            user_help_text=unreachable.user_help_text,
        )
    # A pinned lookup never looked beyond the pinned hosts, so name them: the
    # agent may exist elsewhere, and the caller's pin is what went stale.
    pinned_suffix = (
        ""
        if pinned_hosts is None
        else " on pinned host(s) "
        + ", ".join(f"{pinned_host.host_id}.{pinned_host.provider_name}" for pinned_host in pinned_hosts)
    )
    # Only an all-ids miss is a gone target; one user-typed name in the batch
    # makes a typo as good an explanation, so the whole failure stays ordinary.
    if all(isinstance(identifier, AgentId) for identifier in unmatched_identifiers):
        raise AgentIdNotFoundError(f"No agent(s) found matching: {unmatched_list}{pinned_suffix}")
    raise AgentNotFoundError(f"No agent(s) found matching: {unmatched_list}{pinned_suffix}")


def _find_agents_by_identifiers_or_state(
    agent_identifiers: Sequence[AgentNameOrId],
    filter_all: bool,
    target_state: AgentLifecycleState | None,
    mngr_ctx: MngrContext,
    include_destroyed: bool = False,
    provider_names: tuple[str, ...] | None = None,
    pinned_hosts: Sequence[ResolvedAgentHost] | None = None,
) -> list[AgentMatch]:
    """Find agents matching identifiers or a target lifecycle state.

    When filter_all is True, returns all agents in the target_state
    (or all agents if target_state is None).
    When filter_all is False, returns agents matching the given identifiers.

    When pinned_hosts is set, only those hosts are read, and no provider runs
    discovery. Otherwise, when provider_names is set, only those providers are
    queried during discovery.

    Raises AgentNotFoundError if any identifier does not match an agent, or
    ProviderUnavailableError if a provider that could have hosted it was
    unreachable (see :func:`_raise_for_unmatched_identifiers`).
    """
    if pinned_hosts is not None:
        outcome = discover_pinned_hosts(mngr_ctx, pinned_hosts, reset_caches=False)
    else:
        is_identifier_lookup = not filter_all and bool(agent_identifiers)
        outcome = discover_hosts_and_agents(
            mngr_ctx,
            provider_names=provider_names,
            agent_identifiers=tuple(str(i) for i in agent_identifiers) if is_identifier_lookup else None,
            include_destroyed=include_destroyed,
            reset_caches=False,
        )
    agents_by_host = outcome.agents_by_host

    candidates: list[AgentMatch] = []
    matched_identifiers: set[AgentNameOrId] = set()

    for host_ref, agent_refs in agents_by_host.items():
        for agent_ref in agent_refs:
            should_include: bool
            if filter_all:
                should_include = True
            elif agent_identifiers:
                should_include = False
                for identifier in agent_identifiers:
                    is_match = (
                        agent_ref.agent_id == identifier
                        if isinstance(identifier, AgentId)
                        else agent_ref.agent_name == identifier
                    )
                    if is_match:
                        should_include = True
                        matched_identifiers.add(identifier)
            else:
                should_include = False

            if should_include:
                candidates.append(
                    AgentMatch(
                        agent_id=agent_ref.agent_id,
                        agent_name=agent_ref.agent_name,
                        host_id=host_ref.host_id,
                        host_name=host_ref.host_name,
                        provider_name=host_ref.provider_name,
                    )
                )

    if agent_identifiers:
        unmatched_identifiers = set(agent_identifiers) - matched_identifiers
        if unmatched_identifiers:
            _raise_for_unmatched_identifiers(unmatched_identifiers, outcome, pinned_hosts)

    if not filter_all or target_state is None:
        return candidates

    matches: list[AgentMatch] = []
    candidates_by_host = group_agents_by_host(candidates)
    for host_key, agent_list in candidates_by_host.items():
        host_id_str, _ = host_key.split(":", 1)
        provider_name = agent_list[0].provider_name
        provider = get_provider_instance(provider_name, mngr_ctx)
        host = provider.get_host(HostId(host_id_str))
        if not isinstance(host, OnlineHostInterface):
            if target_state == AgentLifecycleState.STOPPED:
                matches.extend(agent_list)
            continue
        agents = host.get_agents()
        for candidate in agent_list:
            for agent in agents:
                if agent.id == candidate.agent_id and agent.get_lifecycle_state() == target_state:
                    matches.append(candidate)
                    break

    return matches


@pure
def group_agents_by_host(agents: Sequence[AgentMatch]) -> dict[str, list[AgentMatch]]:
    """Group a list of AgentMatch objects by their host.

    Returns a dictionary where keys are "{host_id}:{provider_name}" and
    values are lists of AgentMatch objects on that host.
    """
    agents_by_host: dict[str, list[AgentMatch]] = {}
    for match in agents:
        key = f"{match.host_id}:{match.provider_name}"
        if key not in agents_by_host:
            agents_by_host[key] = []
        agents_by_host[key].append(match)
    return agents_by_host


# Address-driven find


@pure
def _address_matches_agent_match(address: AgentAddress, match: AgentMatch) -> bool:
    """Check if an :class:`AgentMatch` satisfies the host/provider constraints of an address."""
    if address.host is None:
        return True
    return address.host.matches_host(match.host_id, match.host_name, match.provider_name)


def find_all_agents(
    addresses: Sequence[AgentAddress],
    filter_all: bool,
    target_state: AgentLifecycleState | None,
    mngr_ctx: MngrContext,
    include_destroyed: bool = False,
) -> list[AgentMatch]:
    """Find agents matching a sequence of :class:`AgentAddress` constraints.

    When every address pins a host id and a provider, only those hosts are
    read and no discovery runs, so an agent that is not on its pinned host is
    not found. Otherwise, when all addresses pin a provider, only those
    providers are queried during discovery. Identifiers without host/provider
    components match by name/ID alone; identifiers with host/provider
    components are post-filtered to keep only matches on a satisfying host.
    """
    agent_identifiers = [addr.agent for addr in addresses]
    provider_filter = required_provider_names_for_addresses(addresses)
    provider_names = tuple(str(p) for p in provider_filter) if provider_filter is not None else None
    pinned_hosts = None if filter_all or include_destroyed else pinned_hosts_for_addresses(addresses)

    matches = _find_agents_by_identifiers_or_state(
        agent_identifiers=agent_identifiers,
        filter_all=filter_all,
        target_state=target_state,
        mngr_ctx=mngr_ctx,
        include_destroyed=include_destroyed,
        provider_names=provider_names,
        pinned_hosts=pinned_hosts,
    )

    return _post_filter_matches_by_addresses(addresses, matches)


@pure
def _post_filter_matches_by_addresses(
    addresses: Sequence[AgentAddress],
    matches: Sequence[AgentMatch],
) -> list[AgentMatch]:
    """Post-filter agent matches by the host/provider constraints of each address.

    For addresses without host/provider components, matches pass through
    unchanged. For constrained addresses, only matches on a satisfying host are
    kept. Raises :class:`AgentIdNotFoundError` if a constrained address that is
    an id on both sides has no matching agents after filtering, and
    :class:`AgentNotFoundError` if either side was a user-typed name.
    """
    has_host_constraints = any(addr.host is not None for addr in addresses)
    if not has_host_constraints:
        return list(matches)

    # Group host-constrained addresses by their agent (str) for matching.
    addresses_by_agent: dict[str, list[AgentAddress]] = {}
    for addr in addresses:
        if addr.host is not None:
            addresses_by_agent.setdefault(str(addr.agent), []).append(addr)

    filtered: list[AgentMatch] = []
    for match in matches:
        agent_name_str = str(match.agent_name)
        agent_id_str = str(match.agent_id)

        # Address agents may be either AgentName or AgentId; check both.
        constraints = addresses_by_agent.get(agent_name_str) or addresses_by_agent.get(agent_id_str)
        if constraints is None or any(_address_matches_agent_match(addr, match) for addr in constraints):
            filtered.append(match)

    for addr in addresses:
        if addr.host is None:
            continue
        agent_str = str(addr.agent)
        has_match = any(str(m.agent_name) == agent_str or str(m.agent_id) == agent_str for m in filtered)
        if not has_match:
            # The agent identifier already matched during discovery, so it is the
            # host constraint that missed here: only a fully machine-generated
            # coordinate is a gone target, since a user-typed host name is as
            # likely a typo against an agent that is alive elsewhere.
            if isinstance(addr.agent, AgentId) and isinstance(addr.host.host, HostId):
                raise AgentIdNotFoundError(f"No agent found matching address: {addr}")
            raise AgentNotFoundError(f"No agent found matching address: {addr}")

    return filtered


@pure
def order_agent_matches_as_named(addresses: Sequence[AgentAddress], matches: Sequence[AgentMatch]) -> list[AgentMatch]:
    """Order ``matches`` by the first address that names each one; matches of one address keep their given order."""
    return sorted(matches, key=lambda match: _get_first_naming_address_idx(addresses, match))


@pure
def _get_first_naming_address_idx(addresses: Sequence[AgentAddress], match: AgentMatch) -> int:
    """The index of the first address that names ``match``, or the address count when none does."""
    return next(
        (idx for idx, address in enumerate(addresses) if _is_agent_match_named_by_address(address, match)),
        len(addresses),
    )


@pure
def _is_agent_match_named_by_address(address: AgentAddress, match: AgentMatch) -> bool:
    is_agent_named = (
        match.agent_id == address.agent if isinstance(address.agent, AgentId) else match.agent_name == address.agent
    )
    return is_agent_named and _address_matches_agent_match(address, match)


def find_one_agent_and_agents_by_host(
    address: AgentAddress,
    mngr_ctx: MngrContext,
) -> tuple[DiscoveredHost, DiscoveredAgent, Mapping[DiscoveredHost, Sequence[DiscoveredAgent]]]:
    """Find an agent by :class:`AgentAddress` and return its refs plus the full discovery result.

    Performs discovery (skipping irrelevant providers, or every host but the
    pinned one -- see :func:`discover_by_address`) and matches the
    address's agent identifier against the discovered agents (filtered by
    the address's host constraint if any). Returns the matching refs and
    the unfiltered ``agents_by_host`` mapping so callers that need the
    whole discovery result (for example to check name conflicts across
    other agents) can reuse it instead of running discovery a second time.

    Returns only metadata. Callers that need a live ``AgentInterface`` or
    ``OnlineHostInterface`` should compose with
    :func:`resolve_to_started_host_and_agent` or
    :func:`resolve_to_started_host_and_running_agent`.

    Raises :class:`NoMatchingHostsError` if a host-id constraint matches no
    hosts, or :class:`HostNameNotFoundError` if a host-name one does.
    Raises :class:`AgentNotFoundError` / :class:`AgentNameNotFoundError` if the
    agent cannot be resolved (see :func:`filter_one_agent`), or
    :class:`ProviderUnavailableError` in place of either when a provider that
    could have held the agent was unreachable (see
    :func:`_raise_for_unmatched_identifiers`). An address that pins a host id
    and a provider, whose host exists but lacks the agent, instead fails the way
    :func:`find_all_agents` does: :class:`AgentIdNotFoundError` for an id,
    :class:`AgentNotFoundError` for a name, naming the pinned host.
    """
    outcome = discover_by_address(address, mngr_ctx, include_destroyed=False)
    host_ref, agent_ref = _match_one_agent_in_outcome(address, outcome)
    return host_ref, agent_ref, outcome.agents_by_host


def _match_one_agent_in_outcome(
    address: AgentAddress,
    # Discovery already narrowed to the address's host constraint
    outcome: DiscoveryOutcome,
) -> tuple[DiscoveredHost, DiscoveredAgent]:
    """Match an address against a discovery outcome, failing the way :func:`find_one_agent_and_agents_by_host` does."""
    agents_by_host = outcome.agents_by_host
    pinned_hosts = pinned_hosts_for_addresses((address,))
    is_unmatched = not _filter_all_agents(address.agent, agents_by_host)
    # An agent on a provider discovery could not reach is absent from the
    # snapshot in exactly the way a deleted one is, so neither "not found" nor
    # "no hosts matching" is honest until every provider has answered. Checked
    # on nothing-matched only: an ambiguous name is a complete answer, and a
    # backend that happens to be down does not make it less complete.
    if outcome.unavailable_providers and is_unmatched:
        _raise_for_unmatched_identifiers((address.agent,), outcome, pinned_hosts)
    if not agents_by_host and address.host is not None:
        # The same id-vs-name split filter_one_agent makes, applied to the host.
        if isinstance(address.host.host, HostId):
            raise NoMatchingHostsError(f"No hosts found matching {address.host}")
        raise HostNameNotFoundError(f"No hosts found matching {address.host}")
    if pinned_hosts is not None and is_unmatched:
        _raise_for_unmatched_identifiers((address.agent,), outcome, pinned_hosts)

    return filter_one_agent(address.agent, resolved_host=None, agents_by_host=agents_by_host)


class ResolvedAgentAddress(FrozenModel):
    """An address from a batched lookup, with the agent it named."""

    address: AgentAddress = Field(description="The address as it was looked up")
    host_ref: DiscoveredHost = Field(description="The host the agent was discovered on")
    agent_ref: DiscoveredAgent = Field(description="The agent the address named")


class UnresolvedAgentAddress(FrozenModel):
    """An address from a batched lookup that named no single agent, with the reason."""

    model_config = {"arbitrary_types_allowed": True}

    address: AgentAddress = Field(description="The address as it was looked up")
    error: MngrError = Field(description="Why the address named no agent, as a single-address lookup raises it")


def find_each_agent_by_address(
    addresses: Sequence[AgentAddress],
    mngr_ctx: MngrContext,
) -> list[ResolvedAgentAddress | UnresolvedAgentAddress]:
    """Resolve each address to one agent against a single discovery pass, in the given order.

    Each address resolves exactly as :func:`find_one_agent` would resolve it
    alone, but an address that does not resolve is reported in its own entry
    rather than raised, so one bad address does not cost the others theirs.
    Discovery itself failing still raises.
    """
    outcome = discover_by_addresses(addresses, mngr_ctx, include_destroyed=False, reset_caches=False)
    resolutions: list[ResolvedAgentAddress | UnresolvedAgentAddress] = []
    for address in addresses:
        try:
            host_ref, agent_ref = _match_one_agent_in_outcome(
                address, filter_discovery_outcome_to_address_host(outcome, address)
            )
        except MngrError as e:
            logger.debug("Address {} resolved to no agent: {}", address, e)
            resolutions.append(UnresolvedAgentAddress(address=address, error=e))
            continue
        resolutions.append(ResolvedAgentAddress(address=address, host_ref=host_ref, agent_ref=agent_ref))
    return resolutions


def find_one_agent(
    address: AgentAddress,
    mngr_ctx: MngrContext,
) -> tuple[DiscoveredHost, DiscoveredAgent]:
    """Find an agent by :class:`AgentAddress` and return its discovery refs.

    Thin wrapper around :func:`find_one_agent_and_agents_by_host` that
    drops the full discovery mapping. See that function for the contract
    and error behaviour.
    """
    host_ref, agent_ref, _ = find_one_agent_and_agents_by_host(address, mngr_ctx)
    return host_ref, agent_ref


def resolve_to_started_host_and_agent(
    host_ref: DiscoveredHost,
    agent_ref: DiscoveredAgent,
    allow_auto_start: bool,
    mngr_ctx: MngrContext,
) -> tuple[AgentInterface, OnlineHostInterface]:
    """Resolve discovery refs to a live ``(AgentInterface, OnlineHostInterface)``.

    Composes :func:`ensure_host_started` with the metadata-to-live lookup
    step: brings the host online (auto-starting it iff ``allow_auto_start``
    is True), then locates ``agent_ref`` on the live host. The agent's
    lifecycle state is *not* checked -- the returned ``AgentInterface``
    may represent a stopped agent. Callers that need the agent process to
    be running should use :func:`resolve_to_started_host_and_running_agent`
    instead.

    Raises :class:`UserInputError` when the host is offline and
    ``allow_auto_start`` is False. Raises :class:`AgentStateInconsistencyError`
    if the agent was found during discovery but is missing on the live host (a
    stale-cache / host state inconsistency case).
    """
    provider = get_provider_instance(host_ref.provider_name, mngr_ctx)
    host = provider.get_host(host_ref.host_id)
    online_host, _was_started = ensure_host_started(host, is_start_desired=allow_auto_start, provider=provider)
    for live_agent in online_host.get_agents():
        if live_agent.id == agent_ref.agent_id:
            return live_agent, online_host
    raise AgentStateInconsistencyError(
        f"Agent '{agent_ref.agent_name}' (ID: {agent_ref.agent_id}) was found during discovery but is "
        f"no longer present on host {host_ref.host_name}.{host_ref.provider_name}. "
        "This indicates a stale discovery cache or host state inconsistency."
    )


def resolve_to_started_host_and_running_agent(
    host_ref: DiscoveredHost,
    agent_ref: DiscoveredAgent,
    allow_auto_start: bool,
    mngr_ctx: MngrContext,
) -> tuple[AgentInterface, OnlineHostInterface]:
    """Resolve discovery refs to live interfaces, requiring the agent to be running.

    Same as :func:`resolve_to_started_host_and_agent` but additionally
    ensures the agent process is running (auto-starting it iff
    ``allow_auto_start`` is True) via :func:`ensure_agent_started`.

    Raises :class:`UserInputError` when the host is offline or the agent
    is stopped and ``allow_auto_start`` is False. Raises
    :class:`RuntimeError` if the agent was found during discovery but is
    missing on the live host.
    """
    agent, online_host = resolve_to_started_host_and_agent(host_ref, agent_ref, allow_auto_start, mngr_ctx)
    ensure_agent_started(agent, online_host, is_start_desired=allow_auto_start)
    return agent, online_host
