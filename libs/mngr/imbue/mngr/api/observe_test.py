import json
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final

import pytest

from imbue.imbue_common.event_envelope import EventEnvelope
from imbue.imbue_common.model_update import to_update
from imbue.mngr.api.discovery_events import DISCOVERY_EVENT_SOURCE
from imbue.mngr.api.discovery_events import DiscoveredProvider
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import DiscoveryErrorEvent
from imbue.mngr.api.discovery_events import HostDestroyedEvent
from imbue.mngr.api.discovery_events import _make_envelope_fields
from imbue.mngr.api.discovery_events import make_discovered_provider
from imbue.mngr.api.discovery_events import make_provider_discovery_snapshot_event
from imbue.mngr.api.observe import AGENT_STATES_EVENT_SOURCE
from imbue.mngr.api.observe import AgentObserver
from imbue.mngr.api.observe import AgentRemovedEvent
from imbue.mngr.api.observe import AgentStateChangeEvent
from imbue.mngr.api.observe import AgentStateEvent
from imbue.mngr.api.observe import FullAgentStateEvent
from imbue.mngr.api.observe import OBSERVE_EVENT_SOURCE
from imbue.mngr.api.observe import ObserveEventFollower
from imbue.mngr.api.observe import ObserveEventType
from imbue.mngr.api.observe import ObserveLockError
from imbue.mngr.api.observe import ObserveLockProbeError
from imbue.mngr.api.observe import ObserveStreamUnavailableError
from imbue.mngr.api.observe import _TrackedState
from imbue.mngr.api.observe import _details_instance_key
from imbue.mngr.api.observe import _make_unknown_agent_details
from imbue.mngr.api.observe import _scan_last_snapshot_and_boundary
from imbue.mngr.api.observe import acquire_observe_lock
from imbue.mngr.api.observe import append_agent_state_change_event
from imbue.mngr.api.observe import append_observe_event
from imbue.mngr.api.observe import find_last_full_state_offset
from imbue.mngr.api.observe import get_agent_states_events_dir
from imbue.mngr.api.observe import get_agent_states_events_path
from imbue.mngr.api.observe import get_default_events_base_dir
from imbue.mngr.api.observe import get_observe_events_dir
from imbue.mngr.api.observe import get_observe_events_path
from imbue.mngr.api.observe import get_observe_lock_path
from imbue.mngr.api.observe import is_observe_writer_running
from imbue.mngr.api.observe import load_base_state_from_history
from imbue.mngr.api.observe import make_agent_removed_event
from imbue.mngr.api.observe import make_agent_state_change_event
from imbue.mngr.api.observe import make_agent_state_event
from imbue.mngr.api.observe import make_full_agent_state_event
from imbue.mngr.api.observe import parse_observe_event_line
from imbue.mngr.api.observe import release_observe_lock
from imbue.mngr.api.observe import rotate_observe_events_if_over
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import make_agent_row_with_retired_leases_key
from imbue.mngr.utils.testing import make_test_agent_details
from imbue.mngr.utils.testing import make_test_discovered_agent
from imbue.mngr.utils.testing import make_test_discovered_host


def test_get_default_events_base_dir_expands_home(temp_config: MngrConfig) -> None:
    events_base_dir = get_default_events_base_dir(temp_config)
    assert events_base_dir == temp_config.default_host_dir.expanduser()


def test_get_observe_events_dir_returns_correct_path(temp_host_dir: Path) -> None:
    events_dir = get_observe_events_dir(temp_host_dir)
    assert events_dir == temp_host_dir / "events" / "mngr" / "agents"


def test_get_observe_events_path_returns_jsonl_file(temp_host_dir: Path) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    assert events_path.name == "events.jsonl"
    assert events_path.parent.name == "agents"


def test_get_agent_states_events_dir_returns_correct_path(temp_host_dir: Path) -> None:
    events_dir = get_agent_states_events_dir(temp_host_dir)
    assert events_dir == temp_host_dir / "events" / "mngr" / "agent_states"


def test_get_agent_states_events_path_returns_jsonl_file(temp_host_dir: Path) -> None:
    events_path = get_agent_states_events_path(temp_host_dir)
    assert events_path.name == "events.jsonl"
    assert events_path.parent.name == "agent_states"


def test_get_observe_lock_path_returns_correct_path(temp_host_dir: Path) -> None:
    lock_path = get_observe_lock_path(temp_host_dir)
    assert lock_path == temp_host_dir / "observe_lock"


def test_make_agent_state_event_has_correct_fields() -> None:
    agent = make_test_agent_details()
    event = make_agent_state_event(agent)
    assert event.type == ObserveEventType.AGENT_STATE
    assert event.source == OBSERVE_EVENT_SOURCE
    assert event.event_id.startswith("evt-")
    assert event.agent.name == "test-agent"
    assert isinstance(event, AgentStateEvent)


def test_make_full_agent_state_event_has_correct_fields() -> None:
    agents = [make_test_agent_details(name="agent-1"), make_test_agent_details(name="agent-2")]
    event = make_full_agent_state_event(agents)
    assert event.type == ObserveEventType.AGENTS_FULL_STATE
    assert event.source == OBSERVE_EVENT_SOURCE
    assert event.event_id.startswith("evt-")
    assert len(event.agents) == 2
    assert isinstance(event, FullAgentStateEvent)


def test_make_full_agent_state_event_with_empty_agents() -> None:
    event = make_full_agent_state_event([])
    assert event.type == ObserveEventType.AGENTS_FULL_STATE
    assert len(event.agents) == 0


def test_make_agent_state_change_event_has_correct_fields() -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_agent_state_change_event(agent, "STOPPED", "RUNNING")
    assert event.type == ObserveEventType.AGENT_STATE_CHANGE
    assert event.source == AGENT_STATES_EVENT_SOURCE
    assert event.event_id.startswith("evt-")
    assert event.old_state == "STOPPED"
    assert event.new_state == "RUNNING"
    assert event.old_host_state == "RUNNING"
    assert event.new_host_state == "RUNNING"
    assert event.agent_id == agent.id
    assert event.agent_name == agent.name
    assert event.agent.name == "test-agent"
    assert isinstance(event, AgentStateChangeEvent)


def test_make_agent_state_change_event_with_none_old_state() -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_agent_state_change_event(agent, None, None)
    assert event.old_state is None
    assert event.new_state == "RUNNING"
    assert event.old_host_state is None
    assert event.new_host_state == "RUNNING"


def test_append_observe_event_creates_file_and_writes_valid_json(temp_host_dir: Path) -> None:
    agent = make_test_agent_details()
    event = make_agent_state_event(agent)
    append_observe_event(temp_host_dir, event)

    events_path = get_observe_events_path(temp_host_dir)
    assert events_path.exists()

    lines = events_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == ObserveEventType.AGENT_STATE
    assert data["source"] == "mngr/agents"


def test_append_observe_event_appends_multiple_events(temp_host_dir: Path) -> None:
    for idx in range(3):
        agent = make_test_agent_details(name=f"agent-{idx}")
        event = make_agent_state_event(agent)
        append_observe_event(temp_host_dir, event)

    events_path = get_observe_events_path(temp_host_dir)
    lines = events_path.read_text().strip().splitlines()
    assert len(lines) == 3


def test_append_observe_event_creates_parent_directories(temp_host_dir: Path) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    assert not events_path.parent.exists()

    agent = make_test_agent_details()
    event = make_agent_state_event(agent)
    append_observe_event(temp_host_dir, event)
    assert events_path.parent.exists()


def test_append_agent_state_change_event_creates_file_and_writes_valid_json(temp_host_dir: Path) -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_agent_state_change_event(agent, "STOPPED", "RUNNING")
    append_agent_state_change_event(temp_host_dir, event)

    events_path = get_agent_states_events_path(temp_host_dir)
    assert events_path.exists()

    lines = events_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["source"] == "mngr/agent_states"
    assert data["old_state"] == "STOPPED"
    assert data["new_state"] == "RUNNING"
    assert data["old_host_state"] == "RUNNING"
    assert data["new_host_state"] == "RUNNING"


def test_append_agent_state_change_event_creates_parent_directories(temp_host_dir: Path) -> None:
    events_path = get_agent_states_events_path(temp_host_dir)
    assert not events_path.parent.exists()

    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_agent_state_change_event(agent, None, None)
    append_agent_state_change_event(temp_host_dir, event)
    assert events_path.parent.exists()


def test_load_base_state_from_history_returns_empty_when_no_file(temp_host_dir: Path) -> None:
    agent_state = load_base_state_from_history(temp_host_dir)
    assert agent_state == {}


def test_load_base_state_from_history_loads_latest_full_state(temp_host_dir: Path) -> None:
    agent1 = make_test_agent_details(name="agent-1", state=AgentLifecycleState.RUNNING)
    agent2 = make_test_agent_details(name="agent-2", state=AgentLifecycleState.STOPPED)
    event = make_full_agent_state_event([agent1, agent2])
    append_observe_event(temp_host_dir, event)

    tracked = load_base_state_from_history(temp_host_dir)
    assert len(tracked) == 2
    assert tracked[_details_instance_key(agent1)].agent_state == "RUNNING"
    assert tracked[_details_instance_key(agent1)].host_state == "RUNNING"
    assert tracked[_details_instance_key(agent2)].agent_state == "STOPPED"
    assert tracked[_details_instance_key(agent2)].host_state == "RUNNING"


def test_load_base_state_from_history_uses_latest_full_state(temp_host_dir: Path) -> None:
    agent1 = make_test_agent_details(name="agent-1", state=AgentLifecycleState.RUNNING)
    event1 = make_full_agent_state_event([agent1])
    append_observe_event(temp_host_dir, event1)

    agent2 = make_test_agent_details(name="agent-2", state=AgentLifecycleState.STOPPED)
    event2 = make_full_agent_state_event([agent2])
    append_observe_event(temp_host_dir, event2)

    tracked = load_base_state_from_history(temp_host_dir)
    assert len(tracked) == 1
    assert _details_instance_key(agent2) in tracked
    assert tracked[_details_instance_key(agent2)].agent_state == "STOPPED"


def test_load_base_state_from_history_ignores_non_full_state_events(temp_host_dir: Path) -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    individual_event = make_agent_state_event(agent)
    append_observe_event(temp_host_dir, individual_event)

    agent_state = load_base_state_from_history(temp_host_dir)
    assert agent_state == {}


def test_load_base_state_from_history_handles_malformed_lines(temp_host_dir: Path) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    events_path.parent.mkdir(parents=True, exist_ok=True)

    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_full_agent_state_event([agent])
    event_json = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))

    with open(events_path, "w") as f:
        f.write("not valid json\n")
        f.write(event_json + "\n")

    with capture_loguru(level="WARNING") as log_output:
        tracked = load_base_state_from_history(temp_host_dir)
    assert len(tracked) == 1
    assert tracked[_details_instance_key(agent)].agent_state == "RUNNING"
    # Mid-file corruption (followed by another line) should surface as a warning
    assert "Skipped corrupt JSONL line" in log_output.getvalue()


