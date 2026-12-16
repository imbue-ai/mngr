"""Unit tests for the Imbue Studio wrapper around the ``mngr forward`` plugin.

Subprocess spawning (real ``mngr forward`` children) is exercised by the
acceptance / e2e tests, not here. This file constructs the
``EnvelopeStreamConsumer`` directly, attaches a fake process duck-typing
``subprocess.Popen``, and feeds canned envelope JSONL strings to its
internal envelope-line dispatcher to assert dispatching, callback firing,
and lifecycle gating.
"""

import io
import json
import subprocess
import threading
import time
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import cast

import click
import pytest
from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.event_envelope import EventId
from imbue.imbue_common.event_envelope import EventSource
from imbue.imbue_common.event_envelope import IsoTimestamp
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.forward_cli import EnvelopeStreamConsumer
from imbue.minds.desktop_client.forward_cli import ForwardSubprocessConfig
from imbue.minds.desktop_client.forward_cli import _ForwardStderrCollapser
from imbue.minds.desktop_client.forward_cli import _build_forward_command
from imbue.minds.desktop_client.forward_cli import _redact_secrets
from imbue.minds.desktop_client.forward_cli import _scrub_stderr_line
from imbue.minds.desktop_client.share_targets import resolve_share_target_labels
from imbue.minds.desktop_client.share_targets import resolve_share_targets
from imbue.minds.desktop_client.system_interface_health import BackendFailureRecorder
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.testing import make_sleep_tracker
from imbue.minds.desktop_client.testing import record_sleep_of
from imbue.minds.primitives import ServiceName
from imbue.mngr.api.discovery_events import AgentDestroyedEvent
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import DiscoveryErrorEvent
from imbue.mngr.api.discovery_events import HostDestroyedEvent
from imbue.mngr.api.discovery_events import HostDiscoveryEvent
from imbue.mngr.api.discovery_events import HostSSHInfoEvent
from imbue.mngr.api.discovery_events import ProviderDiscoverySnapshotEvent
from imbue.mngr.api.discovery_events import make_provider_discovery_snapshot_event
from imbue.mngr.cli.output_helpers import emit_error_event
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_forward.data_types import SystemInterfaceBackendFailureReason
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo

_TIMESTAMP = IsoTimestamp("2026-05-03T00:00:00.000000000+00:00")
_EVENT_SOURCE = EventSource("mngr/discovery")
_HOST_ID_1 = HostId("host-" + "0" * 31 + "1")
_HOST_ID_2 = HostId.generate()
_AGENT_ID_1: AgentId = AgentId("agent-" + "0" * 31 + "1")
_AGENT_ID_2: AgentId = AgentId("agent-" + "0" * 31 + "2")
_SERVICE_WEB: ServiceName = ServiceName("web")
# Wall-clock span bounding a provider's discovery poll. The aggregator uses these
# to refuse clobbering an item whose own incremental event landed mid-span; tests
# here feed no such events, so any fixed span suffices.
_DISCOVERY_STARTED_AT = datetime(2026, 5, 3, 0, 0, 0, tzinfo=timezone.utc)
_DISCOVERY_FINISHED_AT = datetime(2026, 5, 3, 0, 0, 1, tzinfo=timezone.utc)


def _next_event_id(counter: list[int]) -> EventId:
    counter[0] += 1
    return EventId(f"evt-{counter[0]:032x}")


def _make_agent(agent_id: AgentId, host_id: HostId = _HOST_ID_1) -> DiscoveredAgent:
    return DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName(f"agent-name-{agent_id[-4:]}"),
        provider_name=ProviderInstanceName("local"),
        certified_data={"labels": {}},
    )


def _make_primary_agent(agent_id: AgentId, host_id: HostId, provider_name: str) -> DiscoveredAgent:
    """An Imbue Studio primary machine agent (the labelled system-services agent) on the named provider instance."""
    return DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("system-services"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={"labels": {"is_primary": "true"}},
    )


def _make_host(host_id: HostId, state: HostState) -> DiscoveredHost:
    return DiscoveredHost(
        host_id=host_id,
        host_name=HostName(f"host-name-{host_id[-4:]}"),
        provider_name=ProviderInstanceName("local"),
        host_state=state,
    )


def _provider_snapshot(
    agents: tuple[DiscoveredAgent, ...],
    hosts: tuple[DiscoveredHost, ...] = (),
    provider_name: str = "local",
    error: DiscoveryError | None = None,
    discovery_finished_at: datetime = _DISCOVERY_FINISHED_AT,
    unknown_host_ids: tuple[HostId, ...] = (),
) -> ProviderDiscoverySnapshotEvent:
    """Build a per-provider discovery snapshot for the ``local`` provider by default."""
    return make_provider_discovery_snapshot_event(
        provider_name=ProviderInstanceName(provider_name),
        agents=agents,
        hosts=hosts,
        discovery_started_at=_DISCOVERY_STARTED_AT,
        discovery_finished_at=discovery_finished_at,
        error=error,
        unknown_host_ids=unknown_host_ids,
    )


def _provider_error_event(provider_name: str, message: str) -> DiscoveryErrorEvent:
    """A whole-provider discovery error (the provider itself is the source), as an errored poll emits."""
    return DiscoveryErrorEvent(
        timestamp=_TIMESTAMP,
        event_id=EventId(f"evt-error-{provider_name}"),
        source=_EVENT_SOURCE,
        error_type="ProviderError",
        error_message=message,
        source_name=provider_name,
        provider_name=provider_name,
    )


def _replay_consumer() -> EnvelopeStreamConsumer:
    """A consumer started after the canned snapshot times, so those snapshots read as replay."""
    return EnvelopeStreamConsumer(
        resolver=MngrCliBackendResolver(), started_at=_DISCOVERY_FINISHED_AT + timedelta(hours=1)
    )


def _stale_error(
    message: str = "Docker state container is stopped",
    provider_name: str = "local",
    traceback_text: str | None = None,
) -> DiscoveryError:
    """The kind of already-outdated provider error a pre-start snapshot carries."""
    return DiscoveryError(
        type_name="ProviderUnavailableError",
        message=message,
        provider_name=ProviderInstanceName(provider_name),
        traceback_text=traceback_text,
    )


def _dispatch_replayed_snapshot(
    consumer: EnvelopeStreamConsumer,
    error: DiscoveryError,
    cycle: int,
    provider_name: str = "local",
    agents: tuple[DiscoveredAgent, ...] = (),
) -> None:
    """Feed the consumer one errored snapshot from the pre-start backlog, ``cycle`` seconds into it."""
    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                agents,
                provider_name=provider_name,
                error=error,
                discovery_finished_at=_DISCOVERY_FINISHED_AT + timedelta(seconds=cycle),
            )
        ),
    )


def _dispatch_replayed_clean_snapshot(
    consumer: EnvelopeStreamConsumer, cycle: int, provider_name: str = "local"
) -> None:
    """Feed the consumer one error-free snapshot from the pre-start backlog, ``cycle`` seconds into it."""
    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                (),
                provider_name=provider_name,
                discovery_finished_at=_DISCOVERY_FINISHED_AT + timedelta(seconds=cycle),
            )
        ),
    )


def _dispatch_live_snapshot(
    consumer: EnvelopeStreamConsumer,
    provider_name: str = "local",
    agents: tuple[DiscoveredAgent, ...] = (),
    error: DiscoveryError | None = None,
) -> None:
    """Feed the consumer a snapshot from after it started, ending that provider's replay.

    Clean by default; pass ``error`` for the still-wedged case, whose error is
    current truth rather than gap truth and so registers normally.
    """
    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                agents,
                provider_name=provider_name,
                error=error,
                discovery_finished_at=consumer.started_at + timedelta(seconds=30),
            )
        ),
    )


def _serialize(event_obj: Any) -> str:
    return json.dumps(event_obj.model_dump(mode="json"))


def _observe_envelope(payload_obj: Any) -> str:
    """Wrap an event in an observe-stream envelope (matches the plugin's format)."""
    return json.dumps({"stream": "observe", "payload": json.loads(_serialize(payload_obj))})


def _event_envelope(agent_id: AgentId, payload: dict[str, Any]) -> str:
    return json.dumps({"stream": "event", "agent_id": str(agent_id), "payload": payload})


def _forward_envelope(payload: dict[str, Any], agent_id: AgentId | None = None) -> str:
    envelope: dict[str, Any] = {"stream": "forward", "payload": payload}
    if agent_id is not None:
        envelope["agent_id"] = str(agent_id)
    return json.dumps(envelope)


def _dispatch(consumer: EnvelopeStreamConsumer, line: str) -> None:
    """Test entry point that drives the consumer's internal envelope dispatcher.

    The consumer's reader threads call this same private hook for each line
    of the spawned subprocess's stdout. Tests bypass the subprocess and call
    it directly so behaviour can be asserted on canned envelope strings.
    """
    consumer._handle_envelope_line(line)


class _FakeProcess:
    """Duck-typed ``subprocess.Popen`` stand-in used for lifecycle tests.

    ``EnvelopeStreamConsumer`` only ever calls ``poll()``, ``terminate()``,
    ``kill()``, ``wait()`` and reads ``pid`` / ``stdout`` / ``stderr`` on
    its private ``_process`` attr; we expose just those.
    """

    def __init__(self, pid: int = 12345, stderr: bytes | None = None) -> None:
        self.pid = pid
        self.stdout: io.BytesIO | None = None
        self.stderr = io.BytesIO(stderr) if stderr is not None else None
        self.returncode: int | None = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_event = threading.Event()
        self.wait_event.set()

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_event.wait(timeout=timeout)
        return self.returncode if self.returncode is not None else 0


