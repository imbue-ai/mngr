"""Workspace recovery: the passive backend verdict + the recovery worker.

Imbue Studio recovers a machine two ways, and they are not the same action. On the
STUCK edge it *starts* the machine, unasked: ``mngr start`` alone, which checks
ground truth at commit time and no-ops against a host that is already running,
so it can never bounce a live container. Only the user's "Restart workspace" click
*restarts* one -- ``mngr stop --stop-host`` and then that same start -- because
only a bounce fixes a container that is running but wedged. Which of the two an
episode is running is :class:`HostRecoveryKind`; "restart" is reserved for the
one that stops.

These are the engine behind that flow (the recovery card's state and its two
actions). They are extracted here -- away from :mod:`app` -- so the
versioned ``/api/v1`` surface (:mod:`api_v1`) can drive them without importing
:mod:`app` (which would form an import cycle, since ``app`` imports ``api_v1``).

``read_backend_unreachable_verdict`` answers "can Imbue Studio reach the provider that
hosts this machine at all?" from evidence already in hand, so a polling surface
pays nothing for it. ``run_host_recovery_sequence`` is the background worker body
(the stop step when there is one, then the start, then await recovery) that
drives both the :class:`SystemInterfaceHealthTracker` (so the recovery surfaces
re-label) and a :class:`WorkspaceOperationRegistryInterface` (so the v1
``/workspaces/operations/restart/<id>`` resource can report its status + logs).

The environment signals meet discovery here too. :mod:`environment_signals`
supplies the raw facts -- has this process been running, can this device reach
anything -- and is deliberately a leaf that knows nothing of machines or
providers, so everything that answers one of its questions *from discovery*
lives on this side of the line: :class:`WorkspaceSshEndpointSource` (the
endpoints Imbue Studio itself dials, which is what the SSH facet measures),
:class:`ProviderErrorConnectivityTrigger` (a provider discovery cannot reach is
the earliest evidence a cold start on a dead network produces),
:func:`is_network_dependent_workspace` / :func:`is_network_dependent_provider`
(the on-device rule that exempts a machine dialled on this device from all of
it, read from the coordinate discovery reports and only otherwise from the
provider's backend name), and
:func:`read_environment_block` (what the recovery surfaces render). They sit
with the recovery paths that consult them: the gate on
:class:`UnattendedRecoveryDispatcher` is the one place a signal withholds an
action rather than merely explaining one.
"""

import os
import threading
import time
import tomllib
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ConcurrencyGroupError
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.agent_address import agent_address_for_instance
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.connections.data_types import SignedInAccount
from imbue.minds.desktop_client.connections.primitives import IMBUE_CLOUD_PROVIDER_NAME_PREFIX
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.connections.primitives import is_connection_instance_name
from imbue.minds.desktop_client.connections.primitives import is_derived_provider_instance_name
from imbue.minds.desktop_client.connections.provider_settings import legacy_imbue_cloud_provider_name_for_account
from imbue.minds.desktop_client.connections.provider_settings import read_signed_in_accounts_from_index_in
from imbue.minds.desktop_client.data_types import WorkspaceProbeOutcome
from imbue.minds.desktop_client.environment_signals import ConnectivityDetector
from imbue.minds.desktop_client.environment_signals import EnvironmentBlock
from imbue.minds.desktop_client.environment_signals import EnvironmentCondition
from imbue.minds.desktop_client.environment_signals import SshEndpoint
from imbue.minds.desktop_client.machine_stop_kinds import CONNECTOR_OWNED_WORKSPACE_STATUSES
from imbue.minds.desktop_client.mngr_command import parse_mngr_jsonl_event
from imbue.minds.desktop_client.mngr_command import run_mngr_to_completion
from imbue.minds.desktop_client.provider_display import friendly_provider_label
from imbue.minds.desktop_client.system_interface_health import AgentFailureLogGate
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import HostRecoveryKind
from imbue.minds.desktop_client.system_interface_health import RecoveryFailureCause
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.workspace_lifecycle import HOST_START_TIMEOUT_SECONDS
from imbue.minds.desktop_client.workspace_lifecycle import HOST_STOP_TIMEOUT_SECONDS
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRegistryInterface
from imbue.minds.desktop_client.workspace_service_route import WORKSPACE_READY_TIMEOUT_SECONDS
from imbue.minds.desktop_client.workspace_service_route import make_workspace_probe_client
from imbue.minds.desktop_client.workspace_service_route import probe_workspace_through_plugin
from imbue.minds.desktop_client.workspace_ssh_tunnel import is_loopback_host
from imbue.minds.errors import AccountsIndexUnreadableError
from imbue.minds.errors import MindError
from imbue.minds.errors import MngrCommandError
from imbue.minds.mngr_settings.file_store import FileMindsSettingsStore
from imbue.minds.mngr_settings.profile_paths import resolve_active_settings_path_in
from imbue.mngr.api.discovery_events import DISCOVERY_STREAM_POLL_INTERVAL_SECONDS
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import PROVIDER_DISCOVERY_TIMEOUT_ERROR_TYPE_NAME
from imbue.mngr.errors import HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE
from imbue.mngr.errors import HostKeyMismatchError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import parse_provider_unavailable_reason
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr_forward.data_types import SystemInterfaceBackendFailureReason
from imbue.mngr_forward.tls import local_ca_cert_path
from imbue.mngr_imbue_cloud.errors import workspace_hold_message_in
from imbue.mngr_imbue_cloud.primitives import InvalidImbueCloudAccount
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStatus

# Reason shown for the UNAUTHENTICATED host state. Discovery carries only the
# host state (``DiscoveredHost`` has no failure_reason field), so there is no
# provider error to show verbatim; this covers the class of causes instead.
HOST_ACCESS_REJECTED_REASON: Final[str] = (
    "This workspace's machine is refusing Imbue Studio's connection, and Imbue Studio can't fix that from here. "
    "Report a bug so we can restore access."
)
# How long a single workspace probe through the plugin is allowed to hang.
# Short and snappy so a wedged workspace doesn't gate the recovery UI.
_WORKSPACE_PROBE_TIMEOUT_SECONDS: Final[float] = 2.0
# How long we wait for the system interface to answer again after a recovery.
# ``mngr start`` cold-boots the container, so this waits for exactly the event
# the create flow's readiness wait already measures -- a cold-booted workspace's
# system interface answering 200 through the plugin. Sized from that one
# calibrated number rather than a second, independent guess: a recovery's boot
# does strictly less work than a first boot (the workspace is already
# provisioned; the worst case, a provider that can only recreate the host from a
# snapshot, is the first boot again), so the create budget is a sound ceiling
# and the two cannot drift into contradicting each other about a cold boot.
#
# The previous value was an independent 30s, well under the 90-180s a cold boot
# regularly takes, so an ordinary slow-but-successful recovery tripped the
# failure branch below and error-logged. The workspace then came up anyway: the
# RECOVERY_FAILED that branch sets is itself a background-probe target (a
# RECOVERING one is not), so the health probe loop picked the workspace up and
# quietly flipped it to HEALTHY once the boot finished -- which is what made the
# report a false alarm rather than a symptom anyone could act on.
_HOST_RECOVERY_STARTUP_WAIT_SECONDS: Final[float] = WORKSPACE_READY_TIMEOUT_SECONDS
# Poll cadence while waiting for the system interface to come back post-recovery.
_RECOVERY_PROBE_INTERVAL_SECONDS: Final[float] = 1.0
# How many consecutive missed snapshots mean the discovery pipeline has stalled,
# so the state it last reported can no longer be trusted. Multiplied by the
# cadence of whichever loop produced the snapshot being aged (see
# :func:`_workspace_provider_poll_interval_seconds`), it stays above the normal
# inter-snapshot interval to avoid a false "stale" during a single slow poll.
_DISCOVERY_FRESHNESS_MISSED_SNAPSHOT_COUNT: Final[int] = 3
# How recent a connectivity reading may be and still answer a gate that is about
# to withhold a start. A dropped network wedges every remote workspace on the
# same probe tick, so their gates arrive together; without this each would queue
# behind the last and re-measure the same network, putting tens of seconds
# between the first machine's verdict and the last's. Short enough that the
# reading still describes the network the decision is being made on.
_GATE_READING_REUSE_SECONDS: Final[float] = 2.0
# How many readings a gate takes before it gives up on measuring the network. A
# reading is voided when the laptop sleeps while it is being taken, and the
# probe that follows the wake is exactly the one that describes the network
# the decision is being made on; a machine that sleeps through this many
# consecutive probes is not one a further probe would settle.
_GATE_VOIDED_READING_ATTEMPT_LIMIT: Final[int] = 3
# Provider backends whose machines *can* live on this device. Their workspaces
# are then reachable with the network unplugged, so no connectivity reading ever
# gates or explains anything about them. Only "can": a docker provider is
# routinely pointed at a daemon on another machine (``host = "ssh://box"`` in
# its config) and reports this same backend name. So a name outside this set
# settles the question outright, while one inside it defers to the coordinates
# Imbue Studio dials (:func:`is_loopback_host`) -- the machine's own, or its machines'
# for the provider form -- and answers alone only where no coordinate has been
# reported. Not ``mind_liveness``'s set of the same shape: that one is scoped
# to backends Imbue Studio can also shut down, which excludes ``local`` -- and a local
# workspace is the last one a dead network should be allowed to withhold a
# start from.
_ON_DEVICE_PROVIDER_BACKENDS: Final[frozenset[str]] = frozenset({"local", "docker", "lima"})


class WorkspaceSshEndpointSource(MutableModel):
    """Supplies the connectivity detector with the SSH endpoints Imbue Studio actually dials.

    The detector needs to know whether *this device* can open the connections
    Imbue Studio depends on, and those are not on port 22: each machine's host is
    reached on whatever port its provider forwarded, which for imbue_cloud is a
    box-forwarded port in the 22000-32000 range. Discovery already reports the
    real coordinate per agent -- it is the same one the recovery card renders as
    a copy-pasteable ``ssh`` command -- so this hands it over rather than
    guessing.

    Read fresh on every call: a probe taken minutes later must ask about the
    machines that exist then. Deduped, because the agents on one host share its
    endpoint and probing it three times measures nothing extra.

    Machines dialled on this device are left out. Discovery reports SSH info for
    them like any other host -- a docker container is reached at ``127.0.0.1``
    on the port its daemon mapped, not through some local channel -- and an
    endpoint that answers with the wifi off cannot say anything about the
    network. Handing one over would settle the SSH facet as reachable on every
    probe, which is the facet reading the whole incompatible-network verdict
    rests on. The filter is the endpoint's own address rather than its
    provider's backend name, so the one workspace that could still slip through
    -- one whose backend cannot be identified, which every other caller treats
    conservatively as needing the network -- is judged on where it is actually
    dialled.

    Endpoints on hosts discovery reports as RUNNING come first, because the
    detector samples only the first few and one endpoint answering settles the
    facet. A host that is stopped, crashed, or in a state discovery has not
    reported cannot answer whatever the network is doing, so sampling it spends
    part of a bounded sample on a question it cannot resolve -- and every
    sampled endpoint failing is what sends the facet to a tie-break round,
    which costs another round of connections and leans on Imbue's SSH check
    host to tell a network filtering the workspace ports from dead machines. Ordering
    rather than filtering: on a dead network discovery goes stale too, so a
    reading taken when nothing is known to be running must still be able to ask
    about something.
    """

    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Discovery's view of the machines.")

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def __call__(self) -> tuple[SshEndpoint, ...]:
        endpoints_on_running_hosts: list[SshEndpoint] = []
        other_endpoints: list[SshEndpoint] = []
        for agent_id in self.backend_resolver.list_known_agent_ids():
            ssh_info = self.backend_resolver.get_ssh_info(agent_id)
            if ssh_info is None or is_loopback_host(ssh_info.host):
                continue
            endpoint = SshEndpoint(host=ssh_info.host, port=ssh_info.port)
            if endpoint in endpoints_on_running_hosts or endpoint in other_endpoints:
                continue
            if self._is_host_running(agent_id):
                endpoints_on_running_hosts.append(endpoint)
            else:
                other_endpoints.append(endpoint)
        return tuple(endpoints_on_running_hosts) + tuple(other_endpoints)

    def _is_host_running(self, agent_id: AgentId) -> bool:
        """Whether discovery reports this agent's host as RUNNING right now.

        False for every other answer, including the unknown ones: this only
        decides which endpoints are asked first, so a host discovery cannot
        currently describe simply loses its head start.
        """
        display_info = self.backend_resolver.get_agent_display_info(agent_id)
        if display_info is None:
            return False
        return read_host_state(self.backend_resolver, display_info) is HostState.RUNNING