def test_load_base_state_from_history_silent_on_partial_last_line(temp_host_dir: Path) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    events_path.parent.mkdir(parents=True, exist_ok=True)

    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_full_agent_state_event([agent])
    event_json = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))

    with open(events_path, "w") as f:
        f.write(event_json + "\n")
        # Last line: a partial write at EOF (no trailing newline, malformed JSON)
        f.write("incomplete{")

    with capture_loguru(level="WARNING") as log_output:
        tracked = load_base_state_from_history(temp_host_dir)
    assert len(tracked) == 1
    assert tracked[_details_instance_key(agent)].agent_state == "RUNNING"
    assert log_output.getvalue() == ""


def test_acquire_and_release_observe_lock(temp_host_dir: Path) -> None:
    fd = acquire_observe_lock(temp_host_dir)
    assert fd >= 0
    release_observe_lock(fd)


def test_acquire_observe_lock_fails_when_already_held(temp_host_dir: Path) -> None:
    fd = acquire_observe_lock(temp_host_dir)
    try:
        with pytest.raises(ObserveLockError):
            acquire_observe_lock(temp_host_dir)
    finally:
        release_observe_lock(fd)


def test_acquire_observe_lock_succeeds_after_release(temp_host_dir: Path) -> None:
    fd = acquire_observe_lock(temp_host_dir)
    release_observe_lock(fd)

    fd2 = acquire_observe_lock(temp_host_dir)
    release_observe_lock(fd2)


def test_observe_lock_creates_lock_file(temp_host_dir: Path) -> None:
    lock_path = get_observe_lock_path(temp_host_dir)
    assert not lock_path.exists()

    fd = acquire_observe_lock(temp_host_dir)
    assert lock_path.exists()
    release_observe_lock(fd)


def test_separate_dirs_can_lock_independently(tmp_path: Path) -> None:
    """Two different output directories can each hold a lock simultaneously."""
    dir_a = tmp_path / "observer-a"
    dir_a.mkdir()
    dir_b = tmp_path / "observer-b"
    dir_b.mkdir()

    fd_a = acquire_observe_lock(dir_a)
    fd_b = acquire_observe_lock(dir_b)
    release_observe_lock(fd_a)
    release_observe_lock(fd_b)


def test_agent_state_event_serializes_to_valid_json() -> None:
    agent = make_test_agent_details()
    event = make_agent_state_event(agent)
    data = event.model_dump(mode="json")
    json_str = json.dumps(data, separators=(",", ":"))

    parsed = json.loads(json_str)
    assert parsed["type"] == "AGENT_STATE"
    assert parsed["source"] == "mngr/agents"
    assert "agent" in parsed
    assert parsed["agent"]["name"] == "test-agent"


def test_full_agent_state_event_serializes_to_valid_json() -> None:
    agents = [make_test_agent_details(name="a1"), make_test_agent_details(name="a2")]
    event = make_full_agent_state_event(agents)
    data = event.model_dump(mode="json")
    json_str = json.dumps(data, separators=(",", ":"))

    parsed = json.loads(json_str)
    assert parsed["type"] == "AGENTS_FULL_STATE"
    assert len(parsed["agents"]) == 2


def test_agent_state_change_event_serializes_to_valid_json() -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    event = make_agent_state_change_event(agent, "STOPPED", "RUNNING")
    data = event.model_dump(mode="json")
    json_str = json.dumps(data, separators=(",", ":"))

    parsed = json.loads(json_str)
    assert parsed["type"] == "AGENT_STATE_CHANGE"
    assert parsed["source"] == "mngr/agent_states"
    assert parsed["old_state"] == "STOPPED"
    assert parsed["new_state"] == "RUNNING"
    assert parsed["old_host_state"] == "RUNNING"
    assert parsed["new_host_state"] == "RUNNING"
    assert parsed["agent"]["name"] == "test-agent"


def _make_observer(temp_mngr_ctx: MngrContext, noop_binary: str) -> AgentObserver:
    """Create an AgentObserver with events_base_dir derived from the test config."""
    return AgentObserver(
        mngr_ctx=temp_mngr_ctx,
        events_base_dir=get_default_events_base_dir(temp_mngr_ctx.config),
        mngr_binary=noop_binary,
    )


def _make_provider_snapshot_line(
    provider_name: ProviderInstanceName,
    agents: Sequence[DiscoveredAgent] = (),
    hosts: Sequence[DiscoveredHost] = (),
    provider: DiscoveredProvider | None = None,
    error: DiscoveryError | None = None,
    unknown_host_ids: Sequence[HostId] = (),
) -> str:
    """Serialize a per-provider discovery snapshot event to a JSONL line for the discovery stream."""
    now = datetime.now(timezone.utc)
    event = make_provider_discovery_snapshot_event(
        provider_name,
        agents,
        hosts,
        discovery_started_at=now,
        discovery_finished_at=now,
        provider=provider,
        error=error,
        unknown_host_ids=unknown_host_ids,
    )
    return json.dumps(event.model_dump(mode="json"))


def _feed_provider_snapshot(
    observer: AgentObserver,
    provider_name: ProviderInstanceName,
    agents: Sequence[DiscoveredAgent] = (),
    hosts: Sequence[DiscoveredHost] = (),
    provider: DiscoveredProvider | None = None,
    error: DiscoveryError | None = None,
    unknown_host_ids: Sequence[HostId] = (),
) -> None:
    """Feed a per-provider discovery snapshot through the observer's discovery stream handler."""
    line = _make_provider_snapshot_line(
        provider_name,
        agents=agents,
        hosts=hosts,
        provider=provider,
        error=error,
        unknown_host_ids=unknown_host_ids,
    )
    observer._on_discovery_stream_output(line, is_stdout=True)


def test_agent_observer_provider_snapshot_tracks_hosts(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """A per-provider snapshot populates known hosts from its host records and starts activity streams."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    host1 = make_test_discovered_host()
    host2 = make_test_discovered_host()
    agent1 = make_test_discovered_agent()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent1], hosts=[host1, host2])
        assert len(observer._known_hosts) == 2
        assert str(host1.host_id) in observer._known_hosts
        assert str(host2.host_id) in observer._known_hosts
        assert observer._known_hosts[str(host1.host_id)].host_name == host1.host_name
        # Newly-known hosts get activity streams started.
        assert str(host1.host_id) in observer._events_processes
        assert str(host2.host_id) in observer._events_processes


def test_agent_observer_provider_snapshot_removes_stale_hosts(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """A host present in a prior snapshot for the same provider is removed when absent from a new one."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    host_a = make_test_discovered_host()
    host_b = make_test_discovered_host()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[host_a])
        assert str(host_a.host_id) in observer._known_hosts

        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[host_b])
        assert str(host_a.host_id) not in observer._known_hosts
        assert str(host_b.host_id) in observer._known_hosts
        # The dropped host's activity stream is stopped; the new host's is started.
        assert str(host_a.host_id) not in observer._events_processes
        assert str(host_b.host_id) in observer._events_processes


def test_agent_observer_provider_snapshot_scopes_removal_per_provider(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A snapshot for one provider does not remove hosts attributed to a different provider."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    local_host = make_test_discovered_host()
    modal_host = make_test_discovered_host()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[local_host])
        _feed_provider_snapshot(observer, ProviderInstanceName("modal"), hosts=[modal_host])
        assert str(local_host.host_id) in observer._known_hosts
        assert str(modal_host.host_id) in observer._known_hosts

        # A fresh empty snapshot for "modal" only drops modal's host; local's is untouched.
        _feed_provider_snapshot(observer, ProviderInstanceName("modal"), hosts=[])
        assert str(local_host.host_id) in observer._known_hosts
        assert str(modal_host.host_id) not in observer._known_hosts