def _attach_fake(consumer: EnvelopeStreamConsumer, fake: _FakeProcess) -> None:
    """Attach a duck-typed fake to the consumer.

    ``EnvelopeStreamConsumer.attach`` accepts ``subprocess.Popen[bytes]``;
    the cast here is the localised type-system escape needed because the
    fake only implements the subset of the Popen surface the consumer
    actually uses.
    """
    consumer.attach(cast(subprocess.Popen[bytes], fake))


# Anchor test consumers before the canned snapshot timestamps above, so the
# canned snapshots read as live observations (not a pre-start replay whose
# provider errors are dropped).
_CONSUMER_STARTED_AT = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def consumer() -> EnvelopeStreamConsumer:
    resolver = MngrCliBackendResolver()
    return EnvelopeStreamConsumer(resolver=resolver, started_at=_CONSUMER_STARTED_AT)


def test_invalid_json_envelope_is_skipped(consumer: EnvelopeStreamConsumer) -> None:
    # Should not raise; a warning is logged.
    _dispatch(consumer, "not json at all")
    _dispatch(consumer, "")
    _dispatch(consumer, "   \n")


def test_unknown_stream_value_is_ignored(consumer: EnvelopeStreamConsumer) -> None:
    _dispatch(consumer, json.dumps({"stream": "bogus", "payload": {"foo": 1}}))
    assert consumer.resolver.list_known_agent_ids() == ()


def test_envelope_with_non_dict_payload_is_ignored(consumer: EnvelopeStreamConsumer) -> None:
    _dispatch(consumer, json.dumps({"stream": "observe", "payload": "not-a-dict"}))
    assert consumer.resolver.list_known_agent_ids() == ()


def test_provider_snapshot_populates_resolver_and_fires_discovered_callbacks(
    consumer: EnvelopeStreamConsumer,
) -> None:
    discovered: list[tuple[AgentId, RemoteSSHInfo | None, str]] = []
    consumer.add_on_agent_discovered_callback(lambda aid, ssh, prov: discovered.append((aid, ssh, prov)))

    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1), _make_agent(_AGENT_ID_2)))))

    known = set(consumer.resolver.list_known_agent_ids())
    assert known == {_AGENT_ID_1, _AGENT_ID_2}
    assert {entry[0] for entry in discovered} == {_AGENT_ID_1, _AGENT_ID_2}
    # No SSH info has been emitted yet, so all agents look local from the
    # snapshot's perspective.
    assert all(entry[1] is None for entry in discovered)
    # Provider name passthrough.
    assert all(entry[2] == "local" for entry in discovered)


@pytest.mark.witnesses("machine-size.recorded-size-shown")
def test_provider_snapshot_carries_each_hosts_recorded_size_into_the_resolver(
    consumer: EnvelopeStreamConsumer,
) -> None:
    sized_host = DiscoveredHost(
        host_id=_HOST_ID_1,
        host_name=HostName("sized"),
        provider_name=ProviderInstanceName("docker"),
        host_state=HostState.RUNNING,
        size=DiscoveredHostSize(cpu_count=4, memory_gb=8.0, disk_gb=None),
    )
    unsized_host = _make_host(_HOST_ID_2, HostState.RUNNING)
    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                (_make_agent(_AGENT_ID_1), _make_agent(_AGENT_ID_2, _HOST_ID_2)), hosts=(sized_host, unsized_host)
            )
        ),
    )

    resolver = consumer.resolver
    assert resolver.get_host_size(_HOST_ID_1) == DiscoveredHostSize(cpu_count=4, memory_gb=8.0, disk_gb=None)
    assert resolver.get_host_size(_HOST_ID_2) is None


def test_provider_snapshot_freshness_uses_discovery_finished_at(consumer: EnvelopeStreamConsumer) -> None:
    """Snapshot freshness reflects the provider's poll-completion time, not receive time.

    The recovery redirect compares the snapshot timestamp against a locally-recorded
    outage onset, so it must be *when discovery finished observing the provider*
    (``discovery_finished_at``), not when this consumer happened to read the line.
    """
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))

    last_event_at, last_snapshot_at = consumer.resolver.get_freshness_timestamps()
    assert last_snapshot_at == _DISCOVERY_FINISHED_AT
    assert last_event_at == _DISCOVERY_FINISHED_AT


def test_provider_snapshot_freshness_is_tracked_per_provider(consumer: EnvelopeStreamConsumer) -> None:
    """Each provider's snapshot updates only its own last-snapshot time."""
    early = datetime(2026, 5, 3, 0, 0, 0, tzinfo=timezone.utc)
    late = datetime(2026, 5, 3, 0, 5, 0, tzinfo=timezone.utc)
    docker_snapshot = make_provider_discovery_snapshot_event(
        provider_name=ProviderInstanceName("docker"),
        agents=(),
        hosts=(),
        discovery_started_at=early,
        discovery_finished_at=early,
    )
    modal_snapshot = make_provider_discovery_snapshot_event(
        provider_name=ProviderInstanceName("modal"),
        agents=(),
        hosts=(),
        discovery_started_at=late,
        discovery_finished_at=late,
    )
    _dispatch(consumer, _observe_envelope(docker_snapshot))
    _dispatch(consumer, _observe_envelope(modal_snapshot))

    resolver = consumer.resolver
    assert resolver.get_last_snapshot_at_for_provider(ProviderInstanceName("docker")) == early
    assert resolver.get_last_snapshot_at_for_provider(ProviderInstanceName("modal")) == late
    # The aggregate is the max across providers.
    _, aggregate = resolver.get_freshness_timestamps()
    assert aggregate == late


def test_subsequent_snapshot_fires_destroyed_for_dropped_agents(
    consumer: EnvelopeStreamConsumer,
) -> None:
    destroyed: list[AgentId] = []
    consumer.add_on_agent_destroyed_callback(lambda aid: destroyed.append(aid))

    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1), _make_agent(_AGENT_ID_2)))))
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))

    assert destroyed == [_AGENT_ID_2]
    assert set(consumer.resolver.list_known_agent_ids()) == {_AGENT_ID_1}


def test_snapshot_retains_agent_whose_provider_errored_then_drops_on_clean(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """An agent omitted because its provider errored is retained (and surfaced stale); a clean snapshot drops it."""
    destroyed: list[AgentId] = []
    consumer.add_on_agent_destroyed_callback(lambda aid: destroyed.append(aid))

    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1), _make_agent(_AGENT_ID_2)))))

    # Snapshot omits agent 2 but its provider 'local' errored: agent 2 is
    # retained in the resolver (no destroyed callback) and the error is
    # surfaced so the workspace list can render it stale.
    errored = _provider_snapshot(
        (_make_agent(_AGENT_ID_1),),
        error=DiscoveryError(
            type_name="RuntimeError",
            message="discovery failed",
            provider_name=ProviderInstanceName("local"),
        ),
    )
    _dispatch(consumer, _observe_envelope(errored))
    assert destroyed == []
    assert set(consumer.resolver.list_known_agent_ids()) == {_AGENT_ID_1, _AGENT_ID_2}
    assert ProviderInstanceName("local") in consumer.resolver.get_provider_errors()

    # Clean snapshot (no provider error) still omits agent 2 -> dropped now.
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))
    assert destroyed == [_AGENT_ID_2]
    assert set(consumer.resolver.list_known_agent_ids()) == {_AGENT_ID_1}
    # A clean snapshot clears the prior error for that provider.
    assert ProviderInstanceName("local") not in consumer.resolver.get_provider_errors()


def test_forget_provider_instances_drops_the_aggregated_agents_so_a_later_push_cannot_restore_them() -> None:
    """Forgetting an instance empties the aggregator too; the next event's push must not hand its hosts back."""
    instance = "modal_" + "2" * 32
    consumer = EnvelopeStreamConsumer(resolver=MngrCliBackendResolver())
    agent = _make_primary_agent(_AGENT_ID_1, _HOST_ID_1, instance)
    _dispatch(consumer, _observe_envelope(_provider_snapshot((agent,), provider_name=instance)))
    assert _AGENT_ID_1 in set(consumer.resolver.list_known_agent_ids())

    consumer.forget_provider_instances({instance})
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_2),))))

    assert _AGENT_ID_1 not in set(consumer.resolver.list_known_agent_ids())
    assert _AGENT_ID_2 in set(consumer.resolver.list_known_agent_ids())


def test_discovery_for_a_provider_this_device_does_not_poll_is_dropped() -> None:
    """A removed connection's snapshot (replayed from the events file, or a poll that raced the removal) is ignored,
    and so is a suppressed default's (the bare ``modal`` block pinned ``is_enabled = false``).

    The replay window keeps an unpolled provider's last snapshot forever, so
    without this its machines come back on every start as running, local rows.
    A managed instance that still has a block, and every backend default this
    device polls (``local``, the slice backend), pass through unchanged.
    """
    gone_instance = "aws_" + "0" * 32
    kept_instance = "modal_" + "1" * 32
    polled = {kept_instance, "local", "imbue_cloud_slice"}
    consumer = EnvelopeStreamConsumer(
        resolver=MngrCliBackendResolver(),
        started_at=_DISCOVERY_FINISHED_AT + timedelta(hours=1),
        is_provider_polled_here=lambda name: name in polled,
    )
    gone_agent = _make_primary_agent(_AGENT_ID_1, _HOST_ID_1, gone_instance)
    kept_agent = _make_primary_agent(_AGENT_ID_2, _HOST_ID_2, kept_instance)
    suppressed_default_agent = _make_primary_agent(AgentId.generate(), HostId.generate(), "modal")

    _dispatch(consumer, _observe_envelope(_provider_snapshot((gone_agent,), provider_name=gone_instance)))
    _dispatch(consumer, _observe_envelope(_provider_snapshot((kept_agent,), provider_name=kept_instance)))
    _dispatch(consumer, _observe_envelope(_provider_snapshot((suppressed_default_agent,), provider_name="modal")))
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(AgentId.generate()),))))
    # A backend's own default instance shares the account prefix but is mngr's, not the materializer's.
    slice_agent = _make_primary_agent(AgentId.generate(), HostId.generate(), "imbue_cloud_slice")
    _dispatch(consumer, _observe_envelope(_provider_snapshot((slice_agent,), provider_name="imbue_cloud_slice")))
    # The removed connection's errored polls are in the replay window too; only the kept instance's error is news.
    with capture_loguru(level="WARNING") as log_output:
        for instance in (gone_instance, kept_instance):
            _dispatch(consumer, _observe_envelope(_provider_error_event(instance, "credentials were revoked")))

    known = set(consumer.resolver.list_known_agent_ids())
    assert _AGENT_ID_1 not in known
    assert suppressed_default_agent.agent_id not in known
    assert _AGENT_ID_2 in known
    assert slice_agent.agent_id in known
    assert len(known) == 3
    provider_names = {p.provider_name for p in consumer.resolver.list_providers()}
    assert ProviderInstanceName(gone_instance) not in provider_names
    assert ProviderInstanceName("modal") not in provider_names
    error_lines = [line for line in log_output.getvalue().splitlines() if "Discovery error from" in line]
    assert len(error_lines) == 1
    assert kept_instance in error_lines[0]
    assert gone_instance not in log_output.getvalue()