class ProviderErrorConnectivityTrigger(MutableModel):
    """Probes the device when discovery reports a provider it cannot reach.

    The gate on the STUCK edge only ever asks about the network once a *machine*
    has been convicted, and a machine can only be convicted once something has
    tried to reach it. That leaves the case this exists for: Imbue Studio opened on a
    dead network. Discovery's first poll of a remote provider fails immediately,
    the machines list renders rows nobody can reach, and until the user clicks
    into one there is nothing to convict and so nothing to say -- which is
    precisely when they most need telling that the problem is their wifi.

    A remote provider erroring is the earliest evidence available, and it costs
    nothing to act on: the probe answers the question the user is about to ask,
    and a healthy answer settles it. Providers whose machines are dialled on
    this device are ignored (:func:`is_network_dependent_provider` decides
    which) -- a stopped docker daemon errors the same way and says nothing about
    the network.

    Registered on the resolver's change callbacks, which fire on every provider
    snapshot, so the probe is taken on a worker (it blocks for seconds) and once
    per *episode* rather than once per event. The episode is the set of errored
    network-dependent providers: a provider can stay errored for the life of the
    app for reasons of its own -- a revoked token, a backend outage of its own --
    and re-measuring on every event would make this a background network poll,
    which is precisely what the detector does not do. One probe answers the
    question; if the answer is bad, the detector's own watching loop takes over
    the re-probing until it clears. Nothing here reads the result: the detector
    publishes it.
    """

    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Discovery's view of the providers.")
    connectivity_detector: ConnectivityDetector = Field(frozen=True, description="Detector to ask.")
    concurrency_group: ConcurrencyGroup = Field(frozen=True, description="Parent group for the probe worker.")

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Whether a probe worker is already in flight. The resolver fires far faster
    # than a probe completes, and every one of those events reports the same
    # provider error; without this they would queue on the detector's probe lock.
    _is_probe_in_flight: bool = PrivateAttr(default=False)
    # The errored network-dependent providers the last probe was taken for, or
    # None while none are erroring. Keyed on the set rather than a bare flag so a
    # second provider going dark -- which is what a network dying underneath an
    # already-broken one looks like -- is new evidence and gets its own probe.
    _measured_provider_errors: frozenset[ProviderInstanceName] | None = PrivateAttr(default=None)

    def __call__(self) -> None:
        errored_providers = self._unreachable_remote_providers()
        if not errored_providers:
            with self._lock:
                self._measured_provider_errors = None
            return
        with self._lock:
            if self._is_probe_in_flight or errored_providers == self._measured_provider_errors:
                return
            self._is_probe_in_flight = True
            self._measured_provider_errors = errored_providers
        try:
            self.concurrency_group.start_new_thread(
                target=self._probe_once,
                name="connectivity-provider-error-probe",
                daemon=True,
                is_checked=False,
            )
        # An exited or shutting-down group raises one of these; this runs on the
        # resolver's callback thread, so an escape would take that with it.
        except (OSError, RuntimeError, ConcurrencyGroupError, ConcurrencyExceptionGroup) as exc:
            # The episode goes back to unmeasured with the flag: a probe that
            # never ran must not latch the errors it was going to ask about.
            with self._lock:
                self._is_probe_in_flight = False
                self._measured_provider_errors = None
            # Warning, like the gate's own spawn failure: this trigger is the only
            # thing that raises the app-level notice on a cold start over a dead
            # network, and it says nothing on its success path -- so at debug level
            # a bundle could not tell a failed probe from one that never fired.
            logger.warning("Could not start the provider-error connectivity probe: {}", exc)

    def _probe_once(self) -> None:
        """Worker body: measure the device once for this episode of provider errors.

        Fenced with the families ``probe_now`` can reach here with -- the same
        ones ``ConnectivityDetector.run_background_loop`` names for the same
        call. A probe that raised leaves the episode unmeasured, so it is
        un-latched with the in-flight flag rather than left recorded as asked:
        this trigger is the only thing that raises the app-level notice on a
        cold start over a dead network, and latching an episode nothing measured
        would leave the hub pages silent for the rest of it.
        """
        is_measured = False
        try:
            self.connectivity_detector.probe_now(max_reuse_age_seconds=_GATE_READING_REUSE_SECONDS)
            is_measured = True
        except (
            MindError,
            MngrError,
            OSError,
            RuntimeError,
            ValueError,
            ConcurrencyGroupError,
            ConcurrencyExceptionGroup,
        ) as exc:
            logger.opt(exception=exc).warning("The provider-error connectivity probe failed: {}", exc)
        finally:
            with self._lock:
                self._is_probe_in_flight = False
                if not is_measured:
                    self._measured_provider_errors = None

    def _unreachable_remote_providers(self) -> frozenset[ProviderInstanceName]:
        """The providers discovery is reporting an error for that need the network."""
        return frozenset(
            provider_name
            for provider_name in self.backend_resolver.get_provider_errors()
            if is_network_dependent_provider(self.backend_resolver, provider_name)
        )


def is_network_dependent_workspace(backend_resolver: BackendResolverInterface, agent_id: AgentId) -> bool:
    """Whether reaching this workspace requires the device to have a working network.

    Answered from the coordinate Imbue Studio dials whenever discovery reports one,
    because that is the fact every caller is really asking about: an endpoint on
    loopback answers with the wifi off and one anywhere else does not. It is
    also the only form that gets a docker provider pointed at another machine
    (``host = "ssh://box"`` in its config) right -- its containers are reached
    at that box's address, over the network, while the backend name still reads
    ``docker``. It is the config field rather than ``DOCKER_HOST`` because that
    field alone is what mngr builds each container's coordinate from; a daemon
    reached through the environment variable or the docker context is reported
    at ``127.0.0.1``, which mngr cannot connect to either (see ``mngr help
    docker_usage``, the docker plugin's usage page).

    With no coordinate reported, the provider's backend answers instead:
    ``local``, ``docker`` and ``lima`` run their machines on this device, so a
    connectivity reading has nothing to say about them -- it must never withhold
    their start, and must never be offered as the explanation for their
    failure.

    Everything else answers True, including a workspace whose provider or
    backend cannot be identified. That is the conservative direction for this
    question: a wrong True can at most delay an unattended start until a probe
    confirms the network is fine (and that probe is what the caller is about to
    run anyway), whereas a wrong False would restore exactly the doomed-dispatch
    behaviour this exists to prevent. Nothing here suppresses anything on its
    own -- a confirmed-bad reading is still required for that.
    """
    ssh_info = backend_resolver.get_ssh_info(agent_id)
    if ssh_info is not None:
        return not is_loopback_host(ssh_info.host)
    if not isinstance(backend_resolver, MngrCliBackendResolver):
        return True
    display_info = backend_resolver.get_agent_display_info(agent_id)
    if display_info is None or display_info.provider_name is None:
        return True
    return is_network_dependent_provider(backend_resolver, ProviderInstanceName(display_info.provider_name))


def is_network_dependent_provider(
    backend_resolver: BackendResolverInterface, provider_name: ProviderInstanceName
) -> bool:
    """Whether reaching this provider's machines requires the device to have a working network.

    The provider-level half of :func:`is_network_dependent_workspace`, split out
    because one caller starts from a provider rather than a machine: a provider
    discovery reports as unreachable is evidence about the network *before* any
    machine has been convicted, which is the only evidence a cold start on a
    dead network produces.

    Answers True for a provider it cannot identify, for the same reason and with
    the same safety as the per-workspace form: a wrong True costs one probe.

    A backend that can run on this device is not enough to say that it does. A
    docker provider pointed at a remote daemon reports the same backend name,
    and discovery carries only the base provider config, so there is no daemon
    URL here to read; its machines answer for it instead, one of them dialled
    off this device making the whole provider network-dependent.

    A provider discovery has reported no machine coordinates for keeps the
    answer its backend name gave, which for an on-device backend is False. That
    leaves the caller here short in one shape: the provider-error trigger asks
    about a provider on a cold start over a dead network, where discovery has
    listed nothing, so a remote-daemon docker provider still reads as on-device
    and raises no notice. Answering True on no evidence is not free either --
    this is also the fallback :func:`is_network_dependent_workspace` reaches for
    a machine with no coordinate of its own, and a dead network must never be
    allowed to withhold a ``local`` workspace's restart.
    """
    if not isinstance(backend_resolver, MngrCliBackendResolver):
        return True
    for provider in backend_resolver.list_providers():
        if provider.provider_name == provider_name:
            if str(provider.config.backend) not in _ON_DEVICE_PROVIDER_BACKENDS:
                return True
            return _is_any_machine_dialled_off_this_device(backend_resolver, provider_name)
    return True


def _is_any_machine_dialled_off_this_device(
    backend_resolver: MngrCliBackendResolver, provider_name: ProviderInstanceName
) -> bool:
    """Whether any machine discovery reports on ``provider_name`` is reached off this device.

    False for a provider discovery has listed no machines for, which is a
    provider that has said nothing rather than one that has said "on device";
    the caller's docstring records what that costs.
    """
    for agent_id in backend_resolver.list_known_agent_ids():
        display_info = backend_resolver.get_agent_display_info(agent_id)
        if display_info is None or display_info.provider_name != str(provider_name):
            continue
        ssh_info = backend_resolver.get_ssh_info(agent_id)
        if ssh_info is not None and not is_loopback_host(ssh_info.host):
            return True
    return False


def _is_discovery_fresh(last_snapshot_at: datetime | None, poll_interval_seconds: float) -> bool:
    """Whether the most recent discovery snapshot is recent enough to trust.

    A snapshot older than ``_DISCOVERY_FRESHNESS_MISSED_SNAPSHOT_COUNT`` polls of
    ``poll_interval_seconds`` (or no snapshot at all) means discovery has stalled
    -- the resolver's host state may pre-date an outage -- so reachability cannot
    be positively established.

    The cadence is a parameter because the snapshot being aged is a *provider's*,
    and each provider re-polls on its own configurable interval: measuring one
    against the stream-wide baseline instead reads a provider that polls more
    slowly than the baseline as permanently stale.
    """
    if last_snapshot_at is None:
        return False
    age_seconds = (datetime.now(timezone.utc) - last_snapshot_at).total_seconds()
    return age_seconds <= _DISCOVERY_FRESHNESS_MISSED_SNAPSHOT_COUNT * poll_interval_seconds


def _workspace_provider_poll_interval_seconds(
    backend_resolver: MngrCliBackendResolver, provider_name: str | None
) -> float:
    """``provider_name``'s own configured discovery cadence, or the stream baseline.

    Discovery reports each provider's ``discovery_poll_interval_seconds`` on its
    snapshots, and a provider that errored keeps its last reported config, so the
    real cadence is in hand for exactly the outages this is used to age. The
    baseline answers for a provider discovery has never described -- which is
    also when the caller is aging the *aggregate* snapshot time rather than one
    provider's (see :func:`_workspace_provider_completed_poll_at`).
    """
    if provider_name is not None:
        for provider in backend_resolver.list_providers():
            if str(provider.provider_name) == provider_name:
                return float(provider.config.discovery_poll_interval_seconds)
    return DISCOVERY_STREAM_POLL_INTERVAL_SECONDS


def _workspace_provider_completed_poll_at(
    backend_resolver: MngrCliBackendResolver, provider_name: str | None
) -> datetime | None:
    """Last completed poll time for ``provider_name``, or the aggregate snapshot fallback.

    A recovery verdict's trustworthiness turns on whether discovery has
    re-observed *this workspace's* host since the outage began. Because each
    provider is discovered on its own decoupled loop, a healthy provider keeps
    emitting fresh snapshots even while an unrelated provider is down -- so this
    uses the workspace's own provider's time, not a single global one. It is the
    time of that provider's last *completed* poll: a poll that ran past its
    timeout carries no hosts, so it re-observes nothing. When the agent's
    provider is known, its time is returned even if ``None`` (no poll of that
    provider has completed yet, so freshness cannot be established and the
    caller treats it as stale). Only when the agent's provider is *unknown* (it
    has not appeared in discovery at all) do we fall back to the aggregate
    snapshot time across all providers.
    """
    if provider_name is not None:
        return backend_resolver.get_last_completed_poll_at_for_provider(ProviderInstanceName(provider_name))
    _, aggregate_snapshot_at = backend_resolver.get_freshness_timestamps()
    return aggregate_snapshot_at