def test_agent_observer_on_activity_event_queues_host(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that _on_activity_event adds the host to the activity queue."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    observer._on_activity_event('{"type":"SOME_EVENT"}', is_stdout=True, host_id_str="host-123")
    assert observer._activity_queue.qsize() == 1
    assert observer._activity_queue.get_nowait() == "host-123"


def test_agent_observer_on_activity_event_ignores_stderr(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that stderr output is ignored."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    observer._on_activity_event("some stderr", is_stdout=False, host_id_str="host-123")
    assert observer._activity_queue.qsize() == 0


def test_agent_observer_on_activity_event_ignores_empty_lines(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that empty/whitespace lines are ignored."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    observer._on_activity_event("", is_stdout=True, host_id_str="host-123")
    observer._on_activity_event("   \n", is_stdout=True, host_id_str="host-123")
    assert observer._activity_queue.qsize() == 0


def test_agent_observer_emit_agent_state_writes_event_to_file(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that _emit_agent_state writes an AGENT_STATE event to the events file."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(name="observed-agent")

    observer._emit_agent_state(agent)

    events_path = get_observe_events_path(observer.events_base_dir)
    assert events_path.exists()
    lines = events_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENT_STATE"
    assert data["agent"]["name"] == "observed-agent"


def test_agent_observer_emit_agent_state_updates_tracking(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that _emit_agent_state updates the last known state tracking."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details()

    observer._emit_agent_state(agent)

    tracked = observer._last_tracked_state_by_instance[_details_instance_key(agent)]
    assert tracked.agent_state == "RUNNING"
    assert tracked.host_state == "RUNNING"


def test_agent_observer_emit_agent_state_emits_state_change_for_new_agent(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _emit_agent_state emits a state change event for a newly seen agent."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(name="new-agent", state=AgentLifecycleState.RUNNING)

    observer._emit_agent_state(agent)

    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert states_path.exists()
    lines = states_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_state"] is None
    assert data["new_state"] == "RUNNING"
    assert data["agent_name"] == "new-agent"


def test_agent_observer_emit_agent_state_no_state_change_when_same_state(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that no state change event is emitted when the lifecycle state field is the same."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)

    # First emit triggers state change (None -> RUNNING)
    observer._emit_agent_state(agent)
    # Second emit with same state should not add another state change
    observer._emit_agent_state(agent)

    # Only the initial state change should be emitted (None -> RUNNING), not a duplicate
    states_path = get_agent_states_events_path(observer.events_base_dir)
    lines = states_path.read_text().strip().splitlines()
    assert len(lines) == 1


def test_agent_observer_emit_agent_state_detects_state_transition(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _emit_agent_state emits a state change when state transitions from a known value."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent_running = make_test_agent_details(name="transitioning", state=AgentLifecycleState.RUNNING)

    # First emit: None -> RUNNING
    observer._emit_agent_state(agent_running)

    # Second emit with a different state: RUNNING -> STOPPED
    agent_stopped = make_test_agent_details(name="transitioning", state=AgentLifecycleState.STOPPED)
    observer._last_tracked_state_by_instance[_details_instance_key(agent_stopped)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )
    observer._emit_agent_state(agent_stopped)

    states_path = get_agent_states_events_path(observer.events_base_dir)
    lines = states_path.read_text().strip().splitlines()
    assert len(lines) == 2

    # Second event should capture the RUNNING -> STOPPED transition
    data = json.loads(lines[1])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_state"] == "RUNNING"
    assert data["new_state"] == "STOPPED"
    assert data["old_host_state"] == "RUNNING"
    assert data["new_host_state"] == "RUNNING"
    assert data["agent_name"] == "transitioning"


def test_agent_observer_stop_sets_stop_event(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that stop() signals the observer to halt."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    assert not observer._stop_event.is_set()
    observer.stop()
    assert observer._stop_event.is_set()


def test_agent_observer_on_discovery_stream_output_ignores_non_stdout(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that stderr output from the discovery stream is ignored."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    observer._on_discovery_stream_output("some error message", is_stdout=False)
    assert len(observer._known_hosts) == 0


def test_agent_observer_on_discovery_stream_output_warns_on_invalid_json(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Invalid JSON on the discovery stream is skipped with a warning; one bad line must not kill the stream."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    with capture_loguru("WARNING") as captured:
        observer._on_discovery_stream_output("not valid json at all", is_stdout=True)
    assert "Failed to parse discovery line" in captured.getvalue()
    assert len(observer._known_hosts) == 0


def test_agent_observer_do_full_state_snapshot_writes_event(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Verify that _do_full_state_snapshot writes an AGENTS_FULL_STATE event."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)

    observer._do_full_state_snapshot()

    events_path = get_observe_events_path(observer.events_base_dir)
    assert events_path.exists()
    lines = events_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENTS_FULL_STATE"


def test_agent_observer_process_snapshot_agents_emits_state_changes(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _process_snapshot_agents detects state field changes and emits to agent_states."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(name="snapshot-agent", state=AgentLifecycleState.STOPPED)

    # Pre-populate with a different state to simulate a transition
    observer._last_tracked_state_by_instance[_details_instance_key(agent)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )

    observer._process_snapshot_agents([agent])

    # Should have written a full state event
    events_path = get_observe_events_path(observer.events_base_dir)
    agents_lines = events_path.read_text().strip().splitlines()
    assert len(agents_lines) == 1
    assert json.loads(agents_lines[0])["type"] == "AGENTS_FULL_STATE"

    # Should have emitted a state change event (RUNNING -> STOPPED)
    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert states_path.exists()
    states_lines = states_path.read_text().strip().splitlines()
    assert len(states_lines) == 1
    data = json.loads(states_lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_state"] == "RUNNING"
    assert data["new_state"] == "STOPPED"
    assert data["agent_name"] == "snapshot-agent"


def test_agent_observer_process_snapshot_agents_no_change_when_same_state(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _process_snapshot_agents does not emit a state change when state is unchanged."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(name="stable-agent", state=AgentLifecycleState.RUNNING)

    # Pre-populate with the same agent and host state
    observer._last_tracked_state_by_instance[_details_instance_key(agent)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )

    observer._process_snapshot_agents([agent])

    # Full state event should still be written
    events_path = get_observe_events_path(observer.events_base_dir)
    agents_lines = events_path.read_text().strip().splitlines()
    assert len(agents_lines) == 1

    # No state change event should be written
    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert not states_path.exists()


def test_agent_observer_emit_state_change_writes_to_agent_states_stream(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _emit_state_change writes an AGENT_STATE_CHANGE event to the agent_states file."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(name="transitioning-agent", state=AgentLifecycleState.STOPPED)

    observer._emit_state_change(agent, "RUNNING", "RUNNING")

    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert states_path.exists()
    lines = states_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_state"] == "RUNNING"
    assert data["new_state"] == "STOPPED"
    assert data["old_host_state"] == "RUNNING"
    assert data["new_host_state"] == "RUNNING"
    assert data["agent_name"] == "transitioning-agent"


def test_agent_observer_emit_agent_state_detects_host_state_change(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that a state change event is emitted when host state changes but agent state stays the same."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(
        name="host-changing", state=AgentLifecycleState.RUNNING, host_state=HostState.PAUSED
    )

    # Pre-populate: agent was RUNNING on a RUNNING host
    observer._last_tracked_state_by_instance[_details_instance_key(agent)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )

    observer._emit_agent_state(agent)

    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert states_path.exists()
    lines = states_path.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_state"] == "RUNNING"
    assert data["new_state"] == "RUNNING"
    assert data["old_host_state"] == "RUNNING"
    assert data["new_host_state"] == "PAUSED"


def test_agent_observer_process_snapshot_agents_detects_host_state_change(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Verify that _process_snapshot_agents detects host state changes and emits to agent_states."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_agent_details(
        name="host-transition-agent", state=AgentLifecycleState.RUNNING, host_state=HostState.PAUSED
    )

    # Pre-populate: same agent state, different host state
    observer._last_tracked_state_by_instance[_details_instance_key(agent)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )

    observer._process_snapshot_agents([agent])

    states_path = get_agent_states_events_path(observer.events_base_dir)
    assert states_path.exists()
    states_lines = states_path.read_text().strip().splitlines()
    assert len(states_lines) == 1
    data = json.loads(states_lines[0])
    assert data["type"] == "AGENT_STATE_CHANGE"
    assert data["old_host_state"] == "RUNNING"
    assert data["new_host_state"] == "PAUSED"
    assert data["old_state"] == "RUNNING"
    assert data["new_state"] == "RUNNING"


def test_agent_observer_on_discovery_stream_output_handles_host_destroyed(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A HostDestroyedEvent on the discovery stream removes the host and stops its activity stream."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    host = make_test_discovered_host()

    with observer._concurrency_group:
        # Populate known_hosts (and start the activity stream) via a per-provider snapshot.
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[host])
        assert str(host.host_id) in observer._known_hosts
        assert str(host.host_id) in observer._events_processes

        # Feed a serialized HostDestroyedEvent through _on_discovery_stream_output.
        timestamp, event_id = _make_envelope_fields()
        destroyed_event = HostDestroyedEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            host_id=host.host_id,
            agent_ids=(),
        )
        line = json.dumps(destroyed_event.model_dump(mode="json"), separators=(",", ":"))
        observer._on_discovery_stream_output(line, is_stdout=True)
        assert str(host.host_id) not in observer._known_hosts
        assert str(host.host_id) not in observer._events_processes


def test_agent_observer_does_not_stream_activity_from_a_host_a_snapshot_lists_as_destroyed(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A provider re-listing a destroyed host for its persistence window must not restart its stream."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    host = make_test_discovered_host()
    destroyed_host = host.model_copy_update(to_update(host.field_ref().host_state, HostState.DESTROYED))

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[host])
        assert str(host.host_id) in observer._events_processes

        _feed_provider_snapshot(observer, ProviderInstanceName("local"), hosts=[destroyed_host])
        assert str(host.host_id) not in observer._known_hosts
        assert str(host.host_id) not in observer._events_processes


def _make_provider(name: str) -> DiscoveredProvider:
    return make_discovered_provider(
        ProviderInstanceName(name),
        ProviderInstanceConfig(backend=ProviderBackendName("docker"), is_enabled=True),
    )


def test_make_unknown_agent_details_sets_state_unknown_and_preserves_identity() -> None:
    """Synthetic UNKNOWN AgentDetails keeps name/type/id but flips state + host.state to UNKNOWN."""
    original = make_test_agent_details(name="ghost-agent", state=AgentLifecycleState.RUNNING)
    unknown = _make_unknown_agent_details(original)

    assert unknown.id == original.id
    assert unknown.name == original.name
    assert unknown.type == original.type
    assert unknown.work_dir == original.work_dir
    assert unknown.host.id == original.host.id
    assert unknown.host.name == original.host.name
    assert unknown.host.provider_name == original.host.provider_name
    # Both states flip to UNKNOWN
    assert unknown.state == AgentLifecycleState.UNKNOWN
    assert unknown.host.state == HostState.UNKNOWN


def test_agent_observer_errored_provider_snapshot_records_errored_providers(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A per-provider snapshot carrying an error populates _currently_errored_providers and wakes the loop."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    errored = ProviderInstanceName("modal")

    with observer._concurrency_group:
        # A healthy provider snapshot establishes "local" as a known provider.
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), provider=_make_provider("local"))
        assert not observer._snapshot_trigger.is_set()

        # An errored provider snapshot records the error and wakes the periodic loop.
        _feed_provider_snapshot(
            observer,
            errored,
            error=DiscoveryError(
                type_name="ImbueCloudAuthError",
                message="token missing",
                provider_name=errored,
            ),
        )
        assert observer._currently_errored_providers == {errored}
        assert observer._known_provider_names == {ProviderInstanceName("local"), errored}
        # Trigger should fire so the periodic loop wakes early.
        assert observer._snapshot_trigger.is_set()


def test_agent_observer_discovery_error_event_with_provider_name_adds_to_errored_set(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A DiscoveryErrorEvent with provider_name adds it to the errored set and triggers a snapshot."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    timestamp, event_id = _make_envelope_fields()
    event = DiscoveryErrorEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        error_type="ImbueCloudAuthError",
        error_message="auth failed",
        source_name="modal-prod",
        provider_name="modal-prod",
    )

    with observer._concurrency_group:
        line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
        observer._on_discovery_stream_output(line, is_stdout=True)
        assert ProviderInstanceName("modal-prod") in observer._currently_errored_providers
        assert observer._snapshot_trigger.is_set()


def test_process_snapshot_agents_emits_unknown_when_provider_errored(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A previously-observed agent on an errored provider becomes UNKNOWN, not dropped."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    provider = ProviderInstanceName("modal")
    agent = make_test_agent_details(
        name="ghost",
        state=AgentLifecycleState.RUNNING,
        provider_name=provider,
    )

    with observer._concurrency_group:
        # First snapshot: agent observed
        observer._process_snapshot_agents([agent])
        # Mark provider as errored, then run snapshot with empty agent list
        observer._currently_errored_providers = {provider}
        observer._known_provider_names = {provider}
        observer._process_snapshot_agents([])

    # The full state event written for the second poll should contain a synthetic UNKNOWN
    events_path = get_observe_events_path(observer.events_base_dir)
    lines = events_path.read_text().strip().splitlines()
    # There should be exactly two FULL state events (one per call)
    assert len(lines) == 2
    second_event = json.loads(lines[1])
    assert second_event["type"] == "AGENTS_FULL_STATE"
    assert len(second_event["agents"]) == 1
    assert second_event["agents"][0]["state"] == "UNKNOWN"
    assert second_event["agents"][0]["host"]["state"] == "UNKNOWN"
    assert second_event["agents"][0]["id"] == str(agent.id)

    # A state change event should also have been emitted: RUNNING -> UNKNOWN
    states_path = get_agent_states_events_path(observer.events_base_dir)
    state_lines = states_path.read_text().strip().splitlines()
    transitions = [json.loads(line) for line in state_lines]
    assert any(
        t["old_state"] == "RUNNING" and t["new_state"] == "UNKNOWN" and t["agent_id"] == str(agent.id)
        for t in transitions
    )


def test_process_snapshot_agents_drops_agent_when_provider_removed_from_config(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """If a previously-observed agent's provider is no longer in _known_provider_names, drop it."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    provider = ProviderInstanceName("modal")
    agent = make_test_agent_details(
        name="config-removed",
        state=AgentLifecycleState.RUNNING,
        provider_name=provider,
    )

    with observer._concurrency_group:
        observer._process_snapshot_agents([agent])
        assert _details_instance_key(agent) in observer._last_known_details_by_instance
        # Provider no longer in known set; not in errored set either
        observer._known_provider_names = {ProviderInstanceName("local")}
        observer._currently_errored_providers = set()
        observer._process_snapshot_agents([])

    assert _details_instance_key(agent) not in observer._last_known_details_by_instance
    assert _details_instance_key(agent) not in observer._last_tracked_state_by_instance


def test_process_snapshot_agents_drops_agent_when_provider_healthy_and_agent_absent(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A previously-observed agent whose provider is healthy but who's missing from the listing is dropped (implicit destroy)."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    provider = ProviderInstanceName("local")
    agent = make_test_agent_details(
        name="implicit-destroyed",
        state=AgentLifecycleState.RUNNING,
        provider_name=provider,
    )

    with observer._concurrency_group:
        observer._process_snapshot_agents([agent])
        # Healthy provider, agent not in listing
        observer._known_provider_names = {provider}
        observer._currently_errored_providers = set()
        observer._process_snapshot_agents([])

    assert _details_instance_key(agent) not in observer._last_known_details_by_instance


def test_process_snapshot_agents_unknown_is_sticky_until_reappearance(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """An UNKNOWN agent leaves UNKNOWN only when it reappears in a snapshot."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    provider = ProviderInstanceName("modal")
    running_agent = make_test_agent_details(
        name="resurrecting",
        state=AgentLifecycleState.RUNNING,
        provider_name=provider,
    )

    with observer._concurrency_group:
        # Observe agent
        observer._process_snapshot_agents([running_agent])
        # Provider errors -- agent goes UNKNOWN
        observer._currently_errored_providers = {provider}
        observer._known_provider_names = {provider}
        observer._process_snapshot_agents([])
        assert (
            observer._last_known_details_by_instance[_details_instance_key(running_agent)].state
            == AgentLifecycleState.UNKNOWN
        )
        # Provider stays errored; agent stays UNKNOWN (sticky)
        observer._process_snapshot_agents([])
        assert (
            observer._last_known_details_by_instance[_details_instance_key(running_agent)].state
            == AgentLifecycleState.UNKNOWN
        )

        # Provider recovers and agent reappears
        observer._currently_errored_providers = set()
        observer._process_snapshot_agents([running_agent])
        assert (
            observer._last_known_details_by_instance[_details_instance_key(running_agent)].state
            == AgentLifecycleState.RUNNING
        )


def test_process_snapshot_agents_unknown_scoped_to_errored_provider(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """Only agents on a currently-errored provider go UNKNOWN; a healthy provider's absent agent is dropped."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    errored_provider = ProviderInstanceName("modal")
    healthy_provider = ProviderInstanceName("local")
    errored_agent = make_test_agent_details(name="errored", provider_name=errored_provider)
    healthy_agent = make_test_agent_details(name="healthy", provider_name=healthy_provider)

    with observer._concurrency_group:
        observer._process_snapshot_agents([errored_agent, healthy_agent])
        # Only "modal" is errored this poll; both providers remain configured.
        observer._currently_errored_providers = {errored_provider}
        observer._known_provider_names = {errored_provider, healthy_provider}
        observer._process_snapshot_agents([])

    # The errored provider's agent is retained as UNKNOWN.
    assert (
        observer._last_known_details_by_instance[_details_instance_key(errored_agent)].state
        == AgentLifecycleState.UNKNOWN
    )
    # The healthy provider's absent agent is dropped (implicit destroy).
    assert _details_instance_key(healthy_agent) not in observer._last_known_details_by_instance


def test_parse_observe_event_line_round_trips_agent_state() -> None:
    agent = make_test_agent_details(name="parsed")
    line = json.dumps(make_agent_state_event(agent).model_dump(mode="json"))
    parsed = parse_observe_event_line(line)
    assert isinstance(parsed, AgentStateEvent)
    assert parsed.agent.name == "parsed"


def test_parse_observe_event_line_round_trips_an_agents_background_tasks() -> None:
    background_task = BackgroundTask(
        name="task-abc",
        kind=BackgroundTaskKind.SUBAGENT,
        native_type="cloud session",
        started_at=datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc),
        last_seen_at=datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
    )
    agent = make_test_agent_details(
        name="busy", state=AgentLifecycleState.RUNNING_BACKGROUND, background_tasks=(background_task,)
    )
    line = json.dumps(make_agent_state_event(agent).model_dump(mode="json"))
    parsed = parse_observe_event_line(line)
    assert isinstance(parsed, AgentStateEvent)
    assert parsed.agent.background_tasks == (background_task,)


def _full_state_line_with_retired_leases_keys() -> str:
    """A snapshot line whose two agent rows carry `leases`, one empty and one holding a lease."""
    idle = make_test_agent_details(name="idle", state=AgentLifecycleState.WAITING)
    busy = make_test_agent_details(name="busy", state=AgentLifecycleState.RUNNING_BACKGROUND)
    snapshot = make_full_agent_state_event([idle, busy]).model_dump(mode="json")
    snapshot["agents"] = [
        make_agent_row_with_retired_leases_key(idle, []),
        make_agent_row_with_retired_leases_key(
            busy, [{"name": "task-bq27e8h2p", "expires_at": "2026-11-17T08:16:15.664387Z"}]
        ),
    ]
    return json.dumps(snapshot, separators=(",", ":"))


def test_parse_observe_event_line_accepts_agent_rows_carrying_the_retired_leases_key() -> None:
    parsed = parse_observe_event_line(_full_state_line_with_retired_leases_keys())

    assert isinstance(parsed, FullAgentStateEvent)
    assert [(agent.name, agent.state, agent.background_tasks) for agent in parsed.agents] == [
        ("idle", AgentLifecycleState.WAITING, ()),
        ("busy", AgentLifecycleState.RUNNING_BACKGROUND, ()),
    ]


def test_parse_observe_event_line_round_trips_full_state() -> None:
    agents = [make_test_agent_details(name="a"), make_test_agent_details(name="b")]
    line = json.dumps(make_full_agent_state_event(agents).model_dump(mode="json"))
    parsed = parse_observe_event_line(line)
    assert isinstance(parsed, FullAgentStateEvent)
    assert {a.name for a in parsed.agents} == {"a", "b"}


def test_parse_observe_event_line_round_trips_agent_removed() -> None:
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    event = make_agent_removed_event(agent_id, AgentName("gone"), host_id)
    line = json.dumps(event.model_dump(mode="json"))
    parsed = parse_observe_event_line(line)
    assert isinstance(parsed, AgentRemovedEvent)
    assert parsed.agent_id == agent_id
    assert parsed.agent_name == "gone"
    assert parsed.host_id == host_id


def test_parse_observe_event_line_returns_none_for_state_change_and_unknown() -> None:
    # AGENT_STATE_CHANGE lives on the separate agent_states stream and is not part
    # of the agents stream; an unknown/forward-compatible type is also ignored.
    agent = make_test_agent_details()
    change_line = json.dumps(make_agent_state_change_event(agent, None, None).model_dump(mode="json"))
    assert parse_observe_event_line(change_line) is None
    assert parse_observe_event_line('{"type":"SOMETHING_NEW"}') is None
    assert parse_observe_event_line("   ") is None


def _make_observer_with_sink(
    temp_mngr_ctx: MngrContext, noop_binary: str, sink_events: list[EventEnvelope]
) -> AgentObserver:
    return AgentObserver(
        mngr_ctx=temp_mngr_ctx,
        events_base_dir=get_default_events_base_dir(temp_mngr_ctx.config),
        mngr_binary=noop_binary,
        agents_event_sink=sink_events.append,
    )


def test_agents_event_sink_receives_only_agents_stream_events(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """The sink gets AGENT_STATE but not the AGENT_STATE_CHANGE (which is on the agent_states stream)."""
    sink_events: list[EventEnvelope] = []
    observer = _make_observer_with_sink(temp_mngr_ctx, noop_binary, sink_events)
    agent = make_test_agent_details(name="streamed", state=AgentLifecycleState.RUNNING)

    # This emit also writes an AGENT_STATE_CHANGE (None -> RUNNING) to the agent_states
    # stream, which must NOT reach the agents-stream sink.
    observer._emit_agent_state(agent)

    assert [e.type for e in sink_events] == [ObserveEventType.AGENT_STATE]
    assert isinstance(sink_events[0], AgentStateEvent)
    assert sink_events[0].agent.name == "streamed"


def test_agents_event_sink_receives_full_state_and_removed_events(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A snapshot forwards AGENTS_FULL_STATE, and a discovery removal forwards AGENT_REMOVED."""
    sink_events: list[EventEnvelope] = []
    observer = _make_observer_with_sink(temp_mngr_ctx, noop_binary, sink_events)
    agent = make_test_discovered_agent()

    with observer._concurrency_group:
        observer._process_snapshot_agents([])
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[])

    forwarded_types = [e.type for e in sink_events]
    assert ObserveEventType.AGENTS_FULL_STATE in forwarded_types
    assert ObserveEventType.AGENT_REMOVED in forwarded_types


def test_no_sink_does_not_error(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """With no sink (the default), emitting still writes the file and does not raise."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    observer._emit_agent_state(make_test_agent_details(name="silent"))
    assert get_observe_events_path(observer.events_base_dir).exists()


def _rotated_observe_event_files(events_base_dir: Path) -> list[Path]:
    return sorted(get_observe_events_dir(events_base_dir).glob("events.jsonl.*"))


def _observe_event_types_in(path: Path) -> list[str]:
    return [json.loads(line)["type"] for line in path.read_text().splitlines()]


def _make_observer_rotating_at_every_snapshot(temp_mngr_ctx: MngrContext, noop_binary: str) -> AgentObserver:
    return AgentObserver(
        mngr_ctx=temp_mngr_ctx,
        events_base_dir=get_default_events_base_dir(temp_mngr_ctx.config),
        mngr_binary=noop_binary,
        events_file_rotation_bytes=1,
    )


def test_an_oversized_agents_file_rotates_only_at_a_snapshot(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Per-agent events never rotate the file; the next snapshot does, and it opens the new file."""
    observer = _make_observer_rotating_at_every_snapshot(temp_mngr_ctx, noop_binary)
    events_path = get_observe_events_path(observer.events_base_dir)
    stale = make_test_agent_details(name="rotated-away", state=AgentLifecycleState.STOPPED)
    observer._emit_observe_event(make_full_agent_state_event([stale]))
    observer._emit_observe_event(make_agent_state_event(stale))
    observer._emit_observe_event(make_agent_state_event(stale))
    assert _rotated_observe_event_files(observer.events_base_dir) == []

    current = make_test_agent_details(name="after-rotation", state=AgentLifecycleState.RUNNING)
    observer._emit_observe_event(make_full_agent_state_event([current]))

    rotated_files = _rotated_observe_event_files(observer.events_base_dir)
    assert len(rotated_files) == 1
    assert _observe_event_types_in(rotated_files[0]) == [
        ObserveEventType.AGENTS_FULL_STATE,
        ObserveEventType.AGENT_STATE,
        ObserveEventType.AGENT_STATE,
    ]
    assert _observe_event_types_in(events_path) == [ObserveEventType.AGENTS_FULL_STATE]
    tracked = load_base_state_from_history(observer.events_base_dir)
    assert {key: state.agent_state for key, state in tracked.items()} == {_details_instance_key(current): "RUNNING"}


def test_rotating_the_agents_file_keeps_only_the_newest_rotated_file(temp_host_dir: Path) -> None:
    """An oversized file is rotated away, then deleted at the rotation after that."""
    events_path = get_observe_events_path(temp_host_dir)
    for generation in range(3):
        agent = make_test_agent_details(name=f"generation-{generation}")
        append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
        rotate_observe_events_if_over(temp_host_dir, max_file_size_bytes=1)
        assert not events_path.exists()

    rotated_files = _rotated_observe_event_files(temp_host_dir)
    assert len(rotated_files) == 1
    kept = parse_observe_event_line(rotated_files[0].read_text().strip())
    assert isinstance(kept, FullAgentStateEvent)
    assert [agent.name for agent in kept.agents] == ["generation-2"]


def test_rotating_leaves_an_agents_file_under_the_limit_in_place(temp_host_dir: Path) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    append_observe_event(temp_host_dir, make_full_agent_state_event([make_test_agent_details()]))
    size_before = events_path.stat().st_size

    rotate_observe_events_if_over(temp_host_dir, max_file_size_bytes=size_before + 1)

    assert events_path.stat().st_size == size_before
    assert _rotated_observe_event_files(temp_host_dir) == []


def _emit_history_longer_than_a_fresh_file(observer: AgentObserver) -> int:
    """Emit a snapshot plus updates and return how many lines that is.

    The updates make this file longer than the one a rotation starts, which is what lets a
    follower's size check read the rotation as a shrink.
    """
    before = make_test_agent_details(name="before-rotation", state=AgentLifecycleState.RUNNING)
    observer._emit_observe_event(make_full_agent_state_event([before]))
    update_count = 4
    for _ in range(update_count):
        observer._emit_observe_event(make_agent_state_event(before))
    return 1 + update_count


def _snapshot_agent_names(line: str) -> list[str]:
    event = parse_observe_event_line(line)
    assert isinstance(event, FullAgentStateEvent)
    return [agent.name for agent in event.agents]


def test_follower_continues_from_the_snapshot_that_opens_a_rotated_in_file(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A rotation looks like a shrink to the follower, which re-seeds on the new file's opening snapshot."""
    observer = _make_observer_rotating_at_every_snapshot(temp_mngr_ctx, noop_binary)
    events_base_dir = observer.events_base_dir
    history_line_count = _emit_history_longer_than_a_fresh_file(observer)

    seen: list[str] = []
    with _observer_holding_the_lock(events_base_dir):
        follower = ObserveEventFollower(events_base_dir=events_base_dir, on_line=seen.append)
        follower.poll_once()
        assert len(seen) == history_line_count

        after = make_test_agent_details(name="after-rotation", state=AgentLifecycleState.RUNNING)
        observer._emit_observe_event(make_full_agent_state_event([after]))
        later = make_test_agent_details(name="later-update", state=AgentLifecycleState.WAITING)
        observer._emit_observe_event(make_agent_state_event(later))
        follower.poll_once()

    assert len(_rotated_observe_event_files(events_base_dir)) == 1
    new_lines = seen[history_line_count:]
    assert len(new_lines) == 2
    assert _snapshot_agent_names(new_lines[0]) == ["after-rotation"]
    update_event = parse_observe_event_line(new_lines[1])
    assert isinstance(update_event, AgentStateEvent)
    assert update_event.agent.name == "later-update"


def test_follower_waits_out_a_rotation_whose_opening_snapshot_has_not_landed(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """A poll between the rename and the new file's first append finds no file; the follower stays healthy."""
    observer = _make_observer_rotating_at_every_snapshot(temp_mngr_ctx, noop_binary)
    events_base_dir = observer.events_base_dir
    history_line_count = _emit_history_longer_than_a_fresh_file(observer)

    seen: list[str] = []
    with _observer_holding_the_lock(events_base_dir):
        follower = ObserveEventFollower(events_base_dir=events_base_dir, on_line=seen.append)
        follower.poll_once()
        assert len(seen) == history_line_count

        rotate_observe_events_if_over(events_base_dir, max_file_size_bytes=1)
        follower.poll_once()
        assert len(seen) == history_line_count
        assert follower.failure_detail() is None

        after = make_test_agent_details(name="after-rotation", state=AgentLifecycleState.RUNNING)
        observer._emit_observe_event(make_full_agent_state_event([after]))
        follower.poll_once()

    new_lines = seen[history_line_count:]
    assert len(new_lines) == 1
    assert _snapshot_agent_names(new_lines[0]) == ["after-rotation"]


def test_discovery_added_agent_enqueues_its_host_for_reprobe(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """A newly discovered agent enqueues its host so the observer re-probes and emits real state."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_discovered_agent()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])

    queued_hosts = _drain_activity_queue(observer)
    assert str(agent.host_id) in queued_hosts


def test_discovery_removed_agent_emits_agent_removed_and_drops_tracking(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """An agent absent from a later snapshot for its provider yields an AGENT_REMOVED event."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_discovered_agent()
    # Seed per-agent tracking so we can assert it is dropped on removal.
    observer._last_tracked_state_by_instance[str(agent.instance_key)] = _TrackedState(
        agent_state="RUNNING", host_state="RUNNING"
    )

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[])

    events_path = get_observe_events_path(observer.events_base_dir)
    removed = [
        data
        for line in events_path.read_text().splitlines()
        if line.strip()
        for data in [json.loads(line)]
        if data["type"] == "AGENT_REMOVED"
    ]
    assert len(removed) == 1
    assert removed[0]["agent_id"] == str(agent.agent_id)
    assert removed[0]["agent_name"] == str(agent.agent_name)
    assert removed[0]["host_id"] == str(agent.host_id)
    assert str(agent.instance_key) not in observer._last_tracked_state_by_instance


def _listed_details_of(agent: DiscoveredAgent) -> AgentDetails:
    """What a host listing reports for a discovered agent's instance: the agent, stopped by its destroy."""
    details = make_test_agent_details(
        name=str(agent.agent_name), host_id=agent.host_id, state=AgentLifecycleState.STOPPED
    )
    return details.model_copy_update(to_update(details.field_ref().id, agent.agent_id))


def _agents_stream_events_naming(observer: AgentObserver, agent_id: AgentId) -> list[str]:
    """The agents-stream event types that carry ``agent_id``, in the order they were written."""
    types: list[str] = []
    for line in get_observe_events_path(observer.events_base_dir).read_text().splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        named_ids = {data.get("agent_id"), (data.get("agent") or {}).get("id")}
        named_ids.update(listed["id"] for listed in data.get("agents", ()))
        if str(agent_id) in named_ids:
            types.append(data["type"])
    return types


@pytest.mark.parametrize(
    "emit_listing",
    [AgentObserver._emit_listed_agent_states, AgentObserver._process_listed_snapshot],
    ids=["host_reprobe", "full_snapshot"],
)
def test_a_listing_begun_before_an_agent_was_removed_does_not_bring_it_back(
    emit_listing: Callable[[AgentObserver, Sequence[AgentDetails], int], None],
    temp_mngr_ctx: MngrContext,
    noop_binary: str,
) -> None:
    """A destroy kills the agent's process, whose PID watcher re-probes the host; that listing (or a
    periodic full one) can read the agent before its state dir is gone and finish after the discovery
    stream removed it. Emitting what it read would announce the destroyed agent again, after its
    AGENT_REMOVED."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_discovered_agent()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])
        with observer._listing() as listing_start:
            _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[])
            emit_listing(observer, [_listed_details_of(agent)], listing_start)

    assert _agents_stream_events_naming(observer, agent.agent_id) == ["AGENT_REMOVED"]
    assert not get_agent_states_events_path(observer.events_base_dir).exists()
    assert str(agent.instance_key) not in observer._last_tracked_state_by_instance


def test_a_listing_still_open_when_an_overlapping_one_closes_still_drops_the_removed_agent(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """The activity worker's host re-probe and the snapshot loop's full listing overlap; the one that
    finishes first must not take the removal record the other still needs."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_discovered_agent()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])
        with observer._listing() as still_open_listing_start:
            with observer._listing():
                _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[])
            observer._emit_listed_agent_states([_listed_details_of(agent)], still_open_listing_start)

    assert _agents_stream_events_naming(observer, agent.agent_id) == ["AGENT_REMOVED"]


def test_an_agent_listed_after_its_removal_is_emitted(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Only a listing already under way when the removal landed is stale: one begun afterwards that
    still finds the agent is reporting a real agent, and must emit it."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    agent = make_test_discovered_agent()

    with observer._concurrency_group:
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[agent])
        _feed_provider_snapshot(observer, ProviderInstanceName("local"), agents=[])
        with observer._listing() as listing_start:
            observer._emit_listed_agent_states([_listed_details_of(agent)], listing_start)

    assert _agents_stream_events_naming(observer, agent.agent_id) == ["AGENT_REMOVED", "AGENT_STATE"]


def test_the_activity_worker_re_reads_the_host_of_an_agent_listed_starting_at_most_once_per_poll(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    starting_agent = make_test_agent_details(state=AgentLifecycleState.STARTING)
    host_ids_by_pass: list[set[str]] = []

    for _ in range(2):
        observer._emit_agent_state(starting_agent)
        host_ids_by_pass.append(observer._take_starting_host_ids_due_for_reread())

    assert host_ids_by_pass == [{str(starting_agent.host.id)}, set()]


def test_the_activity_worker_stops_re_reading_a_host_once_a_listing_of_it_reads_no_starting_agent(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    starting_agent = make_test_agent_details(state=AgentLifecycleState.STARTING)
    host_ids_by_pass: list[set[str]] = []

    with observer._concurrency_group:
        _feed_provider_snapshot(
            observer,
            ProviderInstanceName("local"),
            hosts=[
                DiscoveredHost(
                    host_id=starting_agent.host.id,
                    host_name=HostName(starting_agent.host.name),
                    provider_name=ProviderInstanceName("local"),
                )
            ],
        )
        observer._emit_agent_state(starting_agent)
        for _ in range(2):
            observer._last_starting_reread_monotonic = float("-inf")
            host_ids = observer._take_starting_host_ids_due_for_reread()
            host_ids_by_pass.append(host_ids)
            for host_id_str in host_ids:
                observer._fetch_and_emit_agent_state_for_host(host_id_str)

    assert host_ids_by_pass == [{str(starting_agent.host.id)}, set()]


def _drain_activity_queue(observer: AgentObserver) -> set[str]:
    """Return every host id currently queued, draining the queue."""
    drained: set[str] = set()
    while not observer._activity_queue.empty():
        try:
            drained.add(observer._activity_queue.get_nowait())
        except queue.Empty:
            break
    return drained


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    """Start a long-lived child process to be watched by PID, killed by the test."""
    return subprocess.Popen(["sleep", "60"])


@contextmanager
def _running_process_exit_watch(observer: AgentObserver) -> Generator[None, None, None]:
    """Run the observer's concurrency group, closing its process exit watch before the group exits."""
    with observer._concurrency_group:
        try:
            yield
        finally:
            observer._close_all_watchers()


def test_reconcile_watcher_opens_replaces_and_closes(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """The watch opens on first sighting, follows a PID change, and closes once the agent has exited.

    A live reading without a PID (the host's process table could not be read) keeps the watch.
    """
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    proc_a = _spawn_sleeper()
    proc_b = _spawn_sleeper()
    host_id = HostId.generate()
    try:
        with _running_process_exit_watch(observer):
            agent_a = make_test_agent_details(name="watched", host_id=host_id, pid=proc_a.pid)
            instance_key_str = _details_instance_key(agent_a)
            # First sighting watches proc_a.
            observer._reconcile_watcher_for_agent(agent_a)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) == proc_a.pid

            # PID changed: the watch follows the new process.
            agent_b = agent_a.model_copy_update(to_update(agent_a.field_ref().pid, proc_b.pid))
            observer._reconcile_watcher_for_agent(agent_b)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) == proc_b.pid

            observer._reconcile_watcher_for_agent(agent_a.model_copy_update(to_update(agent_a.field_ref().pid, None)))
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) == proc_b.pid

            observer._reconcile_watcher_for_agent(
                agent_a.model_copy_update(
                    to_update(agent_a.field_ref().state, AgentLifecycleState.DONE),
                    to_update(agent_a.field_ref().pid, None),
                )
            )
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) is None
    finally:
        for proc in (proc_a, proc_b):
            proc.terminate()
            proc.wait()


def test_reconcile_watcher_skips_remote_agents(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """A remote agent is never watched, even though it carries a pid.

    The PID is in the remote host's namespace; watching it here would bind to an
    unrelated same-numbered local process. A remote sighting also closes any
    watch left over from when the agent was local.
    """
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    proc = _spawn_sleeper()
    try:
        with _running_process_exit_watch(observer):
            local_agent = make_test_agent_details(name="roaming", pid=proc.pid)
            remote_host = local_agent.host.model_copy_update(
                to_update(local_agent.host.field_ref().provider_name, ProviderInstanceName("modal"))
            )
            remote_agent = local_agent.model_copy_update(to_update(local_agent.field_ref().host, remote_host))
            instance_key_str = _details_instance_key(local_agent)
            # A remote agent carrying a pid is not watched.
            observer._reconcile_watcher_for_agent(remote_agent)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) is None

            # A remote sighting closes a watch opened while the agent was local.
            observer._reconcile_watcher_for_agent(local_agent)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) == proc.pid
            observer._reconcile_watcher_for_agent(remote_agent)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) is None
    finally:
        proc.terminate()
        proc.wait()


def test_unknown_reading_is_emitted_and_keeps_watching_the_live_process(
    temp_mngr_ctx: MngrContext, noop_binary: str
) -> None:
    """An UNKNOWN reading is reported as such, but is no evidence the watched process exited."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    proc = _spawn_sleeper()
    try:
        with _running_process_exit_watch(observer):
            waiting_agent = make_test_agent_details(name="loaded", state=AgentLifecycleState.WAITING, pid=proc.pid)
            unknown_agent = waiting_agent.model_copy_update(
                to_update(waiting_agent.field_ref().state, AgentLifecycleState.UNKNOWN),
                to_update(waiting_agent.field_ref().pid, None),
            )
            instance_key_str = _details_instance_key(waiting_agent)

            observer._emit_agent_state(waiting_agent)
            observer._emit_agent_state(unknown_agent)
            assert observer._get_process_exit_watch().watched_pid(instance_key_str) == proc.pid
            observer._emit_agent_state(waiting_agent)

            states_path = get_agent_states_events_path(observer.events_base_dir)
            transitions = [
                (event["old_state"], event["new_state"])
                for event in (json.loads(line) for line in states_path.read_text().splitlines())
            ]
            assert transitions == [(None, "WAITING"), ("WAITING", "UNKNOWN"), ("UNKNOWN", "WAITING")]
    finally:
        proc.terminate()
        proc.wait()


def test_pid_watcher_enqueues_host_when_watched_process_dies(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Killing a watched local agent's process enqueues its host, driving the re-probe that emits death."""
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    proc = _spawn_sleeper()
    host_id = HostId.generate()
    try:
        with _running_process_exit_watch(observer):
            agent = make_test_agent_details(name="dying", host_id=host_id, pid=proc.pid)
            observer._reconcile_watcher_for_agent(agent)
            assert observer._get_process_exit_watch().watched_pid(_details_instance_key(agent)) == proc.pid

            # The process dies on its own; the watch should notice and enqueue the
            # agent's host for a re-probe.
            proc.terminate()

            host_id_str = str(agent.host.id)
            deadline = time.monotonic() + 10.0
            got_host = False
            while time.monotonic() < deadline:
                try:
                    if observer._activity_queue.get(timeout=0.5) == host_id_str:
                        got_host = True
                        break
                except queue.Empty:
                    continue
            assert got_host, "watcher did not enqueue the host after the process died"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_many_local_agents_are_watched_from_one_thread(temp_mngr_ctx: MngrContext, noop_binary: str) -> None:
    """Watching many local agents adds one thread, not one per agent.

    A burst of per-agent threads is what grew the observer's glibc malloc arenas.
    """
    observer = _make_observer(temp_mngr_ctx, noop_binary)
    procs = [_spawn_sleeper() for _ in range(8)]
    try:
        with _running_process_exit_watch(observer):
            threads_before = set(threading.enumerate())
            agents = [make_test_agent_details(name="many", pid=proc.pid) for proc in procs]
            for agent in agents:
                observer._reconcile_watcher_for_agent(agent)
            process_exit_watch = observer._get_process_exit_watch()
            new_threads = set(threading.enumerate()) - threads_before
            assert [thread.name for thread in new_threads] == [process_exit_watch.thread_name]
            assert [process_exit_watch.watched_pid(_details_instance_key(agent)) for agent in agents] == [
                proc.pid for proc in procs
            ]
    finally:
        for proc in procs:
            proc.terminate()
            proc.wait()


# Backstop so a wedged-sink test cannot leave a thread blocked forever if it fails
# before releasing the sink itself. Never reached on the passing path.
_WEDGED_SINK_RELEASE_TIMEOUT_SECONDS: Final[float] = 60.0


class _ConsumerFoldError(MngrError):
    """Stand-in for whatever a consumer's ``on_line`` sink might raise.

    Deliberately not one of the exception types the follower's own file reads can
    produce: the guarantee under test is that *any* unexpected exit marks the
    stream dead, which is why the follower catches broadly rather than enumerating
    the types a consumer's fold might raise.
    """


@contextmanager
def _observer_holding_the_lock(events_base_dir: Path) -> Generator[None, None, None]:
    """Hold the observe lock for the body, standing in for a live ``mngr observe``.

    A follower refuses to run without this, so most follower tests need it as a
    precondition rather than as their subject. A running follower's liveness probe
    takes the lock for an instant, so the acquire retries until it lands outside one.
    """

    def try_acquire() -> int | None:
        try:
            return acquire_observe_lock(events_base_dir)
        except ObserveLockError:
            return None

    fd, _, _ = poll_for_value(try_acquire, timeout=10.0, poll_interval=0.001)
    assert fd is not None, "the observe lock stayed held for 10s"
    try:
        yield
    finally:
        release_observe_lock(fd)


def test_a_held_observe_lock_is_what_makes_a_stream_followable(temp_host_dir: Path) -> None:
    """The lock is the liveness signal: held means someone is writing the file."""
    assert not is_observe_writer_running(temp_host_dir)
    fd = acquire_observe_lock(temp_host_dir)
    try:
        assert is_observe_writer_running(temp_host_dir)
    finally:
        release_observe_lock(fd)
    assert not is_observe_writer_running(temp_host_dir)


def _unprobeable_events_base_dir(tmp_path: Path) -> Path:
    """A base dir whose lock path cannot be opened for a reason other than absence.

    A regular file where the base directory should be makes ``os.open`` fail with
    ENOTDIR, which stands in for the permission problem this path really guards
    against while staying deterministic and unaffected by running as root.
    """
    base_dir = tmp_path / "not-a-directory"
    base_dir.write_text("")
    return base_dir


def test_a_lock_that_cannot_be_probed_is_not_reported_as_no_observer(tmp_path: Path) -> None:
    """ "We could not look" is not evidence that nobody is observing.

    Answering False would have every caller state that conclusion to a user as
    fact, so the probe refuses to answer instead.
    """
    with pytest.raises(ObserveLockProbeError):
        is_observe_writer_running(_unprobeable_events_base_dir(tmp_path))


def test_follower_start_reports_why_the_lock_could_not_be_probed(tmp_path: Path) -> None:
    """Unfollowable either way, but the caller is told what actually went wrong."""
    follower = ObserveEventFollower(events_base_dir=_unprobeable_events_base_dir(tmp_path), on_line=lambda line: None)
    with pytest.raises(ObserveStreamUnavailableError) as exc_info:
        follower.start()
    assert "Could not probe the observe lock" in str(exc_info.value)


@pytest.mark.allow_warnings
def test_follower_poll_does_not_blame_an_observer_exit_for_a_failed_probe(tmp_path: Path) -> None:
    """The recorded detail is what a consumer puts in front of whoever must fix it.

    Reporting "the observer exited" for a probe that never got an answer is a
    diagnosis with no evidence behind it, and sends that person somewhere else.
    """
    follower = ObserveEventFollower(events_base_dir=_unprobeable_events_base_dir(tmp_path), on_line=lambda line: None)

    follower.poll_once()

    assert not follower.is_stream_healthy()
    detail = follower.failure_detail() or ""
    assert "Could not tell whether" in detail
    assert "exited" not in detail


def test_follower_refuses_to_start_when_no_observer_is_running(temp_host_dir: Path) -> None:
    """Tailing a file nobody appends to is the exact failure this class prevents."""
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=lambda line: None)
    with pytest.raises(ObserveStreamUnavailableError):
        follower.start()


def test_follower_refuses_to_start_twice(temp_host_dir: Path) -> None:
    """A follower is single-use, and both ways of restarting one are silent traps.

    A second concurrent thread would share the first's read offset and forward
    every line twice; a thread started after ``stop`` exits on its first loop
    check and, because the stop flag is set, records no failure -- so ``is_stream_healthy``
    would keep reporting True for a follower following nothing.
    """
    with _observer_holding_the_lock(temp_host_dir):
        running = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=lambda line: None)
        running.start()
        try:
            with pytest.raises(ObserveStreamUnavailableError):
                running.start()
        finally:
            running.stop()
        with pytest.raises(ObserveStreamUnavailableError):
            running.start()


def test_follower_refuses_to_start_after_a_stop_that_preceded_it(temp_host_dir: Path) -> None:
    """A stop can land before the first successful start, and still burns the follower.

    ``stop`` in a ``finally`` around a ``start`` that raised (no observer up yet) sets
    the stop flag, so a later ``start`` would spawn a thread that exits on its first
    loop check while ``is_stream_healthy`` keeps reporting True -- the trap ``start`` refuses.
    """
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=lambda line: None)
    with pytest.raises(ObserveStreamUnavailableError):
        follower.start()
    follower.stop()

    with _observer_holding_the_lock(temp_host_dir):
        with pytest.raises(ObserveStreamUnavailableError):
            follower.start()


@pytest.mark.allow_warnings
def test_follower_that_does_not_require_a_writer_starts_ahead_of_its_observer(temp_host_dir: Path) -> None:
    """A consumer booted beside the observer by a supervisor cannot demand the observer be up first.

    So the follower starts in the outage state, says so, and picks the stream up
    on its own thread once an observer takes the lock and writes its opening
    snapshot. Marked ``allow_warnings``: the opening outage is logged at WARNING.
    """
    received: queue.Queue[str] = queue.Queue()
    follower = ObserveEventFollower(
        events_base_dir=temp_host_dir, on_line=received.put, require_writer=False, fallback_poll_seconds=0.01
    )
    try:
        follower.start()
        poll_until(lambda: not follower.is_stream_healthy(), timeout=10.0, poll_interval=0.01)
        detail = follower.failure_detail() or ""
        assert "holds the lock" in detail
        assert "exited" not in detail

        with _observer_holding_the_lock(temp_host_dir):
            agent = make_test_agent_details(name="late-observer-agent", state=AgentLifecycleState.RUNNING)
            append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
            event = parse_observe_event_line(received.get(timeout=10))
            poll_until(lambda: follower.is_stream_healthy(), timeout=10.0, poll_interval=0.01)
    finally:
        follower.stop()

    assert isinstance(event, FullAgentStateEvent)
    assert [a.name for a in event.agents] == ["late-observer-agent"]


@pytest.mark.allow_warnings
def test_follower_without_a_writer_does_not_seed_from_an_unlocked_file(temp_host_dir: Path) -> None:
    """A snapshot in a file nobody holds the lock on is history, not a live view.

    The seed waits for the first tick that finds a writer and scans the file at
    that moment, so the stale snapshot is forwarded only once an observer is
    actually writing again -- and then it is the newest one the file holds.
    """
    stale = make_test_agent_details(name="stale-agent", state=AgentLifecycleState.STOPPED)
    append_observe_event(temp_host_dir, make_full_agent_state_event([stale]))

    seen: list[str] = []
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append, require_writer=False)
    follower.poll_once()
    assert seen == []
    assert not follower.is_stream_healthy()

    with _observer_holding_the_lock(temp_host_dir):
        follower.poll_once()

    assert follower.is_stream_healthy()
    assert len(seen) == 1
    event = parse_observe_event_line(seen[0])
    assert isinstance(event, FullAgentStateEvent)
    assert [agent.name for agent in event.agents] == ["stale-agent"]


def test_follower_starts_folding_at_the_newest_snapshot(temp_host_dir: Path) -> None:
    """Replaying a lone per-agent update first would collapse the view to that agent.

    So the seed seeks to the last full-state line and replays forward from there --
    the earlier snapshot and the updates before it are deliberately skipped.
    """
    old = make_test_agent_details(name="stale-agent", state=AgentLifecycleState.STOPPED)
    append_observe_event(temp_host_dir, make_full_agent_state_event([old]))
    append_observe_event(temp_host_dir, make_agent_state_event(old))
    current = make_test_agent_details(name="current-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([current]))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()

    assert len(seen) == 1
    event = parse_observe_event_line(seen[0])
    assert isinstance(event, FullAgentStateEvent)
    assert [agent.name for agent in event.agents] == ["current-agent"]


def test_follower_seeded_from_a_snapshot_carrying_the_retired_leases_key_folds_a_later_line(
    temp_host_dir: Path,
) -> None:
    events_path = get_observe_events_path(temp_host_dir)
    events_path.parent.mkdir(parents=True)
    events_path.write_text(_full_state_line_with_retired_leases_keys() + "\n")
    background_task = BackgroundTask(name="task-abc", kind=BackgroundTaskKind.SHELL, native_type="shell")
    later = make_test_agent_details(
        name="later", state=AgentLifecycleState.RUNNING_BACKGROUND, background_tasks=(background_task,)
    )
    folded: list[AgentStateEvent | FullAgentStateEvent | AgentRemovedEvent | None] = []

    def fold(line: str) -> None:
        folded.append(parse_observe_event_line(line))

    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=fold)
        follower.poll_once()
        append_observe_event(temp_host_dir, make_agent_state_event(later))
        follower.poll_once()

    snapshot, update = folded
    assert isinstance(snapshot, FullAgentStateEvent)
    assert [agent.name for agent in snapshot.agents] == ["idle", "busy"]
    assert isinstance(update, AgentStateEvent)
    assert update.agent.background_tasks == (background_task,)


def test_find_last_full_state_offset_is_none_before_any_snapshot(temp_host_dir: Path) -> None:
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_agent_state_event(agent))

    assert find_last_full_state_offset(get_observe_events_path(temp_host_dir)) is None


def test_offset_scan_ignores_a_half_written_snapshot(temp_host_dir: Path) -> None:
    """A snapshot over the atomic-append size can leave a torn tail; it is not usable.

    The offset must stay on the last COMPLETE snapshot, so replaying forward picks
    the torn one up once the writer has finished it.
    """
    events_path = get_observe_events_path(temp_host_dir)
    agent = make_test_agent_details(name="complete-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
    complete_offset = 0
    torn = json.dumps(make_full_agent_state_event([agent]).model_dump(mode="json"), separators=(",", ":"))
    with open(events_path, "a") as f:
        f.write(torn[: len(torn) // 2])

    assert find_last_full_state_offset(events_path) == complete_offset


def test_seed_scan_answers_snapshot_and_boundary_from_one_pass(temp_host_dir: Path) -> None:
    """The seed's two answers must describe the same file state.

    The file has a live writer, so looking up "is there a snapshot?" and "where
    does the tail start?" separately loses any snapshot appended between the two
    lookups: the boundary lands past it, and a follower seeded that way drops
    every event until the writer's next snapshot. One scan answers both, with the
    boundary at the end of the last complete line -- not inside a torn tail.
    """
    events_path = get_observe_events_path(temp_host_dir)
    agent = make_test_agent_details(name="scan-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_agent_state_event(agent))
    snapshot_offset = events_path.stat().st_size
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
    append_observe_event(temp_host_dir, make_agent_state_event(agent))
    boundary = events_path.stat().st_size
    torn = json.dumps(make_full_agent_state_event([agent]).model_dump(mode="json"), separators=(",", ":"))
    with open(events_path, "a") as f:
        f.write(torn[: len(torn) // 2])

    assert _scan_last_snapshot_and_boundary(events_path) == (snapshot_offset, boundary)


def test_follower_forwards_events_appended_after_it_caught_up(temp_host_dir: Path) -> None:
    agent = make_test_agent_details(name="first-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        later = make_test_agent_details(name="later-agent", state=AgentLifecycleState.WAITING)
        append_observe_event(temp_host_dir, make_agent_state_event(later))
        follower.poll_once()

    assert len(seen) == 2
    second = parse_observe_event_line(seen[1])
    assert isinstance(second, AgentStateEvent)
    assert second.agent.name == "later-agent"


def test_follower_offset_stays_on_a_line_boundary_past_an_undecodable_byte(temp_host_dir: Path) -> None:
    """An undecodable byte must advance the offset by one byte, not by its 3-byte U+FFFD.

    The offset is a binary seek position, so counting the decoded text would start
    every later read mid-line and garble each event after it.
    """
    events_path = get_observe_events_path(temp_host_dir)
    agent = make_test_agent_details(name="snapshot-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        with open(events_path, "ab") as f:
            f.write(b'{"note":"\xff"}\n')
        follower.poll_once()
        later = make_test_agent_details(name="later-agent", state=AgentLifecycleState.WAITING)
        append_observe_event(temp_host_dir, make_agent_state_event(later))
        follower.poll_once()

    last = parse_observe_event_line(seen[-1])
    assert isinstance(last, AgentStateEvent)
    assert last.agent.name == "later-agent"


def test_follower_waits_for_a_half_written_line_to_finish(temp_host_dir: Path) -> None:
    """A partial tail is left in place and delivered once, whole, on a later poll."""
    events_path = get_observe_events_path(temp_host_dir)
    agent = make_test_agent_details(name="snapshot-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        later = make_test_agent_details(name="torn-agent", state=AgentLifecycleState.RUNNING)
        line = json.dumps(make_agent_state_event(later).model_dump(mode="json"), separators=(",", ":"))
        with open(events_path, "a") as f:
            f.write(line[:20])
        follower.poll_once()
        assert len(seen) == 1
        with open(events_path, "a") as f:
            f.write(line[20:] + "\n")
        follower.poll_once()

    assert len(seen) == 2
    assert parse_observe_event_line(seen[1]) is not None


def test_follower_forwards_nothing_until_a_snapshot_exists(temp_host_dir: Path) -> None:
    """Per-agent updates arriving before any snapshot cannot be folded, so they drop."""
    agent = make_test_agent_details(name="early-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_agent_state_event(agent))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        append_observe_event(temp_host_dir, make_agent_state_event(agent))
        follower.poll_once()
        assert seen == []
        append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
        follower.poll_once()

    assert len(seen) == 1
    assert isinstance(parse_observe_event_line(seen[0]), FullAgentStateEvent)


def test_follower_seeding_past_history_waits_at_a_line_boundary(temp_host_dir: Path) -> None:
    """Seeding with no snapshot yet must not land inside a line the writer is mid-way through.

    Seeking to the raw file size does exactly that, and the leftover would then be
    read as a whole line and logged as corruption -- the one thing the snapshot
    check promises not to cry wolf about. Asserting no warnings is the point of the
    test, so it deliberately does not carry ``allow_warnings``.
    """
    agent = make_test_agent_details(name="early-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_agent_state_event(agent))
    events_path = get_observe_events_path(temp_host_dir)
    snapshot_line = json.dumps(make_full_agent_state_event([agent]).model_dump(mode="json"), separators=(",", ":"))
    torn_at = len(snapshot_line) // 2
    with open(events_path, "a") as f:
        f.write(snapshot_line[:torn_at])

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        # The writer finishes the snapshot it had half-written.
        with open(events_path, "a") as f:
            f.write(snapshot_line[torn_at:] + "\n")
        follower.poll_once()

    assert len(seen) == 1, "the snapshot should arrive exactly once, whole"
    assert isinstance(parse_observe_event_line(seen[0]), FullAgentStateEvent)


@pytest.mark.allow_warnings
def test_follower_reports_the_stream_dead_once_the_observer_exits(temp_host_dir: Path) -> None:
    """A stream that died between ticks must read as dead, not as "no new events".

    Marked ``allow_warnings``: a dead lifecycle stream is logged at WARNING on
    purpose, and driving it is the point of this test.
    """
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    fd = acquire_observe_lock(temp_host_dir)
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=lambda line: None)
    follower.poll_once()
    assert follower.is_stream_healthy()

    release_observe_lock(fd)
    follower.poll_once()

    assert not follower.is_stream_healthy()
    assert "no longer arriving" in (follower.failure_detail() or "")


@pytest.mark.allow_warnings
def test_follower_recovers_when_a_new_observer_takes_the_lock(temp_host_dir: Path) -> None:
    """An observer that restarts under a live follower must not freeze it forever.

    Losing the writer is environmental, not a fault of the fold, and a follower
    holds no lock -- so re-probing cannot take anything from the observer that comes
    back. The stream reads dead for exactly as long as the outage lasts, and the
    returning observer's opening snapshot replaces the stale folded view.
    """
    before = make_test_agent_details(name="before-restart", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([before]))

    seen: list[str] = []
    fd = acquire_observe_lock(temp_host_dir)
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
    follower.poll_once()
    assert follower.is_stream_healthy()
    assert len(seen) == 1

    release_observe_lock(fd)
    follower.poll_once()
    assert not follower.is_stream_healthy()
    assert "no longer arriving" in (follower.failure_detail() or "")

    with _observer_holding_the_lock(temp_host_dir):
        after = make_test_agent_details(name="after-restart", state=AgentLifecycleState.RUNNING)
        append_observe_event(temp_host_dir, make_full_agent_state_event([after]))
        follower.poll_once()

        assert follower.failure_detail() is None
        assert follower.is_stream_healthy()

    assert len(seen) == 2
    event = parse_observe_event_line(seen[1])
    assert isinstance(event, FullAgentStateEvent)
    assert [a.name for a in event.agents] == ["after-restart"]


@pytest.mark.allow_warnings
def test_started_follower_keeps_polling_across_an_observer_restart(temp_host_dir: Path) -> None:
    """The recovery has to happen on the follow thread, which is what used to give up.

    The loop broke out permanently on the first outage, so a consumer whose observer
    was restarted for any unrelated reason -- an OOM shed, another flow's reveal, a
    plain ``supervisorctl restart`` -- served a frozen agent view for the rest of its
    life while every other part of it kept working.
    """
    before = make_test_agent_details(name="threaded-before-restart", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([before]))

    received: queue.Queue[str] = queue.Queue()
    fd = acquire_observe_lock(temp_host_dir)
    follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=received.put, fallback_poll_seconds=0.01)
    try:
        follower.start()
        assert parse_observe_event_line(received.get(timeout=10)) is not None
        release_observe_lock(fd)
        poll_until(lambda: not follower.is_stream_healthy(), timeout=10.0, poll_interval=0.01)

        with _observer_holding_the_lock(temp_host_dir):
            after = make_test_agent_details(name="threaded-after-restart", state=AgentLifecycleState.RUNNING)
            append_observe_event(temp_host_dir, make_full_agent_state_event([after]))
            event = parse_observe_event_line(received.get(timeout=10))
            poll_until(lambda: follower.is_stream_healthy(), timeout=10.0, poll_interval=0.01)
    finally:
        follower.stop()

    assert isinstance(event, FullAgentStateEvent)
    assert [a.name for a in event.agents] == ["threaded-after-restart"]


def test_follower_reseeds_after_the_event_file_is_truncated(temp_host_dir: Path) -> None:
    """A shrunk file means truncation or replacement; a stale offset would read garbage."""
    events_path = get_observe_events_path(temp_host_dir)
    agent = make_test_agent_details(name="before-truncate", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        assert len(seen) == 1
        events_path.write_text("")
        follower.poll_once()
        replacement = make_test_agent_details(name="after-truncate", state=AgentLifecycleState.RUNNING)
        append_observe_event(temp_host_dir, make_full_agent_state_event([replacement]))
        follower.poll_once()

    assert len(seen) == 2
    event = parse_observe_event_line(seen[1])
    assert isinstance(event, FullAgentStateEvent)
    assert [a.name for a in event.agents] == ["after-truncate"]


def test_follower_reseeding_a_replaced_file_resumes_at_its_newest_snapshot(temp_host_dir: Path) -> None:
    """Replaying a replacement from byte 0 would leave the fold on a superseded view.

    Re-running the seed scan is what makes the shrink case agree with every other
    place a fold starts: at the *last* full-state snapshot in the file, not the first.
    """
    events_path = get_observe_events_path(temp_host_dir)
    original = make_test_agent_details(name="before-replace", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([original]))
    for _ in range(4):
        append_observe_event(temp_host_dir, make_agent_state_event(original))

    seen: list[str] = []
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=seen.append)
        follower.poll_once()
        assert len(seen) == 5

        stale = make_test_agent_details(name="stale-in-replacement", state=AgentLifecycleState.STOPPED)
        current = make_test_agent_details(name="current-in-replacement", state=AgentLifecycleState.RUNNING)
        replacement = "".join(
            json.dumps(make_full_agent_state_event([agent]).model_dump(mode="json"), separators=(",", ":")) + "\n"
            for agent in (stale, current)
        )
        # Written whole so the follower meets the replacement already complete, which
        # is the only way the shrink can be noticed with more than one snapshot in it.
        assert len(replacement) < events_path.stat().st_size, "the replacement must be the shorter file"
        events_path.write_text(replacement)
        follower.poll_once()

    assert len(seen) == 6
    event = parse_observe_event_line(seen[5])
    assert isinstance(event, FullAgentStateEvent)
    assert [a.name for a in event.agents] == ["current-in-replacement"]


def test_started_follower_picks_up_new_events_on_its_own_thread(temp_host_dir: Path) -> None:
    """The threaded path works end to end, not just the poll_once seam tests drive."""
    agent = make_test_agent_details(name="threaded-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    received: queue.Queue[str] = queue.Queue()
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(
            events_base_dir=temp_host_dir, on_line=received.put, fallback_poll_seconds=0.01
        )
        try:
            follower.start()
            assert parse_observe_event_line(received.get(timeout=10)) is not None
            later = make_test_agent_details(name="threaded-later", state=AgentLifecycleState.WAITING)
            append_observe_event(temp_host_dir, make_agent_state_event(later))
            event = parse_observe_event_line(received.get(timeout=10))
        finally:
            follower.stop()

    assert isinstance(event, AgentStateEvent)
    assert event.agent.name == "threaded-later"


def test_started_follower_is_woken_by_the_write_not_the_fallback_timer(temp_host_dir: Path) -> None:
    """A line is forwarded the moment the writer appends it, and ``stop`` returns at once.

    Both are properties of the wake-up mechanism, not of the fallback interval, so
    the fallback is set far past the assertion deadlines: with only the timer to
    wake it, the thread would neither deliver the appended event nor notice the
    stop inside those bounds.
    """
    agent = make_test_agent_details(name="watched-agent", state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))
    fallback_seconds = 60.0

    received: queue.Queue[str] = queue.Queue()
    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(
            events_base_dir=temp_host_dir, on_line=received.put, fallback_poll_seconds=fallback_seconds
        )
        try:
            follower.start()
            assert parse_observe_event_line(received.get(timeout=10)) is not None
            later = make_test_agent_details(name="watched-later", state=AgentLifecycleState.WAITING)
            append_observe_event(temp_host_dir, make_agent_state_event(later))
            event = parse_observe_event_line(received.get(timeout=10))
        finally:
            stop_started_at = time.monotonic()
            follower.stop()
            stop_seconds = time.monotonic() - stop_started_at

    assert isinstance(event, AgentStateEvent)
    assert event.agent.name == "watched-later"
    assert stop_seconds < follower.join_timeout_seconds, (
        "stop waited on the fallback timer instead of waking the thread"
    )


def test_stopping_a_follower_whose_sink_is_wedged_says_so(temp_host_dir: Path) -> None:
    """``stop`` may not report success for a thread that is still delivering events.

    The thread can only outlive the join by being stuck inside ``on_line``, and it
    is a daemon, so it keeps feeding a consumer that has just been told the
    follower is stopped. Nothing here can kill it safely, which is why saying so
    is the whole of the remedy.

    The join timeout is shortened here for the same reason the poll interval is:
    the wait elapsing is the whole point, so the test should not spend the default
    on watching it elapse.
    """
    append_observe_event(temp_host_dir, make_full_agent_state_event([make_test_agent_details()]))
    is_sink_entered = threading.Event()
    may_sink_return = threading.Event()

    def wedged_sink(line: str) -> None:
        is_sink_entered.set()
        may_sink_return.wait(timeout=_WEDGED_SINK_RELEASE_TIMEOUT_SECONDS)

    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(
            events_base_dir=temp_host_dir,
            on_line=wedged_sink,
            fallback_poll_seconds=0.01,
            join_timeout_seconds=0.05,
        )
        try:
            follower.start()
            assert is_sink_entered.wait(timeout=10.0), "the follower never delivered the seeded snapshot"
            with capture_loguru(level="WARNING") as log_output:
                follower.stop()
        finally:
            may_sink_return.set()

    assert "did not exit within" in log_output.getvalue()


@pytest.mark.allow_warnings
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_follow_thread_exiting_unexpectedly_marks_the_stream_dead(temp_host_dir: Path) -> None:
    """A sink that raises kills the thread; liveness must not keep reporting healthy.

    The follower cannot enumerate what a consumer's fold raises, so the guarantee is
    structural: any exit that was not a deliberate stop records a failure.

    The sink's exception is deliberately left to propagate out of the thread (so the
    traceback survives rather than being laundered into a return value), which is why
    the unhandled-thread-exception warning is expected here.
    """
    agent = make_test_agent_details(state=AgentLifecycleState.RUNNING)
    append_observe_event(temp_host_dir, make_full_agent_state_event([agent]))

    def explode(line: str) -> None:
        raise _ConsumerFoldError("the consumer's fold failed")

    with _observer_holding_the_lock(temp_host_dir):
        follower = ObserveEventFollower(events_base_dir=temp_host_dir, on_line=explode, fallback_poll_seconds=0.01)
        try:
            follower.start()
            poll_until(lambda: not follower.is_stream_healthy(), timeout=10.0, poll_interval=0.01)
        finally:
            follower.stop()

    assert not follower.is_stream_healthy()
    # The specific cause, not just "it stopped": this string is what a consumer
    # surfaces in a health endpoint, so the type and message are the diagnosis.
    detail = follower.failure_detail() or ""
    assert "_ConsumerFoldError" in detail
    assert "the consumer's fold failed" in detail