def test_pre_start_snapshot_error_is_dropped_but_topology_merges() -> None:
    """An errored snapshot from before the consumer started registers no provider error.

    On startup the events-file replay delivers the pre-start backlog, whose last
    per-provider snapshot often carries a manufactured unavailability error: the
    detached discovery producer keeps polling while Imbue Studio is closed, and the
    quit flow deliberately stops the docker state container, so every gap poll
    errors with "state container is stopped". That error describes the gap, not
    the present (Imbue Studio restarts the state container before discovery consumes),
    so it must not surface as a current provider error -- while the same
    snapshot's topology still merges (last-good retention). A snapshot taken
    after the consumer started registers its error normally.
    """
    consumer = _replay_consumer()
    stale_error = _stale_error("Docker state container is stopped; host records are unreachable")
    _dispatch(
        consumer,
        _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),), error=stale_error)),
    )
    # Topology merged; the pre-start error did not register.
    assert set(consumer.resolver.list_known_agent_ids()) == {_AGENT_ID_1}
    assert consumer.resolver.get_provider_errors() == {}

    # A fresh (post-start) errored snapshot registers normally.
    fresh = _provider_snapshot(
        (_make_agent(_AGENT_ID_1),),
        error=stale_error,
        discovery_finished_at=consumer.started_at + timedelta(seconds=30),
    )
    _dispatch(consumer, _observe_envelope(fresh))
    assert ProviderInstanceName("local") in consumer.resolver.get_provider_errors()


def test_pre_start_snapshot_with_a_dropped_error_records_no_provider_freshness() -> None:
    """Dropping a pre-start error must also withhold that snapshot's freshness.

    Regression: the drop cleared the error but still recorded ``last_snapshot_at``, so
    a provider that had been failing for the whole gap read as healthy-with-zero-hosts.
    Consumers treat a recorded time plus no error as proof discovery reported the
    provider, which turned "we do not know yet" into a positive "unreachable" verdict
    for every workspace on it. A pre-start snapshot that was CLEAN is a real
    observation and still records freshness.
    """
    consumer = _replay_consumer()
    provider_name = ProviderInstanceName("local")

    # Pre-start + errored -> error dropped AND freshness withheld.
    _dispatch_replayed_snapshot(
        consumer, _stale_error("provider was wedged all gap"), cycle=0, agents=(_make_agent(_AGENT_ID_1),)
    )
    assert consumer.resolver.get_provider_errors() == {}
    assert consumer.resolver.get_last_snapshot_at_for_provider(provider_name) is None

    # A genuine post-start snapshot does record freshness.
    _dispatch_live_snapshot(consumer, agents=(_make_agent(_AGENT_ID_1),))
    assert consumer.resolver.get_last_snapshot_at_for_provider(provider_name) == consumer.started_at + timedelta(
        seconds=30
    )


def test_clean_pre_start_snapshot_still_records_provider_freshness() -> None:
    """A pre-start snapshot with no error is a real observation, so it keeps its freshness."""
    consumer = _replay_consumer()
    provider_name = ProviderInstanceName("local")
    _dispatch_replayed_clean_snapshot(consumer, cycle=0)
    assert consumer.resolver.get_last_snapshot_at_for_provider(provider_name) == _DISCOVERY_FINISHED_AT


def test_a_host_is_reported_this_session_only_once_a_clean_snapshot_from_after_the_start_lists_it() -> None:
    """A replayed snapshot says what a host was doing when the app last ran, so its state is not this session's
    until a clean snapshot taken after the consumer came up has reported the host's provider."""
    consumer = _replay_consumer()
    agent = _make_primary_agent(_AGENT_ID_1, _HOST_ID_1, "local")
    after_the_start = consumer.started_at + timedelta(seconds=30)

    _dispatch(
        consumer, _observe_envelope(_provider_snapshot((agent,), hosts=(_make_host(_HOST_ID_1, HostState.RUNNING),)))
    )
    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.RUNNING
    assert not consumer.resolver.is_host_reported_this_session(_HOST_ID_1)

    # A poll that failed at the provider leaves the replayed state in place.
    _dispatch(
        consumer,
        _observe_envelope(_provider_snapshot((), error=_stale_error(), discovery_finished_at=after_the_start)),
    )
    assert not consumer.resolver.is_host_reported_this_session(_HOST_ID_1)

    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                (agent,),
                hosts=(_make_host(_HOST_ID_1, HostState.STOPPED),),
                discovery_finished_at=after_the_start + timedelta(seconds=30),
            )
        ),
    )
    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.STOPPED
    assert consumer.resolver.is_host_reported_this_session(_HOST_ID_1)


def test_a_host_the_last_completed_poll_could_not_read_is_reported_unread() -> None:
    """A snapshot's per-host-timeout misses reach the resolver, and the next poll that reads the host clears them."""
    consumer = EnvelopeStreamConsumer(resolver=MngrCliBackendResolver(), started_at=_DISCOVERY_STARTED_AT)
    provider_name = ProviderInstanceName("local")
    agent = _make_agent(_AGENT_ID_1)

    _dispatch(consumer, _observe_envelope(_provider_snapshot((agent,), unknown_host_ids=(_HOST_ID_1,))))
    assert consumer.resolver.is_host_unread_by_last_completed_poll(provider_name, _HOST_ID_1) is True

    _dispatch(
        consumer,
        _observe_envelope(
            _provider_snapshot(
                (agent,),
                hosts=(_make_host(_HOST_ID_1, HostState.RUNNING),),
                discovery_finished_at=_DISCOVERY_FINISHED_AT + timedelta(seconds=30),
            )
        ),
    )
    assert consumer.resolver.is_host_unread_by_last_completed_poll(provider_name, _HOST_ID_1) is False


def test_repeated_pre_start_error_drops_log_one_counted_line_when_replay_ends() -> None:
    """A long backlog of identical pre-start errors logs one counted line, and only once replay ends.

    The events file holds one snapshot per discovery cycle for however long Imbue Studio
    was closed, and a wedged provider repeats the same error on every one of them,
    so a line per drop scales with the downtime.
    """
    consumer = _replay_consumer()
    error = _stale_error()
    agents = (_make_agent(_AGENT_ID_1),)
    with capture_loguru(level="TRACE") as log_output:
        for cycle in range(50):
            _dispatch_replayed_snapshot(consumer, error, cycle, agents=agents)
        # Nothing is logged while the backlog replays -- not even at TRACE.
        assert "pre-start provider error" not in log_output.getvalue()
        # The first live snapshot ends the replay and reports the whole tally.
        _dispatch_live_snapshot(consumer, agents=agents)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 1
    assert "Dropped pre-start provider errors for local" in lines[0]
    assert "50x Docker state container is stopped" in lines[0]
    # The line reports how far the drops reached: the last snapshot dropped, not the first.
    assert str(_DISCOVERY_FINISHED_AT + timedelta(seconds=49)) in lines[0]
    assert str(_DISCOVERY_FINISHED_AT) not in lines[0]
    # The dropped errors stayed dropped, and the live clean snapshot registers none.
    assert consumer.resolver.get_provider_errors() == {}


def test_clean_pre_start_snapshot_does_not_split_a_providers_tally() -> None:
    """Backlog errors interrupted by clean cycles still collapse into one line per distinct error.

    Over a multi-day gap a provider's backlog flaps (network down, briefly up, down
    again), so its errored snapshots come in runs separated by clean ones. Ending
    the tally on any snapshot that drops nothing would re-log the same error once
    per run -- which is what flooded the log with a line per flap.
    """
    consumer = _replay_consumer()
    error = _stale_error("Could not connect to the endpoint URL")
    with capture_loguru(level="TRACE") as log_output:
        for cycle in range(12):
            # Two errored cycles, then a clean one, repeatedly.
            if cycle % 3 == 2:
                _dispatch_replayed_clean_snapshot(consumer, cycle)
            else:
                _dispatch_replayed_snapshot(consumer, error, cycle)
        _dispatch_live_snapshot(consumer)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 1
    assert "8x Could not connect to the endpoint URL" in lines[0]


def test_pre_start_drops_of_one_error_collapse_even_when_their_tracebacks_differ() -> None:
    """Differing captured tracebacks must not split one provider's tally.

    A discovery error carries a captured traceback, which is diagnostic detail rather
    than error identity: the logged line reports only the message, so tallying per
    traceback would emit a run of identical-looking lines -- the very flood the
    collapser exists to prevent.
    """
    consumer = _replay_consumer()
    with capture_loguru(level="INFO") as log_output:
        for cycle in range(6):
            error = _stale_error("Could not connect to the endpoint URL", traceback_text=f"Traceback ... line {cycle}")
            _dispatch_replayed_snapshot(consumer, error, cycle)
        _dispatch_live_snapshot(consumer)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 1
    assert "6x Could not connect to the endpoint URL" in lines[0]