def is_recovery_classification_trustworthy(
    backend_resolver: BackendResolverInterface,
    tracker: SystemInterfaceHealthTracker | None,
    agent_id: AgentId,
) -> bool:
    """Whether what the resolver reports is fresh enough to base a recovery verdict on.

    A negative recovery verdict leans on the host state and the provider error
    the passive discovery resolver reports. Both are properties of a single
    snapshot, so both are only trustworthy once a poll completed at/after the
    outage onset (``get_outage_started_wall_at``) has landed: a snapshot that
    predates the outage still carries the pre-outage host state (a just-stopped
    container still reads RUNNING) and the previous episode's provider error,
    either of which would misclassify the tier. Until then the verdict path
    treats the classification as untrustworthy and returns no verdict.
    Nothing destructive rides on this: the unattended start is dispatched on the
    tracker's stuck edge with no verdict at all, so this gate protects the
    verdict's copy, not an action. It is the *outage* onset rather than the
    current probe-failure run's, because that unattended start clears the run
    within a second of the machine wedging -- and a recovery attempt does not make
    evidence from before the outage current.

    A completed poll that could not read the workspace's host within its per-host
    timeout re-observes nothing of it either: the host's state it leaves in place
    is an earlier poll's, so the classification is untrustworthy until a poll
    reads the host.

    When no onset is recorded (only the force-``mark_stuck`` path, used in tests,
    lacks one) fall back to the absolute-age freshness gate. Only the
    passive-discovery resolver tracks snapshot freshness; for any other resolver
    (e.g. static test resolvers) the classification is treated as trustworthy so
    the verdict path is never gated. Freshness is scoped to the workspace's own
    provider (see ``_workspace_provider_completed_poll_at``), and aged against that
    provider's own cadence.
    """
    if not isinstance(backend_resolver, MngrCliBackendResolver):
        return True
    info = backend_resolver.get_agent_display_info(agent_id)
    provider_name = info.provider_name if info is not None else None
    if (
        info is not None
        and provider_name is not None
        and backend_resolver.is_host_unread_by_last_completed_poll(
            ProviderInstanceName(provider_name), HostId(info.host_id)
        )
    ):
        return False
    last_completed_poll_at = _workspace_provider_completed_poll_at(backend_resolver, provider_name)
    onset = tracker.get_outage_started_wall_at(agent_id) if tracker is not None else None
    if onset is None:
        return _is_discovery_fresh(
            last_completed_poll_at, _workspace_provider_poll_interval_seconds(backend_resolver, provider_name)
        )
    return last_completed_poll_at is not None and last_completed_poll_at >= onset


def _in_band_provider_outage_reason(exc: MngrCommandError, provider_name: str | None) -> str | None:
    """``provider_name``'s own reason for a command ``mngr`` rejected at the provider, or None.

    A provider that reports itself unavailable while it is being *queried* fails
    the command at the provider -- before it ever reaches the host -- and
    ``mngr`` prints that ``ProviderUnavailableError`` on stderr, which is what
    there is to recover here. Only *this machine's* provider answers: the command
    aborts on whichever provider it queried is unavailable, which need not be the
    one being asked about.

    An unknown provider therefore answers nothing rather than taking whichever
    the message names. That is the mngr parser's ``None`` mode, and it is for a
    caller with genuinely no provider to compare against -- a caller that merely
    failed to resolve one has no grounds to adopt some other backend's outage as
    this machine's.

    A provider that instead fails while it is being *constructed* is dropped from
    the command's provider list before the command runs, and so is never queried
    at all. That is the docker backend's dead-daemon path (its state-container
    check runs at construction). It reaches stderr all the same: agent lookup
    keeps those construction skips, and reports an identifier it could not match
    while one of them is unreachable as that provider's outage rather than as a
    missing agent -- which is the same ``ProviderUnavailableError`` shape, and so
    the same reason, as the queried case.

    An outage that reaches stderr in neither shape answers nothing here, and is
    named only once the discovery poll surfaces it.
    """
    if provider_name is None:
        return None
    return parse_provider_unavailable_reason(str(exc), provider_name)


def _record_recovery_failure(
    tracker: SystemInterfaceHealthTracker,
    registry: WorkspaceOperationRegistryInterface,
    workspace_agent_id: AgentId,
    message: str,
    cause: RecoveryFailureCause,
) -> None:
    """Fail the recovery in both the tracker and the operation registry, or in neither.

    The recovery card reads the tracker and the operations endpoint reads the
    registry, so a failure the tracker declines (a probe found the machine
    answering mid-recovery) ends the operation as a success with ``message`` as
    its caveat rather than standing as a failure in one store only.
    """
    if tracker.mark_recovery_failed(workspace_agent_id, message, cause):
        registry.fail(workspace_agent_id, message)
        return
    registry.complete_with_warning(workspace_agent_id, message)


@pure
def _is_host_key_mismatch(exc: MngrCommandError) -> bool:
    """Whether ``mngr`` refused the step because the machine served an SSH host key other than the one pinned for it.

    Neither side of that comparison changes when the machine restarts, so a
    retry or a restart can never get past it.
    """
    return HostKeyMismatchError.__name__ in (exc.error_class, *exc.cause_error_classes)


def _report_recovery_step_failure(
    step_label: str,
    exc: MngrCommandError,
    *,
    workspace_agent_id: AgentId,
    tracker: SystemInterfaceHealthTracker,
    backend_resolver: BackendResolverInterface,
    registry: WorkspaceOperationRegistryInterface,
    connectivity_detector: ConnectivityDetector | None,
) -> None:
    """End the recovery on a failed step, naming the host key or the backend when that is the real cause.

    A step ``mngr`` refused because the machine served an SSH host key other
    than the one pinned for it is reported as that (see
    :func:`_is_host_key_mismatch`), ahead of any provider reason: the surfaces
    must not offer a restart for it.

    Reporting a stop/start that ``mngr`` rejected at the provider as a failed
    step frames a backend outage as a problem with the machine, so the
    provider's own reason is reported instead when there is one (see
    :func:`_in_band_provider_outage_reason` for when there is). The provider is
    resolved here so the lookup rides the failure path only.

    That reason is also *recorded* on the tracker, because this is the first
    observation of the outage anywhere: the rejection is a live one, while the
    discovery snapshot that carries the same outage is up to a provider poll
    interval behind it. Recorded before the RECOVERY_FAILED transition below, so
    the surfaces that re-derive on that edge already see it.

    A step that failed because this *device* is offline (or on a network that
    blocks SSH) reports at warning rather than error. The state it sets is
    unchanged -- RECOVERY_FAILED is truthful, and the user can retry it -- but
    error level is what reaches error reporting, and there is nothing there to
    report: the command was always going to fail, nobody can act on it, and the
    report's own log upload would be making the same doomed network call. The
    device is measured afresh here (see
    :func:`_measure_environment_block_for_failed_recovery`).
    """
    display_info = backend_resolver.get_agent_display_info(workspace_agent_id)
    provider_name = display_info.provider_name if display_info is not None else None
    message = f"{step_label} step of host recovery failed: {exc}"
    cause = RecoveryFailureCause.STEP_FAILED
    reason = None
    if _is_host_key_mismatch(exc):
        cause = RecoveryFailureCause.HOST_KEY_MISMATCH
    elif provider_name is not None:
        reason = _in_band_provider_outage_reason(exc, provider_name)
        if reason is not None:
            tracker.record_backend_outage(workspace_agent_id, provider_name, reason)
            message = f"This workspace's backend is unreachable, so the recovery could not run: {reason}"
            cause = RecoveryFailureCause.PROVIDER_UNREACHABLE
    else:
        pass
    device_block = _measure_environment_block_for_failed_recovery(
        connectivity_detector, backend_resolver, workspace_agent_id
    )
    is_blocked_by_device = device_block is not EnvironmentBlock.NONE
    if is_blocked_by_device:
        verdict = f"this device is {device_block.value}"
    elif cause is RecoveryFailureCause.HOST_KEY_MISMATCH:
        verdict = "reported as a host key mismatch"
    elif reason is not None:
        verdict = "reported as a backend outage"
    else:
        verdict = "reported as a failed step"
    # Which verdict the user was shown, alongside what the command actually
    # printed. The two now differ -- that difference is the whole verdict -- and
    # the raw output is still what a failure nobody anticipated is diagnosed from.
    # The subprocess's captured output tail is appended to this same (single)
    # log record -- reaching minds.log, and error reporting when the record is
    # an error -- rather than carried in the user-facing message above.
    logger.log(
        "WARNING" if is_blocked_by_device else "ERROR",
        "{} step of host recovery for {} failed ({}): {}{}",
        step_label,
        workspace_agent_id,
        verdict,
        exc,
        "" if exc.output_tail is None else f"\nsubprocess output:\n{exc.output_tail}",
    )
    _record_recovery_failure(tracker, registry, workspace_agent_id, message, cause)


def _log_recovery_step_failure_context(
    step_label: str,
    workspace_agent_id: AgentId,
    pinned_instance: DiscoveredAgent | None,
    is_pinned_from_live_snapshot: bool,
    backend_resolver: BackendResolverInterface,
    mngr_host_dir: Path,
) -> None:
    """Log where the failed step's address pointed, and whether this device could still resolve it.

    A step that ``mngr`` rejected names the provider instance it could not use
    (``Unknown provider backend: <instance>``) but not why minds addressed it:
    discovery may have placed the machine from a lifecycle-transition retention
    rather than a live snapshot, the settings file the subprocess loaded may lack
    the instance's block, or the account that owns it may have signed out. Each
    of those is a different fix, so each is recorded here, at info level just
    before the step's error record, where it reaches minds.log and rides that
    record to error reporting as a breadcrumb.

    Account-derived and connection instance names are logged by class only (an
    account instance is named from a user id, or from an email slug in the legacy
    form); any other name is a backend's own instance and is logged as is. Runs
    on the failure path only, reading the profile's config, settings and
    accounts index, and must not raise: it runs before the step's error record,
    which an escaping exception would replace.
    """
    if pinned_instance is None:
        logger.info(
            "{} step of host recovery for {} failed with an unpinned address (discovery placed the machine on no "
            "single host)",
            step_label,
            workspace_agent_id,
        )
        return
    provider_name = str(pinned_instance.provider_name)
    instance_class, owner_signed_in, account_count = _classify_pinned_instance(provider_name, mngr_host_dir)
    backend = "unknown"
    poll_age = "unknown"
    if isinstance(backend_resolver, MngrCliBackendResolver):
        for provider in backend_resolver.list_providers():
            if str(provider.provider_name) == provider_name:
                backend = str(provider.config.backend)
        completed_poll_at = backend_resolver.get_last_completed_poll_at_for_provider(pinned_instance.provider_name)
        if completed_poll_at is not None:
            poll_age = f"{(datetime.now(timezone.utc) - completed_poll_at).total_seconds():.0f}s ago"
        else:
            poll_age = "never"
    host_state = backend_resolver.get_host_state(pinned_instance.host_id)
    logger.info(
        "{} step of host recovery for {} failed with an address pinned to {} (backend {}), placed from {}; "
        "settings block: {}; owning account signed in: {}; signed-in accounts: {}; host state: {}; "
        "provider's last completed poll: {}",
        step_label,
        workspace_agent_id,
        instance_class,
        backend,
        "the live discovery snapshot" if is_pinned_from_live_snapshot else "a lifecycle-transition retention",
        _describe_provider_block(mngr_host_dir, provider_name),
        owner_signed_in,
        account_count,
        "unknown" if host_state is None else host_state.value,
        poll_age,
    )


def _classify_pinned_instance(provider_name: str, mngr_host_dir: Path) -> tuple[str, str, str]:
    """The instance's class, whether a signed-in account owns it, and how many accounts are signed in.

    An ``imbue_cloud_``-prefixed name outside the user-id form is either an
    account's legacy email-slug name or a backend's own instance (such as
    ``imbue_cloud_slice``), which no account owns; it is checked against every
    signed-in account's legacy spelling rather than assumed to be either.
    """
    try:
        accounts = read_signed_in_accounts_from_index_in(mngr_host_dir)
    except (AccountsIndexUnreadableError, OSError, UnicodeDecodeError) as e:
        logger.warning("Could not read the accounts index to diagnose a failed recovery step: {}", type(e).__name__)
        accounts = None
    if is_connection_instance_name(provider_name):
        instance_class = "a connection instance"
        owner_names: set[str] | None = None
    elif is_derived_provider_instance_name(provider_name):
        instance_class = "an account instance (user-id name)"
        owner_names = (
            None if accounts is None else {imbue_cloud_provider_name_for_user(account.user_id) for account in accounts}
        )
    elif provider_name.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX):
        instance_class = "an imbue_cloud_-prefixed instance not in the user-id form"
        owner_names = None if accounts is None else _legacy_account_instance_names(accounts)
    else:
        return f"the instance {provider_name!r}", "n/a", "unknown" if accounts is None else str(len(accounts))
    if accounts is None:
        return instance_class, "unknown (accounts index unreadable)", "unknown"
    if owner_names is None:
        return instance_class, "n/a", str(len(accounts))
    return instance_class, "yes" if provider_name in owner_names else "no", str(len(accounts))


def _legacy_account_instance_names(accounts: Sequence[SignedInAccount]) -> set[str]:
    """The legacy email-slug instance names of ``accounts``, skipping an email that has no slug."""
    names: set[str] = set()
    for account in accounts:
        try:
            names.add(legacy_imbue_cloud_provider_name_for_account(account.email))
        except InvalidImbueCloudAccount:
            continue
    return names


def _describe_provider_block(mngr_host_dir: Path, provider_name: str) -> str:
    """Whether the settings file a ``MNGR_HOST_DIR=mngr_host_dir`` subprocess loads defines ``provider_name``."""
    try:
        settings_path = resolve_active_settings_path_in(mngr_host_dir)
        document = None if settings_path is None else FileMindsSettingsStore(settings_path=settings_path).read()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        # The class only: an OSError's message carries the path, and with it the user's home dir.
        logger.warning(
            "Could not read the mngr settings file to diagnose a failed recovery step: {}", type(e).__name__
        )
        return f"unreadable ({type(e).__name__})"
    if document is None:
        return "no active mngr profile"
    providers = document.get("providers", {})
    block = providers.get(provider_name) if isinstance(providers, dict) else None
    if not isinstance(block, dict):
        return "absent"
    return "present, disabled" if block.get("is_enabled") is False else "present, enabled"


def read_environment_block(
    connectivity_detector: ConnectivityDetector | None,
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: AgentId,
) -> EnvironmentBlock:
    """The device-level condition that explains this workspace being unreachable, if any.

    Both halves are required: a confirmed-bad reading, and a workspace that
    actually needs the network to be reached. A docker container on this laptop
    is reachable with the wifi off, so a dead network explains nothing about it
    and must not soften how its failures are reported.

    Reads the cached reading rather than probing, for callers that cannot block
    for a probe, and an ``UNKNOWN`` cache answers NONE, which is the no-op. A
    recovery that has just failed measures the device afresh instead (see
    :func:`_measure_environment_block_for_failed_recovery`).
    """
    if connectivity_detector is None:
        return EnvironmentBlock.NONE
    if not is_network_dependent_workspace(backend_resolver, workspace_agent_id):
        return EnvironmentBlock.NONE
    return connectivity_detector.get_reading().environment_block


def _measure_environment_block_for_failed_recovery(
    connectivity_detector: ConnectivityDetector | None,
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: AgentId,
) -> EnvironmentBlock:
    """:func:`read_environment_block` from a fresh probe, for a recovery that has just failed.

    The cached reading can be the very one that let the recovery run, and
    nothing probes again once a reading clears. A failure is evidence that it
    may have been wrong, so it is measured again before the failure is filed.
    A bad answer also turns the detector's watch back on, so the surfaces name
    the network rather than offer a restart that would fail the same way.
    Blocks for seconds, which the recovery's own worker thread can afford.
    """
    if connectivity_detector is None:
        return EnvironmentBlock.NONE
    if not is_network_dependent_workspace(backend_resolver, workspace_agent_id):
        return EnvironmentBlock.NONE
    try:
        reading = connectivity_detector.probe_now(max_reuse_age_seconds=_GATE_READING_REUSE_SECONDS)
    except (
        MindError,
        MngrError,
        OSError,
        RuntimeError,
        ValueError,
        ConcurrencyGroupError,
        ConcurrencyExceptionGroup,
    ) as exc:
        logger.opt(exception=exc).warning(
            "Could not re-measure this device for the failed recovery of {}; using the last reading: {}",
            workspace_agent_id,
            exc,
        )
        return connectivity_detector.get_reading().environment_block
    return reading.environment_block


def read_environment_condition(
    connectivity_detector: ConnectivityDetector | None,
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: AgentId,
) -> EnvironmentCondition:
    """:func:`read_environment_block` for a surface, which also needs to know when nothing was measured.

    The same two halves, and the same cached reading. What differs is the
    answer for a reading that has not been taken: a surface handed NONE for one
    treats the device as cleared and blames the provider or the machine, which
    after a wake is exactly wrong. UNKNOWN lets it decline instead. Still NONE
    for a machine on this device, about which the reading says nothing either way.
    """
    if connectivity_detector is None:
        return EnvironmentCondition.NONE
    if not is_network_dependent_workspace(backend_resolver, workspace_agent_id):
        return EnvironmentCondition.NONE
    return connectivity_detector.get_reading().environment_condition


def _build_mngr_stop_argv(mngr_binary: str, agent_address: str) -> list[str]:
    """Build the argv for ``mngr stop`` on ``agent_address``, stopping its host with it.

    ``-v`` (DEBUG console logging to stderr) instead of ``--quiet``: the output
    goes to the capture pipe, not a terminal, and it is the per-step timeline
    that makes a killed-on-timeout command diagnosable (see ``output_tail`` on
    ``MngrCommandError``). ``--quiet`` here is what left every production start
    timeout a black box. The timeline stays on that tail and off the error
    message, which ``mngr_failure_verdict`` narrows to mngr's verdict alone.

    ``--format jsonl`` so a failed stop writes mngr's ``error`` record to
    stdout, naming the class of the error it failed on (see
    :func:`_is_host_key_mismatch`); the logging ``-v`` widens stays on stderr.
    """
    return [mngr_binary, "stop", agent_address, "-v", "--stop-host", "--format", "jsonl"]


def _build_mngr_start_argv(mngr_binary: str, agent_address: str) -> list[str]:
    """Build the argv for ``mngr start`` on ``agent_address`` (also starts the host if it is stopped).

    ``-v`` instead of ``--quiet`` for the same reason as ``_build_mngr_stop_argv``.

    Structured output because the recovery needs two things the human output
    does not carry: whether a host was actually booted, and, when the start
    fails, the class of the error it failed on. ``--format jsonl`` writes both
    to stdout as records (``start_result``, ``error``) and suppresses the human
    lines, while all of mngr's logging -- everything ``-v`` widens -- goes to
    stderr, so the two flags do not fight.
    """
    return [mngr_binary, "start", agent_address, "-v", "--format", "jsonl"]


def _did_start_boot_a_host(stdout: str) -> bool | None:
    """Read ``was_host_started`` out of the ``start_result`` record of ``mngr start --format jsonl``, or None.

    None means the output did not answer, which is not the same as answering
    "nothing booted": an ``mngr`` on PATH too old to report the field leaves the
    question open, and a caller must keep the failed-restart framing rather than
    reading silence as a no-op. Because that silently disables the no-op
    detection for every recovery, it is logged rather than passed over.
    """
    for line in reversed(stdout.splitlines()):
        event = parse_mngr_jsonl_event(line)
        if event is None or event.get("event") != "start_result":
            continue
        was_host_started = event.get("was_host_started")
        if isinstance(was_host_started, bool):
            return was_host_started
        logger.warning(
            "`mngr start` reported no was_host_started, so a start that booted nothing cannot be told "
            "from one that did: {!r}",
            line.strip()[:200],
        )
        return None
    logger.warning(
        "Could not read `mngr start`'s result record, so a start that booted nothing cannot be told "
        "from one that did: {!r}",
        stdout.strip()[-200:],
    )
    return None


class RecoveryReadinessOutcome(UpperCaseStrEnum):
    """How the post-recovery wait for the system interface ended."""

    # The interface answered 200: the recovery converged.
    READY = auto()
    # The whole cold-boot budget elapsed with no answer: the recovery did not converge.
    TIMED_OUT = auto()
    # The process is shutting down, so the wait was cut short. This says nothing
    # about whether the workspace recovered -- it is not a verdict either way.
    ABANDONED = auto()


class RecoveryReadinessResult(FrozenModel):
    """How the post-recovery wait ended, with the last thing its probe saw."""

    outcome: RecoveryReadinessOutcome = Field(description="How the wait ended")
    last_probe: WorkspaceProbeOutcome | None = Field(
        description="What the final probe came back with; None when the wait ended before it probed at all"
    )

    @property
    def last_probe_summary(self) -> str:
        return self.last_probe.summary if self.last_probe is not None else "never probed"


def _await_system_interface_ready(
    workspace_agent_id: AgentId,
    tracker: SystemInterfaceHealthTracker,
    mngr_forward_port: int,
    preauth_cookie: str,
    ca_cert_path: Path,
    wait_seconds: float,
    concurrency_group: ConcurrencyGroup,
) -> RecoveryReadinessResult:
    """Poll the system interface through the plugin until it answers 200, the budget elapses, or shutdown.

    The wait spans a full cold boot, which is far longer than the group's ~10s
    exit budget, so it sleeps on the group's shutdown event rather than a bare
    timer: a quit during a recovery must not leave this thread parked in an
    uninterruptible sleep that outlives the join and fails the group's exit.
    Shutdown is reported as its own outcome (never as a timeout), because a
    truncated wait is not evidence that the recovery failed.

    The tracker is asked before every probe whether a probe success has
    already landed during this recovery, and a machine one has is READY
    without another: the plugin's report of the shell answering the renderer
    lands there, and it is the same evidence this probe is after -- so when
    this probe's own path is what is broken, the machine still stops being
    described as failing the moment it is seen answering, instead of after the
    whole budget.

    What each failed probe got back is logged as it changes (and once a minute
    while it does not), and the last of them rides on the result: a wait that
    times out while the renderer is connected through the same plugin is
    undiagnosable without knowing whether its probes were refused, timed out,
    or answered with something other than a 200.
    """
    probe_log_gate = AgentFailureLogGate()
    last_outcome: WorkspaceProbeOutcome | None = None
    with make_workspace_probe_client(
        preauth_cookie=preauth_cookie,
        probe_timeout_seconds=_WORKSPACE_PROBE_TIMEOUT_SECONDS,
        ca_cert_path=ca_cert_path,
    ) as probe_client:
        # The budget is for the interface to answer, so it starts once there is a client to ask with: building
        # the client loads the CA, and a budget that ran during that could end before the first probe.
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if concurrency_group.is_shutting_down():
                return RecoveryReadinessResult(outcome=RecoveryReadinessOutcome.ABANDONED, last_probe=last_outcome)
            if tracker.was_seen_answering_during_recovery(workspace_agent_id):
                logger.info(
                    "Ending the readiness wait for {}: the machine was seen answering before this probe reached it",
                    workspace_agent_id,
                )
                return RecoveryReadinessResult(outcome=RecoveryReadinessOutcome.READY, last_probe=last_outcome)
            outcome = probe_workspace_through_plugin(
                probe_client=probe_client,
                mngr_forward_port=mngr_forward_port,
                workspace_id=str(workspace_agent_id),
            )
            last_outcome = outcome
            if outcome.is_ready:
                return RecoveryReadinessResult(outcome=RecoveryReadinessOutcome.READY, last_probe=outcome)
            if probe_log_gate.should_log_failure(workspace_agent_id, outcome.summary):
                logger.info(
                    "Probed the system interface of {} during its recovery without a 200: {}",
                    workspace_agent_id,
                    outcome.summary,
                )
            if concurrency_group.shutdown_event.wait(timeout=_RECOVERY_PROBE_INTERVAL_SECONDS):
                return RecoveryReadinessResult(outcome=RecoveryReadinessOutcome.ABANDONED, last_probe=last_outcome)
    return RecoveryReadinessResult(outcome=RecoveryReadinessOutcome.TIMED_OUT, last_probe=last_outcome)