def test_alternating_pre_start_errors_are_tallied_separately() -> None:
    """A backlog alternating two errors logs one counted line per distinct error.

    A wedged provider need not repeat a single error: a discovery that overruns its
    timeout writes a timeout snapshot and then, once the abandoned read resolves, a
    snapshot carrying the underlying failure, so its backlog alternates the two.
    Tallying only the latest error would leave every one of those drops logging in
    full.
    """
    consumer = _replay_consumer()
    with capture_loguru(level="INFO") as log_output:
        for cycle in range(10):
            message = "discovery did not complete within 30s" if cycle % 2 == 0 else "docker daemon unreachable"
            _dispatch_replayed_snapshot(consumer, _stale_error(message), cycle)
        _dispatch_replayed_snapshot(consumer, _stale_error("token expired"), 10)
        # Ends the replay, and with it every open tally.
        _dispatch_live_snapshot(consumer)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    # One line per distinct error, in first-seen order, each carrying its own count.
    assert len(lines) == 3
    assert "5x discovery did not complete within 30s" in lines[0]
    assert "5x docker daemon unreachable" in lines[1]
    assert "1x token expired" in lines[2]
    assert all("Dropped pre-start provider errors for local" in line for line in lines)


def _consumer_that_slept(seconds: float) -> tuple[EnvelopeStreamConsumer, datetime]:
    """A live consumer whose process just slept for ``seconds``; returns it and the wake's wall-clock moment."""
    sleep_tracker, clock = make_sleep_tracker()
    record_sleep_of(sleep_tracker, clock, seconds)
    wake_at = sleep_tracker.get_last_wake_at()
    assert wake_at is not None
    consumer = EnvelopeStreamConsumer(
        resolver=MngrCliBackendResolver(),
        started_at=wake_at - timedelta(hours=1),
        sleep_tracker=sleep_tracker,
    )
    return consumer, wake_at


def _dispatch_snapshot_spanning(
    consumer: EnvelopeStreamConsumer,
    started_at: datetime,
    finished_at: datetime,
    error: DiscoveryError | None,
) -> None:
    _dispatch(
        consumer,
        _observe_envelope(
            make_provider_discovery_snapshot_event(
                provider_name=ProviderInstanceName("local"),
                agents=(_make_agent(_AGENT_ID_1),),
                hosts=(),
                discovery_started_at=started_at,
                discovery_finished_at=finished_at,
                error=error,
            )
        ),
    )


@pytest.mark.witnesses(
    "no-verdict-on-unobserved-time",
    partial="witnesses the provider-unreachable verdict at its ingress only",
)
def test_an_errored_poll_that_straddled_a_sleep_is_not_the_providers_last_word() -> None:
    """The error is dropped and the snapshot advances no freshness, like the pre-start replay.

    The poll opened its socket before the lid closed and read the timeout after
    it opened: what it reports is that this laptop went away, not that the
    provider did. Recording it would let the recovery verdict name the provider
    -- "Can't connect to Imbue Cloud" -- on the strength of a poll that never
    reached it. Its topology still merges, exactly as the pre-start drop's does.
    """
    consumer, wake_at = _consumer_that_slept(900.0)
    provider_name = ProviderInstanceName("local")
    with capture_loguru(level="INFO") as log_output:
        _dispatch_snapshot_spanning(
            consumer,
            started_at=wake_at - timedelta(seconds=901),
            finished_at=wake_at + timedelta(seconds=1),
            error=_stale_error("The read operation timed out"),
        )
    assert consumer.resolver.get_provider_errors() == {}
    assert consumer.resolver.get_last_snapshot_at_for_provider(provider_name) is None
    assert set(consumer.resolver.list_known_agent_ids()) == {_AGENT_ID_1}
    assert "straddled a sleep" in log_output.getvalue()


def test_a_clean_poll_that_straddled_a_sleep_is_kept() -> None:
    """A poll that succeeded completed after the wake, so its answer is real and its freshness counts."""
    consumer, wake_at = _consumer_that_slept(900.0)
    finished_at = wake_at + timedelta(seconds=1)
    _dispatch_snapshot_spanning(
        consumer, started_at=wake_at - timedelta(seconds=901), finished_at=finished_at, error=None
    )
    assert consumer.resolver.get_last_snapshot_at_for_provider(ProviderInstanceName("local")) == finished_at


def test_an_errored_poll_that_finished_before_the_sleep_still_registers() -> None:
    """Only a poll whose own window slept is fenced; one consumed late is evidence all the same."""
    consumer, wake_at = _consumer_that_slept(900.0)
    finished_at = wake_at - timedelta(seconds=905)
    _dispatch_snapshot_spanning(
        consumer,
        started_at=finished_at - timedelta(seconds=2),
        finished_at=finished_at,
        error=_stale_error("provider really was down"),
    )
    assert ProviderInstanceName("local") in consumer.resolver.get_provider_errors()
    assert consumer.resolver.get_last_snapshot_at_for_provider(ProviderInstanceName("local")) == finished_at


def test_a_consumer_with_no_sleep_tracker_fences_nothing() -> None:
    consumer = EnvelopeStreamConsumer(resolver=MngrCliBackendResolver(), started_at=_CONSUMER_STARTED_AT)
    _dispatch_snapshot_spanning(
        consumer,
        started_at=_DISCOVERY_STARTED_AT,
        finished_at=_DISCOVERY_FINISHED_AT,
        error=_stale_error("provider really was down"),
    )
    assert ProviderInstanceName("local") in consumer.resolver.get_provider_errors()


def test_live_errored_snapshot_ends_the_replay_and_registers_its_error() -> None:
    """A still-wedged provider's first fresh cycle ends the replay, and its error counts.

    A provider wedged for the whole downtime is still wedged at startup, so the
    snapshot that ends its backlog replay carries the same error the backlog was
    dropping. That one snapshot both reports what the replay dropped and registers
    as a current provider error.
    """
    consumer = _replay_consumer()
    error = _stale_error()
    with capture_loguru(level="INFO") as log_output:
        for cycle in range(3):
            _dispatch_replayed_snapshot(consumer, error, cycle)
        _dispatch_live_snapshot(consumer, error=error)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 1
    assert "3x Docker state container is stopped" in lines[0]
    assert ProviderInstanceName("local") in consumer.resolver.get_provider_errors()


def test_pre_start_error_drops_are_collapsed_per_provider() -> None:
    """Two providers wedged on the same error each get their own line."""
    consumer = _replay_consumer()
    with capture_loguru(level="INFO") as log_output:
        for cycle in range(4):
            for provider in ("local", "modal"):
                _dispatch_replayed_snapshot(
                    consumer, _stale_error("unreachable", provider), cycle, provider_name=provider
                )
        for provider in ("local", "modal"):
            _dispatch_live_snapshot(consumer, provider_name=provider)
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 2
    assert len([line for line in lines if "for local" in line and "4x unreachable" in line]) == 1
    assert len([line for line in lines if "for modal" in line and "4x unreachable" in line]) == 1


def test_shutdown_reports_a_replay_that_never_ended() -> None:
    """A provider that never delivers a post-start snapshot still reports its drops on terminate.

    Its replay has no natural end -- discovery stayed wedged for the whole session,
    so no fresh snapshot ever arrives -- and the backlog's errors would otherwise
    go unlogged entirely.
    """
    consumer = _replay_consumer()
    with capture_loguru(level="INFO") as log_output:
        for cycle in range(6):
            _dispatch_replayed_snapshot(consumer, _stale_error(), cycle)
        assert "pre-start provider error" not in log_output.getvalue()
        consumer.terminate()
    lines = [line for line in log_output.getvalue().splitlines() if "pre-start provider error" in line]
    assert len(lines) == 1
    assert "6x Docker state container is stopped" in lines[0]


def test_host_ssh_info_refires_discovery_with_ssh_info(consumer: EnvelopeStreamConsumer) -> None:
    counter = [0]
    discovered: list[tuple[AgentId, RemoteSSHInfo | None, str]] = []
    consumer.add_on_agent_discovered_callback(lambda aid, ssh, prov: discovered.append((aid, ssh, prov)))

    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),))))

    ssh_event = HostSSHInfoEvent(
        timestamp=_TIMESTAMP,
        event_id=_next_event_id(counter),
        source=_EVENT_SOURCE,
        host_id=_HOST_ID_1,
        ssh=SSHInfo(
            user="root",
            host="1.2.3.4",
            port=22,
            key_path=Path("/tmp/k"),
            known_hosts_path=Path("/tmp/pins/known_hosts"),
            command="ssh -i /tmp/k -p 22 root@1.2.3.4",
        ),
    )
    _dispatch(consumer, _observe_envelope(ssh_event))

    # First emit (from snapshot) had ssh_info=None; second emit (after
    # HOST_SSH_INFO) has the populated SSH info.
    assert len(discovered) == 2
    assert discovered[0][1] is None
    second = discovered[1][1]
    assert second is not None
    assert second.user == "root"
    assert second.host == "1.2.3.4"
    assert second.known_hosts_path == Path("/tmp/pins/known_hosts")


def test_agent_destroyed_clears_resolver_services_and_fires_callback(
    consumer: EnvelopeStreamConsumer,
) -> None:
    counter = [0]
    destroyed: list[AgentId] = []
    consumer.add_on_agent_destroyed_callback(lambda aid: destroyed.append(aid))

    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))
    # Seed a service so we can confirm it's cleared on destruction.
    consumer.resolver.update_services(_AGENT_ID_1, {"web": "http://127.0.0.1:9100"})

    destroyed_event = AgentDestroyedEvent(
        timestamp=_TIMESTAMP,
        event_id=_next_event_id(counter),
        source=_EVENT_SOURCE,
        agent_id=_AGENT_ID_1,
        host_id=_HOST_ID_1,
    )
    _dispatch(consumer, _observe_envelope(destroyed_event))

    assert destroyed == [_AGENT_ID_1]
    assert consumer.resolver.list_known_agent_ids() == ()
    assert consumer.resolver.list_services_for_agent(_AGENT_ID_1) == ()