class RecoveryWorkerFailureHandler(MutableModel):
    """Callable ``on_failure`` hook for the recovery worker thread.

    The recovery page only leaves its in-flight state on a HEALTHY or
    RECOVERY_FAILED transition, and the tracker is already RECOVERING when the
    worker starts. If the worker thread crashes unexpectedly, the
    ``ConcurrencyGroup`` invokes this so the tracker still reaches RECOVERY_FAILED
    (and the v1 operation registry reaches FAILED) instead of the page / poller
    hanging. The crash itself is logged by the ``ObservableThread`` machinery, so
    this only records the recovery state.
    """

    tracker: SystemInterfaceHealthTracker = Field(frozen=True, description="Health tracker to transition.")
    workspace_agent_id: AgentId = Field(frozen=True, description="Workspace agent whose recovery worker crashed.")
    registry: WorkspaceOperationRegistryInterface = Field(
        frozen=True, description="In-memory operation registry to mark FAILED."
    )

    def __call__(self, exc: BaseException) -> None:
        message = f"The recovery worker failed unexpectedly: {exc}"
        _record_recovery_failure(
            self.tracker, self.registry, self.workspace_agent_id, message, RecoveryFailureCause.WORKER_CRASHED
        )


class RecoveryDispatchOutcome(UpperCaseStrEnum):
    """What a call to :func:`dispatch_host_recovery` did."""

    DISPATCHED = auto()
    ALREADY_RUNNING = auto()
    OPERATION_CONFLICT = auto()
    SPAWN_FAILED = auto()


class HostRecoveryTrigger(UpperCaseStrEnum):
    """What asked for a host recovery; recorded on the recovery worker's log records."""

    # The ``/api/v1`` restart or machine-resize routes: a recovery card click, or
    # an agent inside a workspace calling the route.
    API = auto()
    # The STUCK-edge dispatch (``UnattendedRecoveryDispatcher``), which nobody asked for.
    UNATTENDED = auto()


def dispatch_host_recovery(
    workspace_agent_id: AgentId,
    tracker: SystemInterfaceHealthTracker,
    backend_resolver: BackendResolverInterface,
    registry: WorkspaceOperationRegistryInterface,
    concurrency_group: ConcurrencyGroup,
    mngr_binary: str,
    mngr_host_dir: Path,
    mngr_forward_port: int,
    mngr_forward_preauth_cookie: str | None,
    kind: HostRecoveryKind,
    trigger: HostRecoveryTrigger,
    connectivity_detector: ConnectivityDetector | None = None,
) -> RecoveryDispatchOutcome:
    """Claim the recovery for ``workspace_agent_id`` and spawn its worker.

    The single dispatch path -- the ``/api/v1`` restart route and the unattended
    STUCK dispatch both come through here -- so there is exactly one place that
    claims RECOVERING, opens the operation record, and spawns the worker.
    Only ``kind`` and ``trigger`` differ between them: ``kind`` decides whether
    the worker stops the host before starting it, and ``trigger`` only labels
    the worker's log records.

    ``registry.start_if_idle`` is the one claim, and winning it is what makes
    this caller the recovery's owner. Workspace operations are serialized, so
    the workspace's single operation slot decides: a caller that loses it to
    another recovery gets ``ALREADY_RUNNING`` and must not spawn a second worker
    racing the first's commands, and one that loses it to a backup update /
    configure / restore gets ``OPERATION_CONFLICT``. A spawn failure ends the
    recovery in the tracker and the operation registry alike (see
    :func:`_record_recovery_failure`), so nothing polls forever.

    One atomic claim rather than a read followed by an unconditional
    ``registry.start``, which would *replace* whatever record won the race --
    stranding that operation's poller and letting its terminal complete/fail
    land on the recovery's record. The unattended dispatch is what makes the
    race real: it runs on the probe thread rather than a request thread, and a
    restore stops the workspace's services for minutes, which is exactly what
    drives the agent STUCK in the first place.

    The tracker is marked only after the slot is won, so RECOVERING is never
    claimed for a recovery that turns out not to be this caller's to run.
    """
    if not registry.start_if_idle(
        workspace_agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc), None
    ):
        # Which operation blocked us decides what the caller is told. Re-read
        # rather than trusting a prior read: only the claim itself is ordered
        # against the other dispatches, and the record may already have moved on.
        blocking_operation = registry.get(workspace_agent_id)
        if blocking_operation is not None and blocking_operation.kind == WorkspaceOperationKind.RECOVERY:
            return RecoveryDispatchOutcome.ALREADY_RUNNING
        return RecoveryDispatchOutcome.OPERATION_CONFLICT

    tracker.mark_recovering(workspace_agent_id, kind)

    # is_checked=False + on_failure: a crash of the one-shot worker ends the
    # recovery in both stores (see _record_recovery_failure, which decides
    # whether that is a failure or a completion carrying the error), so neither
    # the recovery surface nor the operation poller hangs. The spawn itself can
    # also raise when the group is shutting down; since RECOVERING is already
    # claimed, end it the same way.
    try:
        concurrency_group.start_new_thread(
            target=_run_host_recovery_sequence_with_log_context,
            kwargs={
                "trigger": trigger,
                "workspace_agent_id": workspace_agent_id,
                "tracker": tracker,
                "backend_resolver": backend_resolver,
                "mngr_binary": mngr_binary,
                "mngr_host_dir": mngr_host_dir,
                "concurrency_group": concurrency_group,
                "mngr_forward_port": mngr_forward_port,
                "mngr_forward_preauth_cookie": mngr_forward_preauth_cookie,
                "registry": registry,
                "kind": kind,
                "connectivity_detector": connectivity_detector,
            },
            name=f"workspace-recovery-{workspace_agent_id}",
            daemon=True,
            is_checked=False,
            on_failure=RecoveryWorkerFailureHandler(
                tracker=tracker, workspace_agent_id=workspace_agent_id, registry=registry
            ),
        )
    # Both concurrency families are named on purpose: an exited group raises
    # InvalidConcurrencyGroupStateError (a ConcurrencyGroupError), but a group
    # that is shutting down -- or that already has a failed checked strand --
    # raises ConcurrencyExceptionGroup, which descends from ExceptionGroup
    # instead. An escape here would kill the health-probe thread this can be
    # called on, whose own dispatch catches only OSError/RuntimeError/ValueError.
    except (OSError, RuntimeError, ConcurrencyGroupError, ConcurrencyExceptionGroup) as exc:
        # Error level so the failure reaches Sentry: the recovery surface is
        # quiet, so a recovery that never even spawned must report itself.
        logger.opt(exception=exc).error("Failed to spawn recovery worker for {}: {}", workspace_agent_id, exc)
        message = f"Could not start the recovery worker: {exc}"
        _record_recovery_failure(
            tracker, registry, workspace_agent_id, message, RecoveryFailureCause.WORKER_NOT_STARTED
        )
        return RecoveryDispatchOutcome.SPAWN_FAILED
    return RecoveryDispatchOutcome.DISPATCHED


def _run_host_recovery_sequence_with_log_context(
    trigger: HostRecoveryTrigger,
    workspace_agent_id: AgentId,
    tracker: SystemInterfaceHealthTracker,
    backend_resolver: BackendResolverInterface,
    mngr_binary: str,
    mngr_host_dir: Path,
    concurrency_group: ConcurrencyGroup,
    mngr_forward_port: int,
    mngr_forward_preauth_cookie: str | None,
    registry: WorkspaceOperationRegistryInterface,
    kind: HostRecoveryKind,
    connectivity_detector: ConnectivityDetector | None,
) -> None:
    """Run the recovery with which recovery it is bound onto every log record it writes.

    A failed step's error record otherwise says neither whether the stop step
    ran first, nor whether anyone asked for the recovery, nor which provider the
    machine is on -- the facts that separate one population of failures from
    another once they are grouped together in error reporting.
    """
    display_info = backend_resolver.get_agent_display_info(workspace_agent_id)
    with logger.contextualize(
        recovery_kind=kind.value,
        recovery_trigger=trigger.value,
        provider_name=display_info.provider_name if display_info is not None else None,
    ):
        run_host_recovery_sequence(
            workspace_agent_id=workspace_agent_id,
            tracker=tracker,
            backend_resolver=backend_resolver,
            mngr_binary=mngr_binary,
            mngr_host_dir=mngr_host_dir,
            concurrency_group=concurrency_group,
            mngr_forward_port=mngr_forward_port,
            mngr_forward_preauth_cookie=mngr_forward_preauth_cookie,
            registry=registry,
            kind=kind,
            connectivity_detector=connectivity_detector,
        )