def test_host_destroyed_destroys_all_agents_on_host(consumer: EnvelopeStreamConsumer) -> None:
    counter = [0]
    destroyed: list[AgentId] = []
    consumer.add_on_agent_destroyed_callback(lambda aid: destroyed.append(aid))

    snapshot = _provider_snapshot(
        (
            _make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),
            _make_agent(_AGENT_ID_2, host_id=_HOST_ID_1),
        ),
    )
    _dispatch(consumer, _observe_envelope(snapshot))

    host_destroyed = HostDestroyedEvent(
        timestamp=_TIMESTAMP,
        event_id=_next_event_id(counter),
        source=_EVENT_SOURCE,
        host_id=_HOST_ID_1,
        agent_ids=(_AGENT_ID_1, _AGENT_ID_2),
    )
    _dispatch(consumer, _observe_envelope(host_destroyed))

    assert set(destroyed) == {_AGENT_ID_1, _AGENT_ID_2}
    assert consumer.resolver.list_known_agent_ids() == ()


def test_provider_snapshot_threads_host_state_into_resolver(consumer: EnvelopeStreamConsumer) -> None:
    snapshot = _provider_snapshot(
        (_make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),),
        hosts=(_make_host(_HOST_ID_1, HostState.RUNNING),),
    )
    _dispatch(consumer, _observe_envelope(snapshot))

    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.RUNNING


def test_host_discovered_event_updates_host_state(consumer: EnvelopeStreamConsumer) -> None:
    counter = [0]
    snapshot = _provider_snapshot(
        (_make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),),
        hosts=(_make_host(_HOST_ID_1, HostState.RUNNING),),
    )
    _dispatch(consumer, _observe_envelope(snapshot))

    host_event = HostDiscoveryEvent(
        timestamp=_TIMESTAMP,
        event_id=_next_event_id(counter),
        source=_EVENT_SOURCE,
        host=_make_host(_HOST_ID_1, HostState.STOPPED),
    )
    _dispatch(consumer, _observe_envelope(host_event))

    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.STOPPED


def test_host_destroyed_event_marks_host_destroyed_and_forgets_its_agents(consumer: EnvelopeStreamConsumer) -> None:
    """A HostDestroyedEvent reports the host as DESTROYED at once and drops every agent on it.

    The destroy-status check keys on this reading: without it the host has no
    state until the provider's next snapshot re-lists it as DESTROYED, and a
    finished destroy reads as failed for the whole poll interval in between.
    """
    counter = [0]
    snapshot = _provider_snapshot(
        (_make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),),
        hosts=(_make_host(_HOST_ID_1, HostState.RUNNING),),
    )
    _dispatch(consumer, _observe_envelope(snapshot))

    host_destroyed = HostDestroyedEvent(
        timestamp=_TIMESTAMP,
        event_id=_next_event_id(counter),
        source=_EVENT_SOURCE,
        host_id=_HOST_ID_1,
        agent_ids=(_AGENT_ID_1,),
    )
    _dispatch(consumer, _observe_envelope(host_destroyed))

    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.DESTROYED
    assert consumer.resolver.list_known_agent_ids() == ()


def test_provider_snapshot_carries_destroyed_host_state(consumer: EnvelopeStreamConsumer) -> None:
    """A provider snapshot re-listing a host with state DESTROYED surfaces that state.

    During the destroyed-host persistence window the provider keeps the host in
    its snapshot with ``host_state=DESTROYED``; the resolver surfaces it so
    active-workspace surfaces drop it while a restore view can still see it.
    """
    snapshot = _provider_snapshot(
        (_make_agent(_AGENT_ID_1, host_id=_HOST_ID_1),),
        hosts=(_make_host(_HOST_ID_1, HostState.DESTROYED),),
    )
    _dispatch(consumer, _observe_envelope(snapshot))

    assert consumer.resolver.get_host_state(_HOST_ID_1) is HostState.DESTROYED


def test_event_services_envelope_updates_resolver_services(consumer: EnvelopeStreamConsumer) -> None:
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))

    register_payload = {
        "timestamp": _TIMESTAMP,
        "event_id": "evt-" + "0" * 32,
        "type": "service_registered",
        "source": "services",
        "service": "web",
        "url": "http://127.0.0.1:9100",
    }
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, register_payload))
    assert consumer.resolver.get_backend_url(_AGENT_ID_1, _SERVICE_WEB) == "http://127.0.0.1:9100"

    deregister_payload = {
        "timestamp": _TIMESTAMP,
        "event_id": "evt-" + "0" * 31 + "1",
        "type": "service_deregistered",
        "source": "services",
        "service": "web",
    }
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, deregister_payload))
    assert consumer.resolver.get_backend_url(_AGENT_ID_1, _SERVICE_WEB) is None


def test_event_services_envelope_carries_the_origin_label_to_the_resolver(
    consumer: EnvelopeStreamConsumer,
) -> None:
    # The services event now carries a per-service origin ``label``; it must reach
    # the resolver so the Share tab can build the per-app link from it. A
    # deregister clears both the url and the label.
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))

    register_payload = {
        "timestamp": _TIMESTAMP,
        "event_id": "evt-" + "0" * 32,
        "type": "service_registered",
        "source": "services",
        "service": "terminal",
        "url": "http://127.0.0.1:9100",
        "label": "terminal-x7k9q2w1",
    }
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, register_payload))
    assert consumer.resolver.list_service_labels_for_agent(_AGENT_ID_1) == {
        ServiceName("terminal"): "terminal-x7k9q2w1"
    }

    deregister_payload = {
        "timestamp": _TIMESTAMP,
        "event_id": "evt-" + "0" * 31 + "1",
        "type": "service_deregistered",
        "source": "services",
        "service": "terminal",
    }
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, deregister_payload))
    assert consumer.resolver.list_service_labels_for_agent(_AGENT_ID_1) == {}


def _service_registered(
    service: str, port: int, event_index: int, is_system: bool | None, is_internal: bool = False
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "timestamp": _TIMESTAMP,
        "event_id": f"evt-{event_index:032d}",
        "type": "service_registered",
        "source": "services",
        "service": service,
        "url": f"http://127.0.0.1:{port}",
        "label": f"{service}-r4nd",
    }
    if is_system is not None:
        payload["system"] = is_system
        payload["internal"] = is_internal
    return payload


def test_the_share_targets_follow_the_share_kind_each_service_announced(
    consumer: EnvelopeStreamConsumer,
) -> None:
    # An announced ``system``/``internal`` decides whatever the name; a
    # registration without them (an older workspace) falls back to the name lists.
    _dispatch(consumer, _observe_envelope(_provider_snapshot((_make_agent(_AGENT_ID_1),))))
    registrations: tuple[tuple[str, bool | None, bool], ...] = (
        ("system_interface", None, False),
        ("metrics-sidecar", False, True),
        ("chat", False, False),
        ("files", False, False),
        ("getting-started", True, False),
        ("terminal-pty", None, False),
        ("notes", None, False),
    )
    for index, (service, is_system, is_internal) in enumerate(registrations):
        _dispatch(
            consumer,
            _event_envelope(_AGENT_ID_1, _service_registered(service, 9100 + index, index, is_system, is_internal)),
        )

    targets = resolve_share_targets(consumer.resolver, _AGENT_ID_1)
    assert targets.app_services == ("chat", "files", "notes")
    assert targets.system_services == ("getting-started",)
    assert resolve_share_target_labels(consumer.resolver, _AGENT_ID_1) == {
        "system_interface": "system_interface-r4nd",
        "chat": "chat-r4nd",
        "files": "files-r4nd",
        "getting-started": "getting-started-r4nd",
        "notes": "notes-r4nd",
    }

    _dispatch(consumer, _event_envelope(_AGENT_ID_1, _service_registered("files", 9103, 10, True)))

    assert resolve_share_targets(consumer.resolver, _AGENT_ID_1).system_services == ("files", "getting-started")

    # A shell rolled back to one that predates the fields announces nothing, so
    # what an earlier shell announced must not outlive it: the chat is a system
    # app again by its name.
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, _service_registered("chat", 9102, 11, None)))

    assert "chat" in resolve_share_targets(consumer.resolver, _AGENT_ID_1).system_services

    deregister_files = {
        "timestamp": _TIMESTAMP,
        "event_id": f"evt-{12:032d}",
        "type": "service_deregistered",
        "source": "services",
        "service": "files",
    }
    _dispatch(consumer, _event_envelope(_AGENT_ID_1, deregister_files))

    assert "files" not in consumer.resolver.list_service_share_kinds_for_agent(_AGENT_ID_1)