class UnattendedRecoveryDispatcher(MutableModel):
    """Stuck-edge callback that starts a machine back up when it wedges.

    A machine that stops answering gets one idempotent ``mngr start`` without
    the user asking, and the band reports it. Running in the backend rather than
    a renderer means it also covers a machine no window is displaying.

    Wired to ``add_on_stuck_edge_callback`` rather than the general on-change
    firehose: it must run once per outage episode, and the edge is the
    once-per-episode event -- the state is re-reported on every failing lap.

    ``HostRecoveryKind.START`` throughout: a pure ``mngr start`` checks ground
    truth at commit time and no-ops against a host that is already running, so
    an unattended dispatch can never bounce a live container out from under
    someone. Bouncing a running-but-wedged machine stays a decision the user
    makes, on the recovery card -- which is the only path that ever dispatches
    ``HostRecoveryKind.RESTART``.

    A machine on the far side of a network this device cannot use is the one
    case where the dispatch is withheld rather than run. Every remote machine
    goes STUCK together when the wifi drops, and every ``mngr start`` aimed at
    them fails at DNS -- turning one local condition into a burst of
    RECOVERY_FAILED cards, each with an error report of its own. So a
    network-dependent workspace's dispatch first asks the device whether it can
    reach anything, and on a confirmed no it remembers the machine as owed (the
    card and band read the same condition off the detector's published state).
    The owed dispatches run when connectivity comes back, for whichever
    machines are still stuck by then.

    The gate deliberately runs off the stuck-edge thread. That edge is fired
    from the health probe loop, which every other workspace's probing is queued
    behind, and the connectivity probe costs seconds; the wait happens on a
    one-shot worker instead. Nothing is lost by the delay -- the machine is
    already stuck, and ``mngr start`` is idempotent.
    """

    tracker: SystemInterfaceHealthTracker = Field(frozen=True, description="Tracker whose edges drive this.")
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Resolves the host to start.")
    registry: WorkspaceOperationRegistryInterface = Field(frozen=True, description="Operation record for the start.")
    concurrency_group: ConcurrencyGroup = Field(frozen=True, description="Parent group for the recovery worker.")
    mngr_binary: str = Field(frozen=True, description="mngr executable the start shells out to.")
    mngr_host_dir: Path = Field(frozen=True, description="MNGR_HOST_DIR for the start's mngr calls.")
    mngr_forward_port: int = Field(frozen=True, description="Forward port used to probe for recovery.")
    mngr_forward_preauth_cookie: str | None = Field(frozen=True, description="Preauth cookie for that probe.")
    should_decline_dispatch: Callable[[AgentId], bool] | None = Field(
        default=None,
        frozen=True,
        description="Optional veto asked at every dispatch point, deferred ones included; None never declines.",
    )
    connectivity_detector: ConnectivityDetector | None = Field(
        default=None,
        frozen=True,
        description=(
            "Answers whether this device can reach anything, so a dispatch that would fail for "
            "local reasons is withheld and owed instead. None dispatches unconditionally, which "
            "is the behaviour without any environment signals at all."
        ),
    )
    read_cloud_lifecycle: Callable[[AgentId], WorkspaceStatus | None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "A live read of a cloud workspace's connector lifecycle status (None when it cannot be read). "
            "A machine the connector reports stopping, stopped or starting is down because someone asked "
            "for that -- an owner on another device, an operator, a migration -- and is never started "
            "here; discovery's cadence can lag the STUCK edge, so the reading is taken live. None (no "
            "reader) dispatches as before."
        ),
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Machines whose unattended start was withheld because this device could not
    # reach anything, held until it can. Per-process and deliberately small: it
    # is a list of starts the app owes right now, not a history, and a quit
    # takes it with it (a machine still down at the next launch is picked up by
    # session restore, which starts it as a matter of course).
    _owed_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _owed_agent_ids: set[str] = PrivateAttr(default_factory=set)
    # Machines whose update veto is waived: the apply window handed them back,
    # and the hand-back must reach ``mngr start`` through the gate and the owed
    # set without the veto re-arming a window that just expired. Cleared by the
    # next stuck edge, which is a new outage episode with its own veto.
    _update_veto_waived_agent_ids: set[str] = PrivateAttr(default_factory=set)

    def __call__(self, agent_id: AgentId) -> None:
        with self._owed_lock:
            self._update_veto_waived_agent_ids.discard(str(agent_id))
        self._dispatch_from_edge(agent_id)

    def dispatch_after_update_window(self, agent_id: AgentId) -> None:
        """The apply window's hand-back: a window that expired with the machine still stuck.

        The same flow as the stuck edge -- the suppression check, the
        connectivity gate, the owed set -- with the update veto waived: the
        window withdrawing is the update machinery's last word on the machine
        until a new stuck edge asks it again.
        """
        with self._owed_lock:
            self._update_veto_waived_agent_ids.add(str(agent_id))
        self._dispatch_from_edge(agent_id)

    def _dispatch_from_edge(self, agent_id: AgentId) -> None:
        # A machine the user stopped is unreachable on purpose. Starting it
        # again here would undo an action they just took, with no window open
        # to explain why it came back.
        if self.tracker.is_unattended_recovery_suppressed(agent_id):
            logger.info("Not auto-starting {}: it was stopped on purpose", agent_id)
            return
        # An update's apply takes the services down on purpose; the veto reads the
        # workspace's run record over exec, so it goes ahead of the connectivity gate.
        if self._is_dispatch_declined(agent_id):
            return
        if not is_network_dependent_workspace(self.backend_resolver, agent_id):
            self._dispatch(agent_id)
            return
        # The readings this needs (the connector's word on the machine, then
        # the device's condition) take seconds, and this call is on the probe
        # loop's thread, so the whole decision goes to a worker. The detector
        # travels as an argument so the worker asks a real one or none, never
        # a field that changed under it.
        try:
            self.concurrency_group.start_new_thread(
                target=self._dispatch_once_gates_pass,
                args=(agent_id, self.connectivity_detector),
                name=f"unattended-recovery-gate-{agent_id}",
                daemon=True,
                is_checked=False,
            )
        # Same two families ``dispatch_host_recovery`` names: an exited group
        # raises ConcurrencyGroupError, one that is shutting down (or already
        # has a failed checked strand) raises ConcurrencyExceptionGroup. An
        # escape here would kill the probe thread this runs on.
        except (OSError, RuntimeError, ConcurrencyGroupError, ConcurrencyExceptionGroup) as exc:
            # Nothing to recover into: the group can no longer run work, which
            # means the app is on its way down.
            logger.warning("Could not start the connectivity gate for {}: {}", agent_id, exc)

    def _is_dispatch_declined(self, agent_id: AgentId) -> bool:
        """Whether the update machinery vetoes starting ``agent_id`` right now.

        Asked at every dispatch point rather than once on the stuck edge. The
        veto passes a run that is still preparing, and both deferred paths reach
        their dispatch well after the edge -- the connectivity gate by the
        seconds its probe costs, an owed start by the length of a device outage
        -- so an apply that began in between is exactly what this is here to
        stand back from.
        """
        with self._owed_lock:
            if str(agent_id) in self._update_veto_waived_agent_ids:
                return False
        return self.should_decline_dispatch is not None and self.should_decline_dispatch(agent_id)

    def _dispatch_once_gates_pass(self, agent_id: AgentId, detector: ConnectivityDetector | None) -> None:
        """Worker body for a network-dependent machine: the connector's word first, then the device's condition."""
        if self.read_cloud_lifecycle is not None:
            if self._is_stop_requested_elsewhere(agent_id):
                return
            # The read took seconds, in which the machine can have answered
            # again or been stopped from inside the app.
            if not self._is_start_still_due(agent_id, "gated start"):
                return
        if detector is None:
            self._dispatch(agent_id)
            return
        self._dispatch_once_connectivity_is_known(agent_id, detector)

    def _is_start_still_due(self, agent_id: AgentId, start_description: str) -> bool:
        """Re-read, after a wait, the conditions an unattended start was dispatched on.

        A stop or a destroy marks the machine *before* its own command runs,
        precisely so a dispatch cannot undo it, and a destroy takes no
        operation slot for the dispatch to lose; a machine a recovery has
        already claimed is being handled by whatever claimed it. An update's
        apply owns the machine for its duration: dropped rather than owed,
        because the stuck edge already armed the apply window, and its expiry
        is what still restarts a machine that really died.
        """
        if self.tracker.get_health(agent_id) is not AgentHealth.STUCK:
            logger.info("Dropping the {} of {}: it is no longer stuck", start_description, agent_id)
            return False
        if self.tracker.is_unattended_recovery_suppressed(agent_id):
            logger.info("Dropping the {} of {}: it was stopped on purpose", start_description, agent_id)
            return False
        if self._is_dispatch_declined(agent_id):
            logger.info("Dropping the {} of {}: its update's apply owns the machine", start_description, agent_id)
            return False
        return True

    def _is_stop_requested_elsewhere(self, agent_id: AgentId) -> bool:
        """Whether the connector says this machine is down because someone asked for that.

        Read live rather than from discovery: the STUCK edge fires seconds into
        an outage, while discovery reports the connector's state once a poll.
        A machine in a connector-owned lifecycle state is marked the way an
        in-app stop marks it, so nothing here starts it until a probe finds it
        answering again; a reading that cannot be taken changes nothing (the
        connector itself refuses to start a machine an operator holds).
        """
        if self.read_cloud_lifecycle is None:
            return False
        try:
            status = self.read_cloud_lifecycle(agent_id)
        # The same fence as the connectivity probe's, for the same reason: a
        # reading that could not be taken is no evidence, and this worker is
        # the one dispatch this edge gets.
        except (MindError, MngrError, OSError, RuntimeError, ValueError) as exc:
            logger.opt(exception=exc).warning(
                "The connector's lifecycle read for {} failed; dispatching as though its stop were not requested: {}",
                agent_id,
                exc,
            )
            return False
        if status not in CONNECTOR_OWNED_WORKSPACE_STATUSES:
            return False
        logger.info(
            "Not auto-starting {}: its stop was requested (the connector reports it {})",
            agent_id,
            status.value,
        )
        self.tracker.suppress_unattended_recovery(agent_id)
        return True

    def _read_device_block_for_gate(self, agent_id: AgentId, detector: ConnectivityDetector) -> EnvironmentBlock:
        """Measure the device for the gate, probing again when a sleep voided the measurement.

        A wake landing mid-probe hands back the blanked UNKNOWN reading rather
        than the network the laptop went to sleep on, and UNKNOWN blocks
        nothing. Acting on it would start the machine over whatever network the
        laptop woke onto without anyone having looked at it -- which, right
        after a wake, is the network most likely to be dead. The probe after the
        wake is the one that describes it, so take it. Only when every attempt
        is voided does the gate fall back to dispatching on no evidence, for the
        reason :meth:`_dispatch_once_connectivity_is_known` gives for a probe
        that raised.
        """
        for attempt in range(1, _GATE_VOIDED_READING_ATTEMPT_LIMIT + 1):
            reading = detector.probe_now(max_reuse_age_seconds=_GATE_READING_REUSE_SECONDS)
            if reading.observed_at is not None:
                return reading.environment_block
            # A probe the shutdown cut short hands back the same blank, and there
            # is no network left to measure on the way out.
            if detector.is_shutting_down():
                return EnvironmentBlock.NONE
            if attempt < _GATE_VOIDED_READING_ATTEMPT_LIMIT:
                logger.info(
                    "Probing the device again for the gated start of {}: a wake voided the reading (attempt {} of {})",
                    agent_id,
                    attempt,
                    _GATE_VOIDED_READING_ATTEMPT_LIMIT,
                )
        logger.warning(
            "Dispatching the gated start of {} as though the device were fine: every reading was voided by a wake",
            agent_id,
        )
        return EnvironmentBlock.NONE

    def _dispatch_once_connectivity_is_known(self, agent_id: AgentId, detector: ConnectivityDetector) -> None:
        """Worker body: probe the device, then either dispatch or record the start as owed.

        The detector is handed in rather than read off the field, so the reading
        is always a real one: the gate worker calls this only with a detector
        to consult, and dispatches directly when it has none.

        The reading costs seconds, and the machine can move out from under them,
        so the dispatch conditions are re-read here rather than trusted from
        before the probe -- the same ones, in the same order, that
        :meth:`on_connectivity_recovered` re-reads before it dispatches an owed
        start (:meth:`_is_start_still_due`).
        """
        try:
            block = self._read_device_block_for_gate(agent_id, detector)
        # The group refusing one of the probe's rounds is the spawn failure one
        # frame later, and gets the same answer for the same reason: it only
        # refuses once the app is going down, so there is nothing left to
        # dispatch onto -- and a dispatch that then loses its own spawn would
        # report a RECOVERY_FAILED, at error level, on the way out.
        except (ConcurrencyGroupError, ConcurrencyExceptionGroup) as exc:
            logger.warning("Dropping the gated start of {}: the group can no longer probe: {}", agent_id, exc)
            return
        # Everything else the probe reaches is the walk behind its endpoints, on
        # an app that is otherwise fine. A reading that could not be taken is no
        # evidence, and no evidence suppresses nothing here. Withholding instead
        # would strand the machine: the owed set is drained by a connectivity
        # recovery, and a probe that never landed can produce no such edge.
        except (MindError, MngrError, OSError, RuntimeError, ValueError) as exc:
            logger.opt(exception=exc).warning(
                "The connectivity gate's probe for {} failed; dispatching as though the device were fine: {}",
                agent_id,
                exc,
            )
            block = EnvironmentBlock.NONE
        if not self._is_start_still_due(agent_id, "gated start"):
            return
        if block is EnvironmentBlock.NONE:
            self._dispatch(agent_id)
            return
        with self._owed_lock:
            self._owed_agent_ids.add(str(agent_id))
        logger.info(
            "Withholding the unattended start of {}: this device is {}. It is owed until connectivity returns",
            agent_id,
            block.value,
        )
        # A recovery that landed while the lines above ran drained an owed set
        # this machine had not joined yet, and no second one is coming: the
        # detector fires on the bad -> good edge alone and stops probing at it,
        # so the machine would sit STUCK behind a device condition that no
        # longer holds, with nothing to clear it. Draining again here is the
        # remedy. The question is whether an edge is still to come rather than
        # whether the reading currently reads clear, because a wake blanks the
        # reading to UNKNOWN while leaving the watch on -- and a machine whose
        # gate happened to be interrupted by one must stay owed rather than be
        # released onto a network nothing has looked at. Reaching here at all
        # means this gate's own probe stored a bad reading (a disqualified one
        # answers UNKNOWN, whose block is NONE, and takes the dispatch path), so
        # the watch is off only if a recovery took it off.
        if not detector.is_watching_for_recovery():
            self.on_connectivity_recovered()

    def on_connectivity_recovered(self) -> None:
        """Run the starts withheld while this device could not reach anything.

        Registered as the detector's recovery callback. Only machines that are
        *still* stuck are started: one that answered again in the meantime (the
        outage was the network the whole time, so most of them will have) needs
        nothing, and one that has moved on to RECOVERING or RECOVERY_FAILED is
        already being handled by whatever moved it.

        Machines are claimed one at a time, in the order they sort, rather than
        the set being emptied up front. Both halves of that matter, because this
        drain gets one attempt: the detector fires on the bad -> good edge alone
        and stops watching at it, so a machine dropped here waits behind a
        waiting-for-network card on a working network with nothing left to come
        back for it. Fencing each release covers what a release is expected to
        raise; claiming one at a time covers what it is not, leaving everything
        this call never reached still owed for the next drain to find.
        """
        while (aid_str := self._claim_next_owed_agent_id()) is not None:
            # The two families are the ones a recovery's registry and tracker
            # calls raise -- the same pair the detector's own callback fence
            # names.
            try:
                self._release_owed_start(AgentId(aid_str))
            except (MindError, MngrError) as exc:
                logger.opt(exception=exc).warning("The owed start of {} could not be released: {}", aid_str, exc)

    def _claim_next_owed_agent_id(self) -> str | None:
        """Take the lowest-sorting owed machine out of the set, or None once it is empty."""
        with self._owed_lock:
            if not self._owed_agent_ids:
                return None
            aid_str = min(self._owed_agent_ids)
            self._owed_agent_ids.remove(aid_str)
            return aid_str

    def _release_owed_start(self, agent_id: AgentId) -> None:
        """Start one owed machine, if it still needs and may take a start."""
        if not self._is_start_still_due(agent_id, "owed start"):
            return
        if self._is_stop_requested_elsewhere(agent_id):
            return
        self._dispatch(agent_id)

    def _dispatch(self, agent_id: AgentId) -> None:
        """Run the unattended start and report which of the dispatch outcomes it hit."""
        outcome = dispatch_host_recovery(
            workspace_agent_id=agent_id,
            tracker=self.tracker,
            backend_resolver=self.backend_resolver,
            registry=self.registry,
            concurrency_group=self.concurrency_group,
            mngr_binary=self.mngr_binary,
            mngr_host_dir=self.mngr_host_dir,
            mngr_forward_port=self.mngr_forward_port,
            mngr_forward_preauth_cookie=self.mngr_forward_preauth_cookie,
            kind=HostRecoveryKind.START,
            trigger=HostRecoveryTrigger.UNATTENDED,
            connectivity_detector=self.connectivity_detector,
        )
        logger.info("Unattended recovery for {}: {}", agent_id, outcome.value)


def run_host_recovery_sequence(
    workspace_agent_id: AgentId,
    tracker: SystemInterfaceHealthTracker,
    backend_resolver: BackendResolverInterface,
    mngr_binary: str,
    mngr_host_dir: Path,
    concurrency_group: ConcurrencyGroup,
    mngr_forward_port: int,
    mngr_forward_preauth_cookie: str | None,
    registry: WorkspaceOperationRegistryInterface,
    kind: HostRecoveryKind,
    startup_wait_seconds: float = _HOST_RECOVERY_STARTUP_WAIT_SECONDS,
    connectivity_detector: ConnectivityDetector | None = None,
) -> None:
    """Background worker: bring the workspace's host back, then await recovery.

    Drives the health tracker to HEALTHY on recovery or RECOVERY_FAILED (with a
    reason) when a step errors or the system interface does not return within
    ``startup_wait_seconds`` (sized for a container cold boot). In lockstep it appends
    progress lines to, and completes / fails, the v1 ``registry`` operation so the
    ``/workspaces/operations/restart/<id>`` resource can report the same episode. A crash
    of this worker is turned into RECOVERY_FAILED by ``RecoveryWorkerFailureHandler``,
    wired as the thread's ``on_failure`` callback.

    Every RECOVERY_FAILED transition also logs at error level: the recovery
    surface is quiet (Principle 3), so a failed recovery must reach error
    reporting even though the card renders it for the user. The exception is the
    two endings that route over the network -- a step that errored, and a
    readiness wait that timed out -- while this device is confirmed offline or on
    a network that blocks SSH: those log at warning instead, since the state is
    still RECOVERY_FAILED but the failure was doomed by something no error report
    can act on (see :func:`_report_recovery_step_failure`). The endings that
    describe discovery losing a coordinate keep their error level, network or
    no: nothing about the device explains them. That is also why the
    readiness wait is given a full cold-boot budget: below it, a recovery that was
    merely slow reports itself as a failure, to the user and to error reporting
    alike. A shutdown that truncates the wait is the one ending that yields no
    verdict at all -- it observed nothing, so it claims nothing.

    ``HostRecoveryKind.START`` is what the dispatches that fire with no knowledge
    of the host's state ask for (the API's ``start_only``): the unattended one on
    the tracker's STUCK edge, and the stopped-machine click-through. The sequence
    must then never bounce a live container, and ``mngr start`` alone guarantees
    that -- it checks ground truth at commit time, no-ops on a running host, and
    cold-boots a stopped one. Only ``HostRecoveryKind.RESTART``, from the
    "Restart workspace" click on the recovery card, runs the stop step, since it
    may target a running-but-wedged container that only a bounce fixes.
    """
    registry.append_log(workspace_agent_id, "Starting host recovery.")
    services_agent_id = backend_resolver.get_system_services_agent_id(workspace_agent_id)
    if services_agent_id is None:
        message = "Could not locate the system-services agent for this workspace."
        logger.error("Host recovery of {} failed: {}", workspace_agent_id, message)
        _record_recovery_failure(
            tracker, registry, workspace_agent_id, message, RecoveryFailureCause.WORKSPACE_NOT_FOUND
        )
        return

    # Read before the stop step, so both commands address the same machine. The
    # post-recovery read further down is a separate question (where the machine
    # ended up) and deliberately takes its own, later snapshot. The step-failure
    # diagnostics share this read, so they describe the pin the commands were given.
    pinned_instance = backend_resolver.find_sole_agent_instance(services_agent_id)
    is_pinned_from_live_snapshot = services_agent_id in backend_resolver.list_known_agent_ids()
    services_agent_address = agent_address_for_instance(services_agent_id, pinned_instance)

    env = dict(os.environ)
    env["MNGR_HOST_DIR"] = str(mngr_host_dir)

    match kind:
        case HostRecoveryKind.START:
            logger.info("Start-only recovery for {}: skipping the stop step", workspace_agent_id)
            registry.append_log(workspace_agent_id, "Start-only recovery; skipping the stop step.")
        case HostRecoveryKind.RESTART:
            registry.append_log(workspace_agent_id, "Stopping the system-services agent.")
            try:
                run_mngr_to_completion(
                    concurrency_group,
                    _build_mngr_stop_argv(mngr_binary, services_agent_address),
                    env,
                    timeout_seconds=HOST_STOP_TIMEOUT_SECONDS,
                )
            except MngrCommandError as exc:
                # ``mngr stop --stop-host`` raises HostShutdownNotSupportedError when a provider's
                # ``supports_shutdown_hosts`` is False (e.g. Modal). Matched in mngr's verdict on
                # mngr's exported HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE constant (one shared source of
                # truth) rather than a duplicated literal.
                if HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE in str(exc):
                    # Provider can't stop a host in place (e.g. Modal). Expected, not a
                    # failure: the start step below brings it up on its own (reconnect-if-alive,
                    # else recreate-from-snapshot), so skip the stop and proceed.
                    logger.info(
                        "Stop step of host recovery for {} skipped: provider does not support host shutdown; "
                        "recovery proceeds via start alone",
                        workspace_agent_id,
                    )
                    registry.append_log(
                        workspace_agent_id, "Provider does not support stopping the host; skipping stop step."
                    )
                else:
                    _log_recovery_step_failure_context(
                        "Stop",
                        workspace_agent_id,
                        pinned_instance,
                        is_pinned_from_live_snapshot,
                        backend_resolver,
                        mngr_host_dir,
                    )
                    _report_recovery_step_failure(
                        "Stop",
                        exc,
                        workspace_agent_id=workspace_agent_id,
                        tracker=tracker,
                        backend_resolver=backend_resolver,
                        registry=registry,
                        connectivity_detector=connectivity_detector,
                    )
                    return
        case _ as unreachable:
            assert_never(unreachable)

    registry.append_log(workspace_agent_id, "Starting the system-services agent.")
    try:
        start_stdout = run_mngr_to_completion(
            concurrency_group,
            _build_mngr_start_argv(mngr_binary, services_agent_address),
            env,
            timeout_seconds=HOST_START_TIMEOUT_SECONDS,
        )
    except MngrCommandError as exc:
        hold_message = workspace_hold_message_in(str(exc))
        if hold_message is not None:
            # An operator holds this machine's stop (a migration, a suspension,
            # a retirement):
            # not a failure of the machine or of this device, and nothing a retry
            # here can change -- and not a success either, since nothing started
            # (a DONE operation reads as the machine answering to the recovery
            # page, which would then enter the stopped machine). STUCK rather
            # than RECOVERING because the probe loop stands off a RECOVERING
            # agent and this worker was the readiness probe that would have
            # settled it; as STUCK, the loop's first 200 after the operator's
            # start makes it HEALTHY and clears the mark.
            logger.info("Host recovery of {} ended: {}", workspace_agent_id, hold_message)
            registry.append_log(workspace_agent_id, hold_message)
            registry.decline(workspace_agent_id, hold_message)
            tracker.suppress_unattended_recovery(workspace_agent_id)
            tracker.mark_stuck(workspace_agent_id)
            return
        _log_recovery_step_failure_context(
            "Start",
            workspace_agent_id,
            pinned_instance,
            is_pinned_from_live_snapshot,
            backend_resolver,
            mngr_host_dir,
        )
        _report_recovery_step_failure(
            "Start",
            exc,
            workspace_agent_id=workspace_agent_id,
            tracker=tracker,
            backend_resolver=backend_resolver,
            registry=registry,
            connectivity_detector=connectivity_detector,
        )
        return

    # A start that booted no host is the whole reason this reads its output. It
    # is not a failure -- the start is idempotent by design, and a host that was
    # already running needed nothing -- and it means the machine never went down
    # and came back, so the surfaces must stop describing this episode as a
    # restart of it. (It does not mean the start did nothing: an agent whose
    # session had died is relaunched either way. Only the host is in question.)
    if _did_start_boot_a_host(start_stdout) is False:
        logger.info("Start step of host recovery for {} booted nothing; the host was already up", workspace_agent_id)
        registry.append_log(workspace_agent_id, "The workspace was already running; it was not restarted.")
        tracker.record_recovery_started_nothing(workspace_agent_id)

    # Without a plugin route there is no way to probe for recovery, so treat a
    # clean dispatch as success (mirrors the background probe loop being a no-op).
    if mngr_forward_port == 0 or not mngr_forward_preauth_cookie:
        tracker.record_probe_success(workspace_agent_id)
        registry.append_log(workspace_agent_id, "Recovery dispatched.")
        registry.complete(workspace_agent_id)
        return

    # Workspace origins are keyed by the workspace id (the services agent's
    # id), so the probe needs no coordinate lookup -- but a workspace that
    # discovery no longer knows at all has no instance the plugin could route
    # its origin to, so fail the recovery fast rather than spin through the
    # whole cold-boot wait.
    display_info = backend_resolver.get_agent_display_info(workspace_agent_id)
    if display_info is None:
        message = "The workspace is unknown to discovery after the start, so its recovery cannot be confirmed."
        logger.error("Host recovery of {} failed: {}", workspace_agent_id, message)
        _record_recovery_failure(tracker, registry, workspace_agent_id, message, RecoveryFailureCause.LOST_AFTER_START)
        return

    tracker.mark_awaiting_readiness(workspace_agent_id)
    registry.append_log(workspace_agent_id, "Waiting for the system interface to respond.")
    readiness = _await_system_interface_ready(
        workspace_agent_id,
        tracker,
        mngr_forward_port,
        mngr_forward_preauth_cookie,
        # The proxy runs under the same host dir as the start's mngr calls.
        local_ca_cert_path(mngr_host_dir),
        startup_wait_seconds,
        concurrency_group,
    )
    outcome = readiness.outcome
    if outcome is RecoveryReadinessOutcome.READY:
        tracker.record_probe_success(workspace_agent_id)
        registry.append_log(workspace_agent_id, "The system interface is responding again.")
        registry.complete(workspace_agent_id)
    elif outcome is RecoveryReadinessOutcome.ABANDONED:
        # The app is quitting mid-recovery. Nothing is left to report to: both the
        # tracker and the operation registry are per-process and die with it, and
        # no window is up to render a verdict. Reporting a failure here would be a
        # claim about the workspace we never actually observed, so this stays an
        # info line -- there is no persistent condition for it to hide.
        logger.info("Host recovery of {} was cut short by shutdown before the interface answered", workspace_agent_id)
    else:
        message = (
            f"The system interface did not respond within {int(startup_wait_seconds)}s of the host recovery "
            f"(last probe: {readiness.last_probe_summary})."
        )
        # Warning while this device is confirmed offline or on a network that
        # blocks SSH, for the reason :func:`_report_recovery_step_failure` gives
        # for the steps: every poll of the wait was routed over the same network
        # the commands were, so there is nothing here an error report could act
        # on. This is the longer of the two windows the network can die in --
        # the wait is given a full cold-boot budget -- and so the likelier
        # place a recovery already in flight when the wifi dropped ends up.
        is_blocked_by_device = (
            _measure_environment_block_for_failed_recovery(connectivity_detector, backend_resolver, workspace_agent_id)
            is not EnvironmentBlock.NONE
        )
        logger.log(
            "WARNING" if is_blocked_by_device else "ERROR",
            "Host recovery of {} failed: {}",
            workspace_agent_id,
            message,
        )
        _record_recovery_failure(
            tracker, registry, workspace_agent_id, message, RecoveryFailureCause.NOT_ANSWERING_AFTER_START
        )