def test_reverse_tunnel_established_is_silently_ignored(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """Imbue Studio no longer asks the plugin for per-agent reverse tunnels.

    The plugin may still emit ``reverse_tunnel_established`` envelopes
    on behalf of other callers (e.g. the latchkey supervisor); the
    consumer must drop them on the floor without crashing or routing
    them to any callback. This test pins that behaviour so a future
    consumer that re-adds a callback channel does so explicitly
    rather than by accident.
    """
    payload = {
        "type": "reverse_tunnel_established",
        "agent_id": str(_AGENT_ID_1),
        "remote_port": 40000,
        "local_port": 8420,
        "ssh_host": "1.2.3.4",
        "ssh_port": 22,
    }
    # Must not raise -- the consumer should just trace-log and move on.
    _dispatch(consumer, _forward_envelope(payload, agent_id=_AGENT_ID_1))


def _record_backend_failures(
    consumer: EnvelopeStreamConsumer,
) -> list[tuple[AgentId, SystemInterfaceBackendFailureReason, int | None, str | None]]:
    """Attach a recording callback and return the list it appends to."""
    observed: list[tuple[AgentId, SystemInterfaceBackendFailureReason, int | None, str | None]] = []
    consumer.add_on_system_interface_backend_failure_callback(
        lambda agent_id, reason, status_code, detail: observed.append((agent_id, reason, status_code, detail))
    )
    return observed


def test_backend_failure_envelope_carries_the_reason_and_the_verbatim_detail(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """The detail is what the recovery card shows; a category name alone is undiagnosable."""
    observed = _record_backend_failures(consumer)

    _dispatch(
        consumer,
        _forward_envelope(
            {
                "type": "system_interface_backend_failure",
                "agent_id": str(_AGENT_ID_1),
                "reason": "TUNNEL_SETUP_FAILED",
                "detail": "No known_hosts file at /keys/known_hosts",
            }
        ),
    )

    assert observed == [
        (
            _AGENT_ID_1,
            SystemInterfaceBackendFailureReason.TUNNEL_SETUP_FAILED,
            None,
            "No known_hosts file at /keys/known_hosts",
        )
    ]


def test_an_unknown_reason_still_reports_a_connection_failure(consumer: EnvelopeStreamConsumer) -> None:
    """A reason this build does not know must not drop the envelope.

    Producer and consumer ship pinned together, so this should be unreachable --
    it exists so that if the pinning ever slips, the cost is a coarser verdict
    rather than an outage Imbue Studio never hears about, which would leave the machine
    unenrolled and never probed.
    """
    observed = _record_backend_failures(consumer)

    with capture_loguru(level="WARNING") as log_output:
        _dispatch(
            consumer,
            _forward_envelope(
                {
                    "type": "system_interface_backend_failure",
                    "agent_id": str(_AGENT_ID_1),
                    "reason": "SOMETHING_NEWER",
                }
            ),
        )

    assert "SOMETHING_NEWER" in log_output.getvalue()
    assert observed == [(_AGENT_ID_1, SystemInterfaceBackendFailureReason.CONNECT_ERROR, None, None)]
    # And the generic reason is one Imbue Studio acts on, so the machine is still
    # enrolled for probing rather than silently left alone.
    tracker = SystemInterfaceHealthTracker()
    BackendFailureRecorder(tracker=tracker)(*observed[0])
    assert _AGENT_ID_1 in tracker.snapshot_probe_targets()


def test_backend_answered_envelope_reaches_its_callback_with_the_status(consumer: EnvelopeStreamConsumer) -> None:
    """The plugin's report that a shell answered is what lets a live renderer clear a stale verdict.

    A status that will not parse is read as the absent one and said so, rather
    than dropping the observation: the answer is the evidence Imbue Studio acts on, and
    an accepted websocket reports no status at all, so there is nothing a
    garbled value could mean that "no status" does not already cover.
    """
    observed: list[tuple[AgentId, int | None]] = []
    consumer.add_on_system_interface_backend_answered_callback(
        lambda agent_id, status_code: observed.append((agent_id, status_code))
    )

    with capture_loguru(level="WARNING") as log_output:
        for raw_status_code in (200, None, "not-a-status"):
            _dispatch(
                consumer,
                _forward_envelope(
                    {
                        "type": "system_interface_backend_answered",
                        "agent_id": str(_AGENT_ID_1),
                        "status_code": raw_status_code,
                    },
                    agent_id=_AGENT_ID_1,
                ),
            )

    assert observed == [(_AGENT_ID_1, 200), (_AGENT_ID_1, None), (_AGENT_ID_1, None)]
    assert "Unparseable status_code 'not-a-status'" in log_output.getvalue()


def test_a_backend_answer_without_an_agent_id_is_dropped(consumer: EnvelopeStreamConsumer) -> None:
    observed: list[tuple[AgentId, int | None]] = []
    consumer.add_on_system_interface_backend_answered_callback(
        lambda agent_id, status_code: observed.append((agent_id, status_code))
    )

    with capture_loguru(level="WARNING") as log_output:
        _dispatch(consumer, _forward_envelope({"type": "system_interface_backend_answered", "status_code": 200}))

    assert "Could not parse" in log_output.getvalue()
    assert observed == []


def test_a_backend_failure_without_an_agent_id_is_dropped(consumer: EnvelopeStreamConsumer) -> None:
    """An observation with nothing to attribute it to cannot drive anything."""
    observed = _record_backend_failures(consumer)

    with capture_loguru(level="WARNING") as log_output:
        _dispatch(consumer, _forward_envelope({"type": "system_interface_backend_failure", "reason": "CONNECT_ERROR"}))

    assert "Could not parse" in log_output.getvalue()
    assert observed == []


_UNRETRIEVED_TASK_REPORT = (
    "Task exception was never retrieved",
    "future: <Task finished name='Task-66503' coro=<_send_and_read_backend_response() done> exception=PoolTimeout()>",
    "Traceback (most recent call last):",
    '  File "/venv/site-packages/imbue/mngr_forward/server.py", line 649, in _send_and_read_backend_response',
    "    response = http_client.send(backend_request, stream=True)",
    "                                                 ^^^^^^^^^^^^",
    '  File "/venv/site-packages/httpx/_client.py", line 1629, in send',
    "    response = self._send_handling_auth(",
    "httpx.PoolTimeout",
)

# The shape the pool-timeout storm actually had: the httpcore timeout chained
# into the httpx one under asyncio's headline.
_CHAINED_UNRETRIEVED_TASK_REPORT = (
    *_UNRETRIEVED_TASK_REPORT[:-1],
    "httpcore.PoolTimeout",
    "The above exception was the direct cause of the following exception:",
    "Traceback (most recent call last):",
    '  File "/venv/site-packages/httpx/_transports/default.py", line 118, in map_httpcore_exceptions',
    "    raise mapped_exc(message) from exc",
    "httpx.PoolTimeout",
)

# An exception whose message runs past its first line, ending indented: the
# shape in which the next report's headline follows an indented line rather
# than an exception line.
_MULTI_LINE_MESSAGE_REPORT = (
    "Task exception was never retrieved",
    "Traceback (most recent call last):",
    '  File "/venv/site-packages/imbue/mngr_forward/server.py", line 649, in _send_and_read_backend_response',
    "pydantic_core.ValidationError: 1 validation error for ForwardEnvelope",
    "  payload.agent_id",
    "    Field required [type=missing]",
)

_BARE_TRACEBACK_REPORT = (
    "Traceback (most recent call last):",
    '  File "/venv/site-packages/imbue/mngr_forward/cli.py", line 12, in <module>',
    "    main()",
    "ValueError: boom",
)

_HANDLER_CRASH_REPORT = (
    "Unhandled exception in client_connected_cb",
    "transport: <asyncio.sslproto._SSLProtocolTransport object at 0x11cbebc50>",
    "+ Exception Group Traceback (most recent call last):",
    '  |   File "/venv/site-packages/hypercorn/asyncio/run.py", line 109, in _server_callback',
    "  |     TCPServer(app, loop, config, context, lifespan_state, reader, writer)",
    "  | ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)",
    "  +-+---------------- 1 ----------------",
    '    |   File "/venv/site-packages/hypercorn/protocol/h2.py", line 259, in _handle_events',
    "    |     self.streams[event.stream_id].handle(",
    "    | KeyError: 9",
    "    +------------------------------------",
)


def _relayed_stderr_lines(fed_lines: Sequence[str]) -> list[str]:
    """Feed lines through the collapser (flushing at the end, as the reader does at EOF) and return what it logged."""
    collapser = _ForwardStderrCollapser()
    with capture_loguru(level="DEBUG") as log_output:
        for line in fed_lines:
            collapser.feed(line)
        collapser.flush()
    return [
        line.split("mngr forward stderr: ", 1)[1]
        for line in log_output.getvalue().splitlines()
        if "mngr forward stderr: " in line
    ]


def test_stderr_relay_folds_a_traceback_into_one_line_and_counts_its_repeats() -> None:
    """A burst of identical runtime reports costs a couple of log lines, not thousands.

    The pool-timeout storm that followed a network outage wrote 1640 of these
    reports in ninety seconds; relayed line by line they were 94% of a log
    rotation and pushed the day's earlier logs out of the bug report. Each
    report folds to its first and last lines, and identical consecutive reports
    fold to a count.
    """
    relayed = _relayed_stderr_lines(
        [
            *_UNRETRIEVED_TASK_REPORT,
            *_UNRETRIEVED_TASK_REPORT,
            *_UNRETRIEVED_TASK_REPORT,
            "WARNING: SSH tunnel setup failed",
        ]
    )

    assert relayed == [
        "Task exception was never retrieved [8 lines folded, ending: httpx.PoolTimeout]",
        "the previous report repeated 2 more time(s)",
        "WARNING: SSH tunnel setup failed",
    ]


def test_stderr_relay_folds_a_chained_traceback_under_its_headline_into_one_report() -> None:
    """The storm's reports were two tracebacks joined by a chain separator; each folds to one line, repeats to a count."""
    relayed = _relayed_stderr_lines(
        [*_CHAINED_UNRETRIEVED_TASK_REPORT, *_CHAINED_UNRETRIEVED_TASK_REPORT, "WARNING: SSH tunnel setup failed"]
    )

    assert relayed == [
        "Task exception was never retrieved [13 lines folded, ending: httpx.PoolTimeout]",
        "the previous report repeated 1 more time(s)",
        "WARNING: SSH tunnel setup failed",
    ]


def test_stderr_relay_starts_a_new_report_at_a_headline_whatever_the_open_one_ended_on() -> None:
    """A headline is the next report, not the previous one's exception line -- so a storm keeps its per-report count."""
    relayed = _relayed_stderr_lines([*_MULTI_LINE_MESSAGE_REPORT, *_UNRETRIEVED_TASK_REPORT])

    assert relayed == [
        "Task exception was never retrieved [5 lines folded, ending: Field required [type=missing]]",
        "Task exception was never retrieved [8 lines folded, ending: httpx.PoolTimeout]",
    ]


def test_stderr_relay_keeps_single_line_messages_verbatim_and_in_order() -> None:
    """The forward's ordinary loguru lines are untouched: one in, one out, as they arrive."""
    relayed = _relayed_stderr_lines(
        [
            "WARNING: Backend SSE stream failed for /api/agents/x/stream: peer closed connection",
            "WS forward ended for agent-1 path=/api/ws (backend leg ended first)",
            "   ",
            "WARNING: SSH tunnel setup failed for agent-1: timed out",
        ]
    )

    assert relayed == [
        "WARNING: Backend SSE stream failed for /api/agents/x/stream: peer closed connection",
        "WS forward ended for agent-1 path=/api/ws (backend leg ended first)",
        "WARNING: SSH tunnel setup failed for agent-1: timed out",
    ]


def test_stderr_relay_folds_an_exception_group_report_and_ends_it_at_the_next_message() -> None:
    """hypercorn's handler crash is one report, however deep its tree draws, and a plain line after it starts anew."""
    relayed = _relayed_stderr_lines(
        [*_HANDLER_CRASH_REPORT, "WARNING: Failed to open an SSH channel", *_HANDLER_CRASH_REPORT]
    )

    assert relayed == [
        "Unhandled exception in client_connected_cb [10 lines folded, ending: +------------------------------------]",
        "WARNING: Failed to open an SSH channel",
        "Unhandled exception in client_connected_cb [10 lines folded, ending: +------------------------------------]",
    ]


def test_stderr_relay_relays_a_bare_traceback_without_waiting_for_more_output() -> None:
    """A crash followed by silence is relayed at its exception line, not held until stderr speaks again."""
    collapser = _ForwardStderrCollapser()
    with capture_loguru(level="DEBUG") as log_output:
        for line in _BARE_TRACEBACK_REPORT:
            collapser.feed(line)

    assert "Traceback (most recent call last): [3 lines folded, ending: ValueError: boom]" in log_output.getvalue()


def test_listening_envelope_unblocks_wait_for_listening_with_port(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A `listening` forward envelope hands wait_for_listening the bound port."""
    _dispatch(consumer, _forward_envelope({"type": "listening", "host": "127.0.0.1", "port": 9137}))
    assert consumer.wait_for_listening(timeout=1.0) == 9137


def test_wait_for_listening_times_out_when_no_envelope_arrives(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """Without a `listening` envelope (e.g. the plugin died), wait returns None."""
    assert consumer.wait_for_listening(timeout=0.05) is None


def test_malformed_listening_port_is_dropped_and_waiter_keeps_waiting(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A `listening` envelope with an unparseable port must not unblock the waiter
    with a bogus value -- it is dropped and the waiter times out instead.
    """
    _dispatch(consumer, _forward_envelope({"type": "listening", "host": "127.0.0.1", "port": "nope"}))
    assert consumer.wait_for_listening(timeout=0.05) is None


def test_terminate_calls_terminate_then_returns(consumer: EnvelopeStreamConsumer) -> None:
    fake = _FakeProcess(pid=4242)
    fake.returncode = 0
    _attach_fake(consumer, fake)
    consumer.terminate()
    assert fake.terminate_calls == 1


def test_terminate_is_no_op_when_no_process_attached(consumer: EnvelopeStreamConsumer) -> None:
    # Must not raise even with no attached process.
    consumer.terminate()


def test_intentional_terminate_does_not_report_exit() -> None:
    """After consumer.terminate(), the lifecycle watcher must not report the
    resulting exit to the on_unexpected_exit callbacks -- Imbue Studio itself asked
    the subprocess to stop, so the pipeline is not unexpectedly down.
    """
    resolver = MngrCliBackendResolver()
    consumer = EnvelopeStreamConsumer(resolver=resolver)
    reported: list[int] = []
    consumer.add_on_unexpected_exit_callback(reported.append)
    fake = _FakeProcess(pid=4242)
    # Simulate SIGTERM -> exit code -15 after terminate() is called.
    fake.returncode = -15
    _attach_fake(consumer, fake)

    consumer.terminate()
    # Drive the lifecycle watcher synchronously; in production this runs on a
    # ConcurrencyGroup thread that calls process.wait().
    consumer._wait_and_report_exit()

    assert reported == [], f"Intentional shutdown should not report an exit, got: {reported!r}"


def test_unintentional_subprocess_exit_reports_to_callback() -> None:
    """If the subprocess exits without Imbue Studio calling terminate(), the lifecycle
    watcher reports the exit code once to the on_unexpected_exit callbacks so
    the watchdog can transition the app-global state to BLOCKED.
    """
    resolver = MngrCliBackendResolver()
    consumer = EnvelopeStreamConsumer(resolver=resolver)
    reported: list[int] = []
    consumer.add_on_unexpected_exit_callback(reported.append)
    fake = _FakeProcess(pid=4242)
    # Arbitrary non-zero crash exit code.
    fake.returncode = 17
    _attach_fake(consumer, fake)

    consumer._wait_and_report_exit()
    # A second drain must not re-fire (reported at most once per consumer).
    consumer._wait_and_report_exit()

    assert reported == [17]


@contextmanager
def _captured_error_records() -> Generator[list[Any], None, None]:
    """Collect the loguru ERROR records logged inside the block."""
    records: list[Any] = []
    with capture_loguru(level="ERROR"):
        sink_id = logger.add(lambda message: records.append(message.record), level="ERROR")
        try:
            yield records
        finally:
            logger.remove(sink_id)


def _unexpected_exit_records(consumer: EnvelopeStreamConsumer) -> list[Any]:
    """Drive the lifecycle watcher synchronously and return the ERROR records it logged."""
    with _captured_error_records() as records:
        consumer._wait_and_report_exit()
    return records


def test_unexpected_exit_report_carries_startup_context_and_stderr_tail() -> None:
    """A plugin that dies during startup is reported as such, quoting the traceback that names the failing step.

    The stderr is read off a real pipe-like stream through the reader loop, so
    the drain the report waits on is the one production waits on.
    """
    consumer = EnvelopeStreamConsumer(resolver=MngrCliBackendResolver())
    fake = _FakeProcess(
        stderr=b"".join(
            line.encode() + b"\n"
            for line in (
                "Starting mngr forward",
                "Traceback (most recent call last):",
                '  File "x.py"',
                "OSError: bind",
            )
        )
    )
    fake.returncode = 1
    _attach_fake(consumer, fake)

    consumer._read_stderr_loop()
    records = _unexpected_exit_records(consumer)

    assert len(records) == 1
    record = records[0]
    assert record["message"].startswith(
        "mngr forward exited unexpectedly with code 1; had_reported_listening=False seconds_since_spawn="
    )
    assert record["message"].endswith("stderr_tail_lines=2 plugin_error_class=None backend_shutdown_signal=None")
    extra = record["extra"]
    assert extra["exit_code"] == 1
    assert extra["signal"] is None
    assert extra["had_reported_listening"] is False
    assert extra["seconds_since_spawn"] >= 0.0
    assert extra["is_stdout_drained"] is True
    assert extra["is_stderr_drained"] is True
    assert extra["stderr_tail"] == (
        "Starting mngr forward\nTraceback (most recent call last): [2 lines folded, ending: OSError: bind]"
    )
    assert extra["plugin_error_class"] is None
    assert extra["plugin_error_message"] is None
    assert extra["backend_shutdown_signal"] is None
    assert extra["seconds_since_backend_shutdown_began"] is None


def test_unexpected_exit_report_carries_the_error_the_plugin_command_reported(
    consumer: EnvelopeStreamConsumer, capsys: pytest.CaptureFixture[str]
) -> None:
    """The structured error line mngr's CLI writes to stdout for the failed command is quoted, scrubbed, in the report."""
    emit_error_event(click.ClickException("cannot reach user@example.com"), OutputFormat.JSONL)
    error_line = capsys.readouterr().out
    fake = _FakeProcess()
    fake.returncode = 1
    _attach_fake(consumer, fake)
    _dispatch(consumer, error_line)

    records = _unexpected_exit_records(consumer)

    assert len(records) == 1
    assert "plugin_error_class=ClickException" in records[0]["message"]
    assert records[0]["extra"]["plugin_error_class"] == "ClickException"
    assert records[0]["extra"]["plugin_error_message"] == "cannot reach <email>"


def test_unexpected_exit_report_says_the_backend_was_already_shutting_down(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A plugin that exits after the backend's own signal, but before teardown terminates it, is reported as such."""
    fake = _FakeProcess()
    fake.returncode = 1
    _attach_fake(consumer, fake)
    consumer.note_backend_shutdown_began("SIGTERM")
    # Only the first signal is the start of the shutdown.
    consumer.note_backend_shutdown_began("SIGINT")

    records = _unexpected_exit_records(consumer)

    assert len(records) == 1
    assert records[0]["message"].endswith("backend_shutdown_signal=SIGTERM")
    assert records[0]["extra"]["backend_shutdown_signal"] == "SIGTERM"
    assert records[0]["extra"]["seconds_since_backend_shutdown_began"] >= 0.0


def test_unexpected_exit_report_measures_the_backend_signal_against_the_plugin_exit(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A backend signal landing in the pipe-drain wait, after the plugin had already exited, does not read as earlier.

    stdout is never read, so the report waits out the full drain timeout after
    the exit; the signal arrives inside that wait.
    """
    fake = _FakeProcess()
    fake.returncode = 1
    fake.stdout = io.BytesIO(b"")
    _attach_fake(consumer, fake)
    with _captured_error_records() as records:
        watcher = threading.Thread(target=consumer._wait_and_report_exit)
        watcher.start()
        wait_for(lambda: consumer._exit_code is not None, timeout=10.0, poll_interval=0.01)
        consumer.note_backend_shutdown_began("SIGTERM")
        watcher.join(timeout=10.0)

    assert len(records) == 1
    assert records[0]["extra"]["is_stdout_drained"] is False
    assert records[0]["extra"]["seconds_since_backend_shutdown_began"] <= 0.0


def test_unexpected_exit_report_names_the_signal_and_a_prior_listening_report(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A runtime death by signal reads differently from a startup failure: the signal is named, listening is True."""
    fake = _FakeProcess()
    fake.returncode = -9
    _attach_fake(consumer, fake)
    _dispatch(consumer, _forward_envelope({"type": "listening", "host": "127.0.0.1", "port": 9137}))

    records = _unexpected_exit_records(consumer)

    assert len(records) == 1
    assert "with code -9 (signal=SIGKILL); had_reported_listening=True" in records[0]["message"]
    assert records[0]["extra"]["signal"] == "SIGKILL"
    assert records[0]["extra"]["had_reported_listening"] is True


def test_stderr_tail_keeps_only_the_most_recent_messages() -> None:
    collapser = _ForwardStderrCollapser()
    for index in range(30):
        collapser.feed(f"line {index}")

    assert collapser.get_tail() == tuple(f"line {index}" for index in range(10, 30))


def test_stderr_tail_lines_are_scrubbed_of_user_data() -> None:
    """The tail is quoted into Sentry, so secret flag values, credentials, emails and the home path are dropped."""
    # Assembled at runtime so no credential-shaped URL literal sits in the source.
    userinfo = ":".join(("user", "pw"))
    scrubbed = _scrub_stderr_line(
        f"Error at /home/someone/.mngr/state for user@example.com via https://{userinfo}@example.com/x "
        "argv: --preauth-cookie abc123 --browser-bridge-token=def456",
        home_dir="/home/someone",
    )

    assert scrubbed == (
        "Error at ~/.mngr/state for <email> via https://example.com/x "
        "argv: --preauth-cookie *** --browser-bridge-token=***"
    )


def test_stderr_tail_lines_are_capped_in_length_keeping_both_ends() -> None:
    """A long folded traceback keeps its headline and the exception line it ends on."""
    scrubbed = _scrub_stderr_line("Traceback " + "x" * 1000 + " OSError: bind", home_dir="/home/someone")

    assert len(scrubbed) == 403
    assert scrubbed.startswith("Traceback x")
    assert scrubbed.endswith("x OSError: bind")


def test_wait_for_listening_stops_waiting_once_the_process_has_exited(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """A plugin that died during startup cannot report a port, so the wait ends at the exit, logging its code."""
    fake = _FakeProcess()
    fake.returncode = 1
    fake.stdout = io.BytesIO(b"")
    _attach_fake(consumer, fake)
    consumer._read_stdout_loop()
    _unexpected_exit_records(consumer)

    started = time.monotonic()
    with capture_loguru(level="WARNING") as log_output:
        port = consumer.wait_for_listening(timeout=60.0)

    assert port is None
    assert time.monotonic() - started < 30.0
    assert "mngr forward exited with code 1 before reporting a listening port" in log_output.getvalue()


def test_terminate_after_a_portless_wait_does_not_suppress_the_exit_report(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """`minds run` terminates right after a portless wait; the startup exit must still be reported as unexpected.

    The lifecycle watcher is held in ``wait()`` until after the stdout reader
    has hit EOF; the wait must still end only once the watcher has reported the
    exit, or ``terminate()`` would mark it intentional before the watcher saw it.
    """
    fake = _FakeProcess()
    fake.returncode = 1
    fake.stdout = io.BytesIO(b"")
    fake.wait_event.clear()
    _attach_fake(consumer, fake)
    with _captured_error_records() as records:
        watcher = threading.Thread(target=consumer._wait_and_report_exit)
        watcher.start()
        consumer._read_stdout_loop()
        threading.Timer(0.2, fake.wait_event.set).start()
        port = consumer.wait_for_listening(timeout=60.0)
        consumer.terminate()
        watcher.join(timeout=10.0)

    assert port is None
    assert len(records) == 1
    assert records[0]["message"].startswith("mngr forward exited unexpectedly with code 1;")


def test_wait_for_listening_returns_a_port_reported_just_before_the_process_exited(
    consumer: EnvelopeStreamConsumer,
) -> None:
    """An exit seen before the reader has dispatched the `listening` line must not hide the port.

    The watcher starts first and sees the exit at once; it waits for the stdout
    reader, so both the port and the report's ``had_reported_listening`` reflect
    the envelope the plugin wrote before dying.
    """
    fake = _FakeProcess()
    fake.returncode = 1
    fake.stdout = io.BytesIO(
        _forward_envelope({"type": "listening", "host": "127.0.0.1", "port": 9137}).encode() + b"\n"
    )
    _attach_fake(consumer, fake)
    with _captured_error_records() as records:
        watcher = threading.Thread(target=consumer._wait_and_report_exit)
        watcher.start()
        consumer._read_stdout_loop()
        watcher.join(timeout=10.0)

    assert consumer.wait_for_listening(timeout=60.0) == 9137
    assert len(records) == 1
    assert records[0]["extra"]["had_reported_listening"] is True


def test_attach_twice_raises(consumer: EnvelopeStreamConsumer) -> None:
    fake = _FakeProcess()
    _attach_fake(consumer, fake)
    with pytest.raises(RuntimeError, match="attach already called"):
        _attach_fake(consumer, fake)


def test_start_before_attach_raises(consumer: EnvelopeStreamConsumer) -> None:
    cg = ConcurrencyGroup(name="forward-cli-test")
    with cg, pytest.raises(RuntimeError, match="start called before attach"):
        consumer.start(cg)


def test_build_forward_command_includes_use_http2_flag() -> None:
    """The spawned argv always carries --use-http2 so the proxy serves TLS.

    Imbue Studio always runs the proxy with TLS + HTTP/2, matching the https/wss URLs
    the rest of Imbue Studio builds, so a client that expects https reaches an https
    proxy.
    """
    config = ForwardSubprocessConfig(service="system_interface")
    command = _build_forward_command(config, preauth_cookie="a-secret", browser_bridge_token="b-secret")
    assert "--use-http2" in command
    assert "--isolate-default-service-origin" in command
    # Core flags are always present alongside the TLS flag.
    assert command[:2] == [config.mngr_binary, "forward"]
    assert "--observe-via-file" in command
    assert command[command.index("--service") + 1] == "system_interface"
    assert command[command.index("--preauth-cookie") + 1] == "a-secret"
    assert command[command.index("--browser-bridge-token") + 1] == "b-secret"


def test_build_forward_command_threads_includes_and_reverse_specs() -> None:
    """Agent-include, reverse specs, and embedder origins expand into repeated flags."""
    config = ForwardSubprocessConfig(
        agent_include=("has(agent.labels.is_primary)", "agent.name == 'x'"),
        reverse_specs=("8420:8420",),
        embedder_origins=("http://localhost:8420", "http://127.0.0.1:8420"),
    )
    command = _build_forward_command(config, preauth_cookie="s", browser_bridge_token="b")
    includes = [command[i + 1] for i, tok in enumerate(command) if tok == "--agent-include"]
    assert includes == ["has(agent.labels.is_primary)", "agent.name == 'x'"]
    assert command[command.index("--reverse") + 1] == "8420:8420"
    embedders = [command[i + 1] for i, tok in enumerate(command) if tok == "--embedder-origin"]
    assert embedders == ["http://localhost:8420", "http://127.0.0.1:8420"]


def test_build_forward_command_passes_the_request_headers_file_only_when_configured() -> None:
    """The proxy stamps the desktop's identity header from the file Imbue Studio maintains; without one it gets no flag."""
    with_file = _build_forward_command(
        ForwardSubprocessConfig(request_headers_file=Path("/tmp/minds/forward_headers.json")),
        preauth_cookie="s",
        browser_bridge_token="b",
    )
    assert with_file[with_file.index("--request-headers-file") + 1] == "/tmp/minds/forward_headers.json"

    without_file = _build_forward_command(ForwardSubprocessConfig(), preauth_cookie="s", browser_bridge_token="b")
    assert "--request-headers-file" not in without_file


def test_redact_secrets_masks_preauth_cookie_value() -> None:
    """The argv we log when spawning the plugin must not leak --preauth-cookie."""
    command = [
        "/usr/bin/mngr",
        "forward",
        "--host",
        "127.0.0.1",
        "--port",
        "8421",
        "--service",
        "system_interface",
        "--preauth-cookie",
        "this-is-a-secret-value",
        "--format",
        "jsonl",
    ]
    redacted = _redact_secrets(command)
    assert "this-is-a-secret-value" not in " ".join(redacted)
    assert "***" in redacted
    # The flag name itself must remain so the log retains diagnostic value.
    assert "--preauth-cookie" in redacted
    # Other args must be untouched.
    assert "system_interface" in redacted
    assert "8421" in redacted


def test_redact_secrets_masks_browser_bridge_token_value() -> None:
    """The /forward-bridge secret is spawn-time argv too; it must never reach the log."""
    command = ["/usr/bin/mngr", "forward", "--browser-bridge-token", "bridge-secret-value"]
    redacted = _redact_secrets(command)
    assert "bridge-secret-value" not in " ".join(redacted)
    assert "--browser-bridge-token" in redacted


def test_redact_secrets_is_a_no_op_when_flag_missing() -> None:
    """If --preauth-cookie is absent (e.g. future caller), redact passes the command through."""
    command = ["/usr/bin/mngr", "forward", "--port", "8421"]
    assert _redact_secrets(command) == command


def test_redact_secrets_does_not_mutate_input() -> None:
    """Must return a copy -- the caller still uses the original argv to spawn Popen."""
    command = ["mngr", "forward", "--preauth-cookie", "secret"]
    original = list(command)
    _redact_secrets(command)
    assert command == original