def provider_error_reason(error: DiscoveryError, provider_name: str) -> str:
    """A provider's discovery error reduced to the reason a user can read.

    Discovery records an error's ``__cause__`` when it has one, so a provider
    that raised ``ProviderUnavailableError`` without a ``from`` clause surfaces
    mngr's whole generic wrapper (naming the provider and trailing an internal
    marker sentence) where its neighbours surface a bare reason.
    """
    return parse_provider_unavailable_reason(error.message, provider_name) or error.message


class ProviderOutageAccount(FrozenModel):
    """A provider's own account of why it cannot be reached."""

    reason: str = Field(description="The provider's own error message")
    remediation: str | None = Field(
        default=None, description="The concise next step the provider named for the error, when it named one"
    )


def _provider_outage_for_workspace(
    provider_errors: Mapping[ProviderInstanceName, DiscoveryError],
    provider_name: str | None,
    is_classification_trustworthy: bool,
) -> ProviderOutageAccount | None:
    """Map this workspace's provider outage (if any) from the discovery snapshot.

    ``get_provider_errors()`` keys per-provider discovery errors by provider
    name, so attribution to *this* workspace's provider is exact. Returns None in
    the brief pre-discovery window where the provider is unknown
    (``provider_name is None``), and None when this workspace's provider has no
    surfaced error. Otherwise returns the provider's own error message.

    The error is freshness-gated like every other verdict read off the resolver.
    It is a property of one snapshot -- ``get_provider_errors()`` holds whatever
    that provider's *last* poll reported until its next one lands -- so an error
    from a poll that predates the outage onset describes a previous episode, not
    this one, and would explain a new outage with a backend that has since
    recovered. ``is_classification_trustworthy`` is
    :func:`is_recovery_classification_trustworthy` for this workspace, so the
    provider error and the host state answer to the same rule. This costs up to
    one provider poll interval before an outage that discovery saw *before* the
    machine's own health failed can be named; the in-band reason
    (:func:`_in_band_provider_outage_reason`) is not gated, because a command
    mngr rejected at the provider is a live observation with no snapshot behind
    it.

    That message is read by a user -- the recovery card shows it under its own
    "Can't connect to <provider>" heading -- and which shape it arrives in turns
    on something the provider decided: discovery records the error's ``__cause__``
    when there is one, so a provider that raised ``ProviderUnavailableError``
    without a ``from`` clause surfaces the whole generic message instead of the
    bare reason its neighbours surface. The reason is recovered from that shape
    here so the two read alike, rather than repeating the provider's name back at
    the heading and trailing mngr's internal marker sentence.

    A poll that ran past its timeout is not such an error. It says some leg of
    the poll was slow, not that the provider could not be reached -- for
    imbue_cloud the slow leg is typically one leased host's SSH listing on a
    machine too loaded to answer -- so it names nobody.
    """
    if provider_name is None or not is_classification_trustworthy:
        return None
    for name, error in provider_errors.items():
        if str(name) == provider_name and error.type_name != PROVIDER_DISCOVERY_TIMEOUT_ERROR_TYPE_NAME:
            return ProviderOutageAccount(
                reason=provider_error_reason(error, provider_name),
                remediation=error.remediation,
            )
    return None


def _recorded_backend_outage_reason(
    backend_resolver: BackendResolverInterface,
    tracker: SystemInterfaceHealthTracker | None,
    agent_id: AgentId,
    provider_name: str | None,
) -> str | None:
    """The backend outage a command hit, until discovery has re-polled that backend.

    A stop/start ``mngr`` rejected at the provider is recorded on the tracker
    (see :func:`_report_recovery_step_failure`), and this is what reads it back.
    It is the only account of an outage available before the provider's next
    poll, which is exactly the window in which the recovery surfaces are raised
    -- Imbue Studio starts a machine the moment it wedges, so the rejection lands
    within seconds of the outage while the poll can be half a minute away.

    Its authority ends at the next poll that runs to completion. Whatever that
    poll reports supersedes it: still down, and the resolver's own error takes
    over (saying the same thing); back up, and there is nothing left to say, so
    a machine that stays wedged for reasons of its own stops being blamed on a
    backend that is now answering. A poll that only timed out is neither, so it
    neither retires the record nor revives one a completed poll already retired.

    The record is not freshness-gated the way the resolver's error is: it was
    observed rather than remembered from a snapshot, and it is dropped with the
    tracker's record when the machine answers, so it can only ever describe the
    episode in progress. It answers only for the provider it was observed at,
    which is what keeps the reason and the "Can't connect to ..." heading above
    it talking about the same backend.
    """
    if tracker is None or provider_name is None:
        return None
    outage = tracker.get_backend_outage(agent_id)
    if outage is None or outage.provider_name != provider_name:
        return None
    if isinstance(backend_resolver, MngrCliBackendResolver):
        polled_at = backend_resolver.get_last_completed_poll_at_for_provider(ProviderInstanceName(provider_name))
        if polled_at is not None and polled_at > outage.observed_at:
            return None
    return outage.reason


def _passive_provider_outage(
    backend_resolver: BackendResolverInterface,
    tracker: SystemInterfaceHealthTracker | None,
    agent_id: AgentId,
    provider_name: str | None,
    is_classification_trustworthy: bool,
) -> ProviderOutageAccount | None:
    """This workspace's backend outage, from the evidence already in hand, or None.

    The one place the two passive accounts of the same backend are ranked, so the
    card, the band and the probe cannot rank them differently -- which is what
    :func:`read_backend_unreachable_verdict` exists to guarantee. A backend a
    command has already been rejected at (:func:`_recorded_backend_outage_reason`)
    outranks the resolver's surfaced error
    (:func:`_provider_outage_for_workspace`): it is the more recent
    observation of the two, and it is readable at all only while it stays that
    way.

    The probe's own exec reason is not ranked here. It is fresher than both --
    observed after this poll's snapshot -- so its single caller prefers it over
    whatever this returns.
    """
    recorded_reason = _recorded_backend_outage_reason(backend_resolver, tracker, agent_id, provider_name)
    if recorded_reason is not None:
        return ProviderOutageAccount(reason=recorded_reason)
    return _provider_outage_for_workspace(
        backend_resolver.get_provider_errors(), provider_name, is_classification_trustworthy
    )


class BackendUnreachableVerdict(FrozenModel):
    """The machine's backend is unreachable, with the provider's own account of why."""

    provider_label: str = Field(
        description="Friendly provider name for the 'Can't connect to ...' headline; empty when the provider is unnamed"
    )
    reason: str = Field(description="The provider's verbatim error, or the canned access-rejected reason")
    remediation: str | None = Field(
        default=None, description="The concise next step the provider named for its error, when it named one"
    )
    is_access_rejected: bool = Field(
        default=False,
        description="Whether ``reason`` is the canned access-rejected sentence rather than the provider's",
    )


def read_backend_unreachable_verdict(
    agent_id: AgentId,
    *,
    backend_resolver: BackendResolverInterface,
    tracker: SystemInterfaceHealthTracker | None,
) -> BackendUnreachableVerdict | None:
    """Return the backend-unreachable verdict reachable without running a command, or None.

    The recovery card polls, so it needs this verdict at a poll's cost: no
    ``mngr`` round trip is made for it. Two sources answer, and both are already
    in hand -- a surfaced provider error and an UNAUTHENTICATED host state, both
    freshness-gated because both are properties of one snapshot, plus the backend
    outage a recovery already ran into, which the tracker holds.

    That last one is why this does not trail an outage by a provider poll. The
    machine Imbue Studio is asked to recover is one it has just tried to start, and a
    command mngr rejected at the provider names the backend on the spot; only an
    outage no command has run into yet waits for discovery.

    This answers only "is the backend unreachable?". A None means "not by this
    evidence", not "the machine is fine": a wedged but reachable container looks
    identical here, and it is the probe loop, not this read, that settles it.
    """
    display_info = backend_resolver.get_agent_display_info(agent_id)
    provider_name = display_info.provider_name if display_info is not None else None
    host_state_enum = read_host_state(backend_resolver, display_info) if display_info is not None else None
    # One trust reading for both passive sources, so the provider error and the
    # host state cannot disagree about whether this workspace's provider has been
    # re-observed since the outage began.
    classification_is_trustworthy = is_recovery_classification_trustworthy(backend_resolver, tracker, agent_id)
    provider_outage = _passive_provider_outage(
        backend_resolver, tracker, agent_id, provider_name, classification_is_trustworthy
    )
    remediation: str | None = None
    if provider_outage is not None:
        reason = provider_outage.reason
        remediation = provider_outage.remediation
        is_access_rejected = False
    elif classification_is_trustworthy and host_state_enum is HostState.UNAUTHENTICATED:
        # Discovery carries only the host state (``DiscoveredHost`` has no
        # failure_reason), so there is no verbatim error to show here -- the
        # canned text covers the class of causes instead.
        reason = HOST_ACCESS_REJECTED_REASON
        is_access_rejected = True
    else:
        return None
    return BackendUnreachableVerdict(
        provider_label=friendly_provider_label(provider_name),
        reason=reason,
        remediation=remediation,
        is_access_rejected=is_access_rejected,
    )


# The classified causes that mean the failure is on this device, not the
# workspace: a tunnel this machine could not build, and the forward's own
# connection pool running out. Both are raised without the backend ever being
# dialed, so neither says anything about whether the workspace is answering --
# and both are fixed by restarting the app, never by restarting the machine.
_DEVICE_SIDE_FAILURE_REASONS: Final[frozenset[SystemInterfaceBackendFailureReason]] = frozenset(
    {
        SystemInterfaceBackendFailureReason.TUNNEL_SETUP_FAILED,
        SystemInterfaceBackendFailureReason.POOL_EXHAUSTED,
    }
)


class DeviceCannotConnectVerdict(FrozenModel):
    """This device cannot reach the workspace, whatever the workspace is doing."""

    detail: str = Field(description="The forward's verbatim error text, empty when it quoted none")


def read_device_cannot_connect_verdict(
    agent_id: AgentId,
    *,
    tracker: SystemInterfaceHealthTracker | None,
) -> DeviceCannotConnectVerdict | None:
    """Return the this-device-cannot-connect verdict, or None when the evidence does not say so.

    Read off the cause the forward classified for this episode (see
    ``SystemInterfaceHealthTracker.record_connection_failure``). Only the two
    causes raised before the backend is ever dialed qualify; a failure that
    reached the network leaves the workspace implicated and is not this.

    Like the backend-unreachable verdict, this outranks whatever the recovery
    episode concluded, because it explains it: a machine this device cannot
    reach goes STUCK and gets a start dispatched at it whether or not anything
    is wrong with it, and that start is what produces the RECOVERY_FAILED the
    surfaces would otherwise report. It clears the moment a probe succeeds,
    which drops the tracker's record for the episode along with it.

    Pool exhaustion and a broken tunnel are not separated for the user: both are
    fixed by restarting the app and by nothing else the user can do, so a second
    card would be a distinction without an action. The recorded cause keeps them
    apart in the log and in Sentry, where the difference is measurable.
    """
    if tracker is None:
        return None
    observation = tracker.get_connection_failure(agent_id)
    if observation is None or observation.reason not in _DEVICE_SIDE_FAILURE_REASONS:
        return None
    return DeviceCannotConnectVerdict(detail=observation.detail or "")


def read_host_state(backend_resolver: BackendResolverInterface, display_info: AgentDisplayInfo) -> HostState | None:
    """The lifecycle state of the host an agent's display info names, or None if unknown.

    Resolvers without discovery report a "localhost" placeholder for
    ``host_id`` that is not a parseable ``HostId``; they carry no host state
    anyway, so that reads as unknown rather than raising.
    """
    try:
        host_id = HostId(display_info.host_id)
    except ValueError:
        return None
    return backend_resolver.get_host_state(host_id)
