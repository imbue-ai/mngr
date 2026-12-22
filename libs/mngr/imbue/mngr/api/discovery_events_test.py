import json
import threading
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from threading import Lock
from typing import Final
from typing import cast

import pytest

from imbue.imbue_common.event_envelope import EventEnvelope
from imbue.imbue_common.event_envelope import EventId
from imbue.imbue_common.event_envelope import IsoTimestamp
from imbue.imbue_common.logging import format_nanosecond_iso_timestamp
from imbue.imbue_common.logging import generate_log_event_id
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.discovery_aggregator import DiscoveryStateAggregator
from imbue.mngr.api.discovery_events import AgentDestroyedEvent
from imbue.mngr.api.discovery_events import AgentDiscoveryEvent
from imbue.mngr.api.discovery_events import DISCOVERY_EVENT_SOURCE
from imbue.mngr.api.discovery_events import DiscoveredProvider
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import DiscoveryErrorEvent
from imbue.mngr.api.discovery_events import DiscoveryEventType
from imbue.mngr.api.discovery_events import DiscoverySchemaMismatchWarner
from imbue.mngr.api.discovery_events import FullDiscoverySnapshotEvent
from imbue.mngr.api.discovery_events import HostDestroyedEvent
from imbue.mngr.api.discovery_events import HostDiscoveryEvent
from imbue.mngr.api.discovery_events import HostSSHInfoEvent
from imbue.mngr.api.discovery_events import PersistedProviderInstanceConfig
from imbue.mngr.api.discovery_events import ProviderDiscoverySnapshotEvent
from imbue.mngr.api.discovery_events import ResolvedAgentHost
from imbue.mngr.api.discovery_events import _DISCOVERY_MAX_FILE_SIZE_BYTES
from imbue.mngr.api.discovery_events import _build_ssh_info_from_host
from imbue.mngr.api.discovery_events import _discovery_stream_emit_line
from imbue.mngr.api.discovery_events import _emit_lines_from_offset
from imbue.mngr.api.discovery_events import _make_envelope_fields
from imbue.mngr.api.discovery_events import _rotate_discovery_events_if_needed
from imbue.mngr.api.discovery_events import append_discovery_event
from imbue.mngr.api.discovery_events import discovered_agent_from_agent_details
from imbue.mngr.api.discovery_events import discovered_host_from_agent_details
from imbue.mngr.api.discovery_events import emit_agent_destroyed
from imbue.mngr.api.discovery_events import emit_agent_discovered
from imbue.mngr.api.discovery_events import emit_discovery_error_event
from imbue.mngr.api.discovery_events import emit_host_destroyed
from imbue.mngr.api.discovery_events import emit_host_discovered
from imbue.mngr.api.discovery_events import emit_host_ssh_info
from imbue.mngr.api.discovery_events import extract_agents_and_hosts_from_full_listing
from imbue.mngr.api.discovery_events import find_discovery_snapshot_replay_offset
from imbue.mngr.api.discovery_events import get_discovery_events_dir
from imbue.mngr.api.discovery_events import get_discovery_events_path
from imbue.mngr.api.discovery_events import make_agent_discovery_event
from imbue.mngr.api.discovery_events import make_discovered_provider
from imbue.mngr.api.discovery_events import make_host_discovery_event
from imbue.mngr.api.discovery_events import make_provider_discovery_snapshot_event
from imbue.mngr.api.discovery_events import parse_discovery_event_line
from imbue.mngr.api.discovery_events import resolve_candidate_hosts_for_identifiers
from imbue.mngr.api.discovery_events import resolve_hosts_for_identifiers
from imbue.mngr.api.discovery_events import resolve_provider_names_for_identifiers
from imbue.mngr.api.discovery_events import tail_discovery_events_file
from imbue.mngr.api.discovery_events import tail_discovery_events_from_offset
from imbue.mngr.api.discovery_events import write_provider_discovery_snapshot
from imbue.mngr.cli.testing import create_test_agent_state
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.interfaces.data_types import CpuResources
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.jsonl_warn import MalformedJsonLineWarner
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import make_test_agent_details
from imbue.mngr.utils.testing import make_test_discovered_agent
from imbue.mngr.utils.testing import make_test_discovered_host


def _write_provider_snapshots(
    config: MngrConfig,
    agents: list[DiscoveredAgent],
    hosts: list[DiscoveredHost],
) -> None:
    """Write one per-provider DISCOVERY_PROVIDER snapshot per provider in agents/hosts.

    Mirrors what ``mngr list`` now writes as a side-effect, so resolution tests seed
    state the same way production does.
    """
    now = datetime.now(timezone.utc)
    agents_by_provider: dict[ProviderInstanceName, list[DiscoveredAgent]] = {}
    for agent in agents:
        agents_by_provider.setdefault(agent.provider_name, []).append(agent)
    hosts_by_provider: dict[ProviderInstanceName, list[DiscoveredHost]] = {}
    for host in hosts:
        hosts_by_provider.setdefault(host.provider_name, []).append(host)
    for provider_name in set(agents_by_provider) | set(hosts_by_provider):
        write_provider_discovery_snapshot(
            config,
            provider_name=provider_name,
            agents=agents_by_provider.get(provider_name, []),
            hosts=hosts_by_provider.get(provider_name, []),
            discovery_started_at=now,
            discovery_finished_at=now,
        )


def test_get_discovery_events_dir_returns_correct_path(temp_config: MngrConfig) -> None:
    events_dir = get_discovery_events_dir(temp_config)
    assert events_dir == temp_config.default_host_dir / "events" / "mngr" / "discovery"


def test_get_discovery_events_path_returns_jsonl_file(temp_config: MngrConfig) -> None:
    events_path = get_discovery_events_path(temp_config)
    assert events_path.name == "events.jsonl"
    assert events_path.parent.name == "discovery"


def test_make_agent_discovery_event_has_correct_fields() -> None:
    agent = make_test_discovered_agent()
    event = make_agent_discovery_event(agent)
    assert event.type == DiscoveryEventType.AGENT_DISCOVERED
    assert event.source == "mngr/discovery"
    assert event.event_id.startswith("evt-")
    assert event.agent == agent


def test_make_host_discovery_event_has_correct_fields() -> None:
    host = make_test_discovered_host()
    event = make_host_discovery_event(host)
    assert event.type == DiscoveryEventType.HOST_DISCOVERED
    assert event.source == "mngr/discovery"
    assert event.event_id.startswith("evt-")
    assert event.host == host


def test_make_provider_discovery_snapshot_event_has_correct_fields() -> None:
    agents = (make_test_discovered_agent(), make_test_discovered_agent())
    hosts = (make_test_discovered_host(),)
    now = datetime.now(timezone.utc)
    event = make_provider_discovery_snapshot_event(
        provider_name=ProviderInstanceName("docker"),
        agents=agents,
        hosts=hosts,
        discovery_started_at=now,
        discovery_finished_at=now,
    )
    assert event.type == DiscoveryEventType.DISCOVERY_PROVIDER
    assert event.source == "mngr/discovery"
    assert event.provider_name == ProviderInstanceName("docker")
    assert len(event.agents) == 2
    assert len(event.hosts) == 1
    assert event.error is None


def test_make_provider_discovery_snapshot_event_carries_provider_and_error() -> None:
    provider_name = ProviderInstanceName("modal")
    provider = make_discovered_provider(
        provider_name=provider_name,
        config=ProviderInstanceConfig(backend=ProviderBackendName("modal"), is_enabled=True),
    )
    error = DiscoveryError(
        type_name="ImbueCloudAuthError",
        message="token missing",
        provider_name=provider_name,
    )
    now = datetime.now(timezone.utc)
    event = make_provider_discovery_snapshot_event(
        provider_name=provider_name,
        agents=(),
        hosts=(),
        discovery_started_at=now,
        discovery_finished_at=now,
        provider=provider,
        error=error,
    )
    assert event.provider == provider
    assert event.error == error


def test_make_discovered_provider_drops_subclass_fields() -> None:
    """A provider config subclass with extra fields should serialize as the base only."""

    class _ProviderConfigWithExtras(ProviderInstanceConfig):
        # Plugin-defined field that must NOT leak into the snapshot
        api_secret: str = "shhh"

    extras = _ProviderConfigWithExtras(backend=ProviderBackendName("modal"), is_enabled=True, api_secret="leaked")
    discovered = make_discovered_provider(ProviderInstanceName("modal-prod"), extras)
    assert discovered.config.backend == "modal"
    assert discovered.config.is_enabled is True
    # Serialize and check the wire format has no plugin-defined field
    dumped = discovered.model_dump()
    assert "api_secret" not in dumped["config"]
    assert dumped["config"] == {
        "backend": "modal",
        "plugin": None,
        "is_enabled": True,
        "destroyed_host_persisted_seconds": None,
        "min_online_host_age_seconds": None,
        "host_log_dir": None,
        "discovery_poll_interval_seconds": 30.0,
        "host_discovery_poll_interval_seconds": 3.0,
        "discovery_warn_seconds": 20.0,
        "discovery_error_timeout_seconds": 120.0,
        "host_discovery_timeout_seconds": 30.0,
        "agent_discovery_timeout_seconds": 30.0,
    }


def test_full_discovery_snapshot_event_parses_legacy_lines_without_new_fields() -> None:
    """Old snapshots written before the providers/error_by_provider_name fields existed must still parse."""
    legacy = {
        "type": DiscoveryEventType.DISCOVERY_FULL.value,
        "timestamp": "2026-05-21T00:00:00.000000000Z",
        "event_id": "evt-legacy",
        "source": "mngr/discovery",
        "agents": [],
        "hosts": [],
    }
    parsed = parse_discovery_event_line(json.dumps(legacy))
    assert isinstance(parsed, FullDiscoverySnapshotEvent)
    assert parsed.providers == ()
    assert parsed.error_by_provider_name == {}


def test_discovered_agent_from_agent_details_preserves_key_fields() -> None:
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("docker")
    details = make_test_agent_details(host_id=host_id, provider_name=provider_name)
    discovered = discovered_agent_from_agent_details(details)
    assert discovered.agent_id == details.id
    assert discovered.agent_name == details.name
    assert discovered.provider_name == provider_name
    assert discovered.certified_data["type"] == "generic"


def test_discovered_agent_from_agent_details_preserves_plugin_fields() -> None:
    """Plugin fields must survive into the snapshot's certified_data so that
    offline_agent_field_generators can read them for fully-unreachable hosts."""
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("docker")
    details = make_test_agent_details(
        host_id=host_id,
        provider_name=provider_name,
        plugin={"demo_plugin": {"flag": True}},
    )
    discovered = discovered_agent_from_agent_details(details)
    assert discovered.certified_data["plugin"] == {"demo_plugin": {"flag": True}}


def test_discovered_host_from_agent_details_preserves_key_fields() -> None:
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("modal")
    details = make_test_agent_details(host_id=host_id, provider_name=provider_name)
    host = discovered_host_from_agent_details(details)
    assert host.host_id == host_id
    assert host.host_name == HostName("test-host")
    assert host.provider_name == provider_name


def test_discovered_host_from_agent_details_carries_the_recorded_size() -> None:
    resources = HostResources(cpu=CpuResources(count=4), memory_gb=8.0, disk_gb=None)
    details = make_test_agent_details(provider_name=ProviderInstanceName("docker"), resource=resources)
    host = discovered_host_from_agent_details(details)
    assert host.size == DiscoveredHostSize(cpu_count=4, memory_gb=8.0, disk_gb=None)


def test_discovered_host_from_agent_details_has_no_size_when_the_listing_reported_none() -> None:
    details = make_test_agent_details(provider_name=ProviderInstanceName("docker"))
    assert discovered_host_from_agent_details(details).size is None


def test_extract_agents_and_hosts_returns_ssh_info() -> None:
    ssh = SSHInfo(
        user="root",
        host="remote.example.com",
        port=2222,
        key_path=Path("/tmp/key"),
        command="ssh -i /tmp/key -p 2222 root@remote.example.com",
    )
    host_id = HostId.generate()
    details = make_test_agent_details(host_id=host_id, provider_name=ProviderInstanceName("modal"), ssh=ssh)
    _, _, host_ssh_infos = extract_agents_and_hosts_from_full_listing([details])
    assert len(host_ssh_infos) == 1
    assert host_ssh_infos[0].host_id == host_id
    assert host_ssh_infos[0].ssh.host == "remote.example.com"
    assert host_ssh_infos[0].published_endpoints == ()


def test_extract_agents_and_hosts_returns_empty_ssh_for_local() -> None:
    details = make_test_agent_details(provider_name=ProviderInstanceName("local"))
    _, _, host_ssh_infos = extract_agents_and_hosts_from_full_listing([details])
    assert len(host_ssh_infos) == 0


class _FakeHostWithSSH:
    """Minimal stub for testing _build_ssh_info_from_host with SSH info."""

    def get_ssh_connection_info(self) -> tuple[str, str, int, Path]:
        return ("root", "remote.example.com", 2222, Path("/tmp/key"))

    def get_ssh_known_hosts_path(self) -> Path | None:
        return Path("/tmp/pins/known_hosts")


class _FakeLocalHost:
    """Minimal stub for testing _build_ssh_info_from_host without SSH info."""

    def get_ssh_connection_info(self) -> None:
        return None


def test_build_ssh_info_from_host_returns_ssh_info_for_remote_host() -> None:
    result = _build_ssh_info_from_host(cast(OnlineHostInterface, _FakeHostWithSSH()))
    assert result is not None
    assert result.user == "root"
    assert result.host == "remote.example.com"
    assert result.port == 2222
    assert result.key_path == Path("/tmp/key")
    assert result.known_hosts_path == Path("/tmp/pins/known_hosts")
    assert result.command == (
        "ssh -i /tmp/key -o UserKnownHostsFile='\"/tmp/pins/known_hosts\"' -o StrictHostKeyChecking=yes "
        "-p 2222 root@remote.example.com"
    )


def test_build_ssh_info_from_host_returns_none_for_local_host() -> None:
    result = _build_ssh_info_from_host(cast(OnlineHostInterface, _FakeLocalHost()))
    assert result is None


def test_extract_agents_and_hosts_deduplicates_hosts() -> None:
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("local")
    details1 = make_test_agent_details(host_id=host_id, provider_name=provider_name)
    details2 = make_test_agent_details(host_id=host_id, provider_name=provider_name)
    agents, hosts, _ = extract_agents_and_hosts_from_full_listing([details1, details2])
    assert len(agents) == 2
    assert len(hosts) == 1


def test_append_discovery_event_creates_dirs_and_writes(temp_config: MngrConfig) -> None:
    agent = make_test_discovered_agent()
    event = make_agent_discovery_event(agent)
    append_discovery_event(temp_config, event)

    events_path = get_discovery_events_path(temp_config)
    assert events_path.exists()
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == DiscoveryEventType.AGENT_DISCOVERED


def test_emit_discovery_error_event_round_trips_provider_name(temp_config: MngrConfig) -> None:
    """Provider-attributable errors must carry the offending provider name through.

    Imbue Studio's providers panel keys off this field to surface per-provider
    error badges; without it the consumer would have to pattern-match the
    error message to figure out which ``[providers.<name>]`` block failed.
    """
    emit_discovery_error_event(
        temp_config,
        error_type="ImbueCloudAuthError",
        error_message="token theft detected",
        source_name="discovery_poll",
        provider_name="imbue_cloud_alice-example-com",
    )
    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    parsed = parse_discovery_event_line(lines[0])
    assert isinstance(parsed, DiscoveryErrorEvent)
    assert parsed.provider_name == "imbue_cloud_alice-example-com"
    assert parsed.error_type == "ImbueCloudAuthError"


def test_emit_discovery_error_event_provider_name_defaults_to_none(temp_config: MngrConfig) -> None:
    """Errors not attributable to a single provider (e.g. snapshot-level
    failures) leave ``provider_name`` unset.
    """
    emit_discovery_error_event(
        temp_config,
        error_type="RuntimeError",
        error_message="something else broke",
        source_name="discovery_snapshot",
    )
    events_path = get_discovery_events_path(temp_config)
    parsed = parse_discovery_event_line(events_path.read_text().splitlines()[0])
    assert isinstance(parsed, DiscoveryErrorEvent)
    assert parsed.provider_name is None


def test_append_discovery_event_appends_multiple_events(temp_config: MngrConfig) -> None:
    for _ in range(3):
        event = make_agent_discovery_event(make_test_discovered_agent())
        append_discovery_event(temp_config, event)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 3


def test_emit_agent_discovered_writes_to_file(temp_config: MngrConfig) -> None:
    agent = make_test_discovered_agent()
    emit_agent_discovered(temp_config, agent)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["agent"]["agent_name"] == str(agent.agent_name)


def test_emit_host_discovered_writes_to_file(temp_config: MngrConfig) -> None:
    host = make_test_discovered_host()
    emit_host_discovered(temp_config, host)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["host"]["host_name"] == str(host.host_name)


def test_write_provider_discovery_snapshot_writes_to_file(temp_config: MngrConfig) -> None:
    agents = (make_test_discovered_agent(), make_test_discovered_agent())
    hosts = (make_test_discovered_host(),)
    now = datetime.now(timezone.utc)
    returned_event = write_provider_discovery_snapshot(
        temp_config,
        provider_name=ProviderInstanceName("docker"),
        agents=agents,
        hosts=hosts,
        discovery_started_at=now,
        discovery_finished_at=now,
    )

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == DiscoveryEventType.DISCOVERY_PROVIDER
    assert data["provider_name"] == "docker"
    assert len(data["agents"]) == 2
    assert len(data["hosts"]) == 1
    assert returned_event.event_id == data["event_id"]


def test_parse_agent_discovery_event_round_trips() -> None:
    agent = make_test_discovered_agent()
    event = make_agent_discovery_event(agent)
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, AgentDiscoveryEvent)
    assert parsed.agent.agent_id == agent.agent_id


def test_parse_host_discovery_event_round_trips() -> None:
    host = make_test_discovered_host()
    event = make_host_discovery_event(host)
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, HostDiscoveryEvent)
    assert parsed.host.host_id == host.host_id


def test_parse_legacy_full_snapshot_event_round_trips() -> None:
    """Back-compat: a directly-constructed legacy DISCOVERY_FULL event still round-trips through parse."""
    agents = (make_test_discovered_agent(),)
    hosts = (make_test_discovered_host(),)
    timestamp, event_id = _make_envelope_fields()
    event = FullDiscoverySnapshotEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        agents=agents,
        hosts=hosts,
    )
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, FullDiscoverySnapshotEvent)
    assert len(parsed.agents) == 1
    assert len(parsed.hosts) == 1


def test_parse_provider_snapshot_event_round_trips() -> None:
    agents = (make_test_discovered_agent(),)
    hosts = (make_test_discovered_host(),)
    now = datetime.now(timezone.utc)
    event = make_provider_discovery_snapshot_event(
        provider_name=ProviderInstanceName("docker"),
        agents=agents,
        hosts=hosts,
        discovery_started_at=now,
        discovery_finished_at=now,
    )
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, ProviderDiscoverySnapshotEvent)
    assert parsed.provider_name == ProviderInstanceName("docker")
    assert len(parsed.agents) == 1
    assert len(parsed.hosts) == 1


def test_parse_empty_line_returns_none() -> None:
    assert parse_discovery_event_line("") is None
    assert parse_discovery_event_line("   ") is None


def test_parse_invalid_json_raises() -> None:
    """Malformed JSON is treated as an upstream bug; the parser surfaces the JSONDecodeError."""
    with pytest.raises(json.JSONDecodeError):
        parse_discovery_event_line("{invalid json}")


def test_parse_unknown_event_type_skips_with_warning() -> None:
    """A line with a type outside the discriminated union (a future event type) is skipped, not raised on."""
    with capture_loguru("WARNING") as captured:
        parsed = parse_discovery_event_line('{"type": "unknown_event"}')
    assert parsed is None
    assert "unknown_event" in captured.getvalue()
    assert "Skipping discovery event line" in captured.getvalue()


def test_parse_recognized_event_with_missing_field_skips_with_warning() -> None:
    """A known-type line whose payload fails validation is skipped with a warning, not raised on."""
    # AGENT_DISCOVERED requires an "agent" field; omit it to simulate a schema mismatch.
    line = json.dumps(
        {
            "timestamp": "2025-01-01T00:00:00.000000000+00:00",
            "type": DiscoveryEventType.AGENT_DISCOVERED,
            "event_id": "evt-test",
            "source": "mngr/discovery",
        }
    )
    with capture_loguru("WARNING") as captured:
        parsed = parse_discovery_event_line(line)
    assert parsed is None
    assert str(DiscoveryEventType.AGENT_DISCOVERED) in captured.getvalue()
    assert "Skipping discovery event line" in captured.getvalue()


def test_parse_recognized_event_with_extra_field_parses_successfully() -> None:
    """An additive field from a future schema is ignored: the event parses and the known fields survive."""
    agent = make_test_discovered_agent()
    event = make_agent_discovery_event(agent)
    data = event.model_dump(mode="json")
    data["unexpected_new_field"] = "value-from-future-schema"
    parsed = parse_discovery_event_line(json.dumps(data))
    assert isinstance(parsed, AgentDiscoveryEvent)
    assert parsed.agent.agent_id == agent.agent_id


# Dict-valued event fields whose keys are dynamic data (e.g. provider names), not
# schema field names. Injecting an "unknown field" into these would actually add a
# new mapping entry whose value then fails to parse as the mapping's value model --
# which is not the forward-compat scenario (a future version adds *fields*, and a
# new mapping entry would carry a valid value). Their child dicts still get
# injections through their own paths.
_DYNAMIC_KEY_MAPPING_FIELDS: tuple[str, ...] = ("error_by_provider_name", "certified_data")


def _dict_paths(data: object, path: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    """Return the paths of every fixed-schema dict node in a nested JSON structure (including the root)."""
    paths: list[tuple[object, ...]] = []
    if isinstance(data, dict):
        if not (path and path[-1] in _DYNAMIC_KEY_MAPPING_FIELDS):
            paths.append(path)
        for key, value in data.items():
            paths.extend(_dict_paths(value, path + (key,)))
    elif isinstance(data, list):
        for idx, value in enumerate(data):
            paths.extend(_dict_paths(value, path + (idx,)))
    else:
        pass
    return paths


def _with_unknown_field_injected_at(data: dict[str, object], path: tuple[object, ...]) -> dict[str, object]:
    """Deep-copy a JSON structure and inject an unknown field into the dict at ``path``."""
    copied = json.loads(json.dumps(data))
    node = copied
    for step in path:
        node = node[step]
    node["field_from_a_future_version"] = "future-value-8461"
    return copied


def _make_every_discovery_event_type_with_populated_payloads() -> list[EventEnvelope]:
    """Build one event of every discovery event type, with all nested payload models populated."""
    agent = make_test_discovered_agent()
    host = make_test_discovered_host()
    now = datetime.now(timezone.utc)
    timestamp, event_id = _make_envelope_fields()
    provider = make_discovered_provider(
        ProviderInstanceName("docker"),
        ProviderInstanceConfig(backend=ProviderBackendName("docker")),
    )
    error = DiscoveryError(
        type_name="RuntimeError",
        message="boom",
        provider_name=ProviderInstanceName("docker"),
        traceback_text="Traceback...",
    )
    ssh_info = SSHInfo(user="u", host="h", port=22, key_path=Path("/tmp/key-8461"), command="ssh u@h")
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="h", host_port=32771)
    return [
        make_agent_discovery_event(agent),
        make_host_discovery_event(host),
        AgentDestroyedEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            agent_id=agent.agent_id,
            host_id=host.host_id,
        ),
        HostDestroyedEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            host_id=host.host_id,
            agent_ids=(agent.agent_id,),
        ),
        FullDiscoverySnapshotEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            agents=(agent,),
            hosts=(host,),
            providers=(provider,),
            error_by_provider_name={ProviderInstanceName("docker"): error},
        ),
        make_provider_discovery_snapshot_event(
            provider_name=ProviderInstanceName("docker"),
            agents=(agent,),
            hosts=(host,),
            discovery_started_at=now,
            discovery_finished_at=now,
            provider=provider,
            error=error,
            unknown_host_ids=(host.host_id,),
            unknown_agent_ids=(agent.agent_id,),
        ),
        HostSSHInfoEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            host_id=host.host_id,
            ssh=ssh_info,
            published_endpoints=[endpoint],
        ),
        DiscoveryErrorEvent(
            timestamp=timestamp,
            event_id=event_id,
            source=DISCOVERY_EVENT_SOURCE,
            error_type="RuntimeError",
            error_message="boom",
            source_name="docker",
            provider_name="docker",
        ),
    ]


def test_persisted_discovery_payload_models_keep_extra_ignore() -> None:
    """The non-envelope models nested inside persisted discovery events must tolerate unknown fields.

    Envelope-level tolerance comes from EventEnvelope; these payload models
    need their own extra="ignore" (the incident field, DiscoveryError's
    traceback_text, was two levels deep). Re-tightening any of them would
    re-create the downgrade wedge (see mngr-internal#422).
    """
    for model_class in (
        DiscoveredAgent,
        DiscoveredHost,
        SSHInfo,
        PublishedEndpoint,
        DiscoveryError,
        DiscoveredProvider,
        PersistedProviderInstanceConfig,
    ):
        assert model_class.model_config.get("extra") == "ignore", model_class.__name__


def test_provider_instance_config_stays_strict_for_user_config() -> None:
    """ProviderInstanceConfig parses user-authored settings.toml, where an unknown field is a typo."""
    assert ProviderInstanceConfig.model_config.get("extra") == "forbid"


def test_parse_tolerates_unknown_fields_at_every_nesting_level() -> None:
    """Golden forward-compat check: an additive field anywhere in any event type never breaks parsing.

    This directly encodes "a future mngr version wrote to this shared log": for every
    discovery event type, an unknown field is injected into every dict node of its
    serialized form (envelope, nested agents/hosts/provider/config/error/ssh payloads),
    and each variant must still parse to the same event type.
    """
    for event in _make_every_discovery_event_type_with_populated_payloads():
        data = event.model_dump(mode="json")
        injection_paths = _dict_paths(data)
        assert injection_paths, f"no dict nodes found for {type(event).__name__}"
        for path in injection_paths:
            variant = _with_unknown_field_injected_at(data, path)
            parsed = parse_discovery_event_line(json.dumps(variant))
            assert type(parsed) is type(event), (
                f"{type(event).__name__} failed to parse with an unknown field injected at {path!r}"
            )


def test_schema_mismatch_warner_deduplicates_and_summarizes() -> None:
    """Identical mismatches warn once immediately, then only appear in the counted summary."""
    unknown_line = json.dumps(
        {
            "timestamp": "2025-01-01T00:00:00.000000000+00:00",
            "type": "EVENT_FROM_THE_FUTURE",
            "event_id": "evt-future",
            "source": "mngr/discovery",
        }
    )
    warner = DiscoverySchemaMismatchWarner(source_description="test stream")
    with capture_loguru("WARNING") as captured:
        for _ in range(5):
            assert warner.parse(unknown_line) is None
    assert captured.getvalue().count("Skipping discovery event line") == 1

    with capture_loguru("WARNING") as summary_captured:
        warner.log_summary()
    assert "Skipped 5 discovery event line(s)" in summary_captured.getvalue()


def test_schema_mismatch_warner_summary_is_silent_for_single_occurrences() -> None:
    """A mismatch seen exactly once was already warned about verbatim; the summary must not repeat it."""
    warner = DiscoverySchemaMismatchWarner(source_description="test stream")
    with capture_loguru("WARNING") as captured:
        warner.parse('{"type": "one-off-future-event"}')
        warner.log_summary()
    assert captured.getvalue().count("Skipped") == 0
    assert captured.getvalue().count("Skipping discovery event line") == 1


@pytest.mark.allow_warnings(match=r"Skipping discovery event line")
def test_resolve_provider_names_skips_foreign_schema_lines(temp_mngr_ctx: MngrContext) -> None:
    """Newer-schema lines in the shared log are skipped; resolution still succeeds from the valid lines.

    This is the v0.3.11 downgrade-wedge scenario: a shared, append-only discovery log
    contains lines a newer mngr version wrote. Resolution must neither fail nor
    trigger a regeneration -- the foreign lines are simply skipped.
    """
    config = temp_mngr_ctx.config
    # Seed with a valid per-provider snapshot, then append newer-schema lines.
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("known-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(config, [agent], [])

    events_path = get_discovery_events_path(config)
    with open(events_path, "a") as f:
        # A known type with a missing required field (a hypothetical breaking change).
        f.write(
            json.dumps(
                {
                    "timestamp": "2025-01-01T00:00:00.000000000+00:00",
                    "type": DiscoveryEventType.AGENT_DISCOVERED,
                    "event_id": "evt-stale",
                    "source": "mngr/discovery",
                }
            )
            + "\n"
        )
        # A wholly unknown event type from a future version.
        f.write(
            json.dumps(
                {
                    "timestamp": "2025-01-01T00:00:00.000000000+00:00",
                    "type": "EVENT_FROM_THE_FUTURE",
                    "event_id": "evt-future",
                    "source": "mngr/discovery",
                }
            )
            + "\n"
        )
    pre_resolution_size = events_path.stat().st_size

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["known-agent"])

    # The valid snapshot resolved the agent, and no regeneration side-effect ran
    # (the file is exactly as we left it).
    assert result == ("local",)
    assert events_path.stat().st_size == pre_resolution_size


def test_find_replay_offset_returns_zero_when_no_file(tmp_path: Path) -> None:
    assert find_discovery_snapshot_replay_offset(tmp_path / "nonexistent.jsonl") == 0


def test_find_replay_offset_returns_zero_when_no_snapshot_events(temp_config: MngrConfig) -> None:
    # Write only agent events (no snapshot of any kind).
    emit_agent_discovered(temp_config, make_test_discovered_agent())
    emit_agent_discovered(temp_config, make_test_discovered_agent())

    events_path = get_discovery_events_path(temp_config)
    assert find_discovery_snapshot_replay_offset(events_path) == 0


def test_find_replay_offset_finds_legacy_full_snapshot(tmp_path: Path) -> None:
    """Back-compat: a legacy DISCOVERY_FULL snapshot is located by its byte offset."""
    events_path = tmp_path / "events.jsonl"
    leading_agent = (
        '{"timestamp":"2026-01-01T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-w",'
        '"source":"mngr/discovery","agent":{}}'
    )
    valid_full = (
        '{"timestamp":"2026-01-02T00:00:00Z","type":"DISCOVERY_FULL","event_id":"evt-x",'
        '"source":"mngr/discovery","agents":[],"hosts":[]}'
    )
    leading_line = f"{leading_agent}\n"
    events_path.write_text(f"{leading_line}{valid_full}\n")

    offset = find_discovery_snapshot_replay_offset(events_path)

    # The snapshot starts immediately after the leading line.
    assert offset == len(leading_line.encode("utf-8"))


def test_find_replay_offset_ignores_legacy_full_when_provider_snapshots_exist(tmp_path: Path) -> None:
    """A stale legacy DISCOVERY_FULL line must not pin the replay window once per-provider snapshots exist.

    Regression: an install upgraded across the per-provider migration keeps its last
    pre-migration DISCOVERY_FULL line forever (nothing writes that type anymore), so
    letting it participate in the window minimum replayed days of stale events -- ghost
    workspaces, destroys, renames -- at every attach.
    """
    events_path = tmp_path / "events.jsonl"
    stale_full = (
        '{"timestamp":"2026-01-01T00:00:00Z","type":"DISCOVERY_FULL","event_id":"evt-full",'
        '"source":"mngr/discovery","agents":[],"hosts":[]}'
    )
    old_agent = (
        '{"timestamp":"2026-01-02T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-old",'
        '"source":"mngr/discovery","agent":{}}'
    )
    fresh_provider = (
        '{"timestamp":"2026-01-05T00:00:01Z","type":"DISCOVERY_PROVIDER","event_id":"evt-prov",'
        '"source":"mngr/discovery","provider_name":"local","agents":[],"hosts":[],'
        '"discovery_started_at":"2026-01-05T00:00:00Z","discovery_finished_at":"2026-01-05T00:00:01Z"}'
    )
    prefix = f"{stale_full}\n{old_agent}\n"
    events_path.write_text(f"{prefix}{fresh_provider}\n")

    offset = find_discovery_snapshot_replay_offset(events_path)

    # The replay starts at the provider snapshot's own line (the first event at or after
    # its discovery_started_at), skipping the stale full snapshot and the old event.
    assert offset == len(prefix.encode("utf-8"))


def test_find_replay_offset_returns_min_of_per_provider_latest(temp_config: MngrConfig) -> None:
    """The offset is the earliest among each provider's latest per-provider snapshot."""
    now = datetime.now(timezone.utc)
    # local's snapshot is written first, then modal's; replaying from local's offset
    # still includes modal's snapshot, so the returned offset is local's.
    write_provider_discovery_snapshot(
        temp_config,
        provider_name=ProviderInstanceName("local"),
        agents=(),
        hosts=(),
        discovery_started_at=now,
        discovery_finished_at=now,
    )
    events_path = get_discovery_events_path(temp_config)
    # local's snapshot is the very first line.
    local_offset = 0
    write_provider_discovery_snapshot(
        temp_config,
        provider_name=ProviderInstanceName("modal"),
        agents=(),
        hosts=(),
        discovery_started_at=now,
        discovery_finished_at=now,
    )

    assert find_discovery_snapshot_replay_offset(events_path) == local_offset


def test_find_replay_offset_reaches_back_to_last_non_errored_snapshot(tmp_path: Path) -> None:
    """An errored latest snapshot does not shrink the window past the provider's last healthy one.

    An errored snapshot carries no membership (its read failed), so a replay
    window starting there reconstructs the provider as empty for the whole
    outage. The window must reach the provider's latest non-errored snapshot.
    """
    events_path = tmp_path / "events.jsonl"
    old_agent = (
        '{"timestamp":"2026-01-01T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-old",'
        '"source":"mngr/discovery","agent":{}}'
    )
    healthy = (
        '{"timestamp":"2026-01-02T00:00:01Z","type":"DISCOVERY_PROVIDER","event_id":"evt-ok",'
        '"source":"mngr/discovery","provider_name":"docker","agents":[],"hosts":[],'
        '"discovery_started_at":"2026-01-02T00:00:00Z","discovery_finished_at":"2026-01-02T00:00:01Z"}'
    )
    errored = (
        '{"timestamp":"2026-01-03T00:00:01Z","type":"DISCOVERY_PROVIDER","event_id":"evt-err",'
        '"source":"mngr/discovery","provider_name":"docker","agents":[],"hosts":[],'
        '"error":{"type_name":"ProviderUnavailableError","message":"state container stopped","provider_name":"docker"},'
        '"discovery_started_at":"2026-01-03T00:00:00Z","discovery_finished_at":"2026-01-03T00:00:01Z"}'
    )
    prefix = f"{old_agent}\n"
    events_path.write_text(f"{prefix}{healthy}\n{errored}\n")

    # The first event at or after the healthy snapshot's discovery_started_at is
    # the healthy snapshot's own line.
    assert find_discovery_snapshot_replay_offset(events_path) == len(prefix.encode("utf-8"))


def test_find_replay_offset_warns_on_mid_file_corruption(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    # A leading agent event, then a valid per-provider snapshot, then a corrupt line.
    # The corrupt line is followed by more data, so a warning should be emitted.
    leading_agent = (
        '{"timestamp":"2026-01-01T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-w",'
        '"source":"mngr/discovery","agent":{}}'
    )
    valid_provider = (
        '{"timestamp":"2026-01-02T00:00:00Z","type":"DISCOVERY_PROVIDER","event_id":"evt-x",'
        '"source":"mngr/discovery","provider_name":"local","agents":[],"hosts":[],'
        '"discovery_started_at":"2026-01-02T00:00:00Z","discovery_finished_at":"2026-01-02T00:00:01Z"}'
    )
    valid_agent = (
        '{"timestamp":"2026-01-03T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-y",'
        '"source":"mngr/discovery","agent":{}}'
    )
    leading_line = f"{leading_agent}\n"
    events_path.write_text(f"{leading_line}{valid_provider}\nthis is not json {{{{\n{valid_agent}\n")

    with capture_loguru(level="WARNING") as log_output:
        offset = find_discovery_snapshot_replay_offset(events_path)

    assert offset == len(leading_line.encode("utf-8"))
    assert "Skipped corrupt JSONL line" in log_output.getvalue()


def test_emit_agent_destroyed_writes_to_file(temp_config: MngrConfig) -> None:
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    emit_agent_destroyed(temp_config, agent_id, host_id)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == DiscoveryEventType.AGENT_DESTROYED
    assert data["agent_id"] == str(agent_id)
    assert data["host_id"] == str(host_id)


def test_emit_host_destroyed_writes_to_file(temp_config: MngrConfig) -> None:
    host_id = HostId.generate()
    agent_ids = (AgentId.generate(), AgentId.generate())
    emit_host_destroyed(temp_config, host_id, agent_ids)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == DiscoveryEventType.HOST_DESTROYED
    assert data["host_id"] == str(host_id)
    assert len(data["agent_ids"]) == 2


def test_parse_agent_destroyed_event_round_trips() -> None:
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    timestamp, event_id = _make_envelope_fields()
    event = AgentDestroyedEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        agent_id=agent_id,
        host_id=host_id,
    )
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, AgentDestroyedEvent)
    assert parsed.agent_id == agent_id


def test_parse_host_destroyed_event_round_trips() -> None:
    host_id = HostId.generate()
    agent_ids = (AgentId.generate(),)
    timestamp, event_id = _make_envelope_fields()
    event = HostDestroyedEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host_id=host_id,
        agent_ids=agent_ids,
    )
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, HostDestroyedEvent)
    assert parsed.host_id == host_id
    assert len(parsed.agent_ids) == 1


def test_emit_host_ssh_info_writes_to_file(temp_config: MngrConfig) -> None:
    host_id = HostId.generate()
    ssh = SSHInfo(
        user="root",
        host="remote.example.com",
        port=2222,
        key_path=Path("/tmp/key"),
        command="ssh -i /tmp/key -p 2222 root@remote.example.com",
    )
    emit_host_ssh_info(temp_config, host_id, ssh)

    events_path = get_discovery_events_path(temp_config)
    lines = events_path.read_text().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["type"] == DiscoveryEventType.HOST_SSH_INFO
    assert data["host_id"] == str(host_id)
    assert data["ssh"]["host"] == "remote.example.com"
    assert data["ssh"]["port"] == 2222


def test_parse_host_ssh_info_event_round_trips() -> None:
    host_id = HostId.generate()
    ssh = SSHInfo(
        user="root",
        host="remote.example.com",
        port=2222,
        key_path=Path("/tmp/key"),
        command="ssh -i /tmp/key -p 2222 root@remote.example.com",
    )
    timestamp, event_id = _make_envelope_fields()
    event = HostSSHInfoEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host_id=host_id,
        ssh=ssh,
    )
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, HostSSHInfoEvent)
    assert parsed.host_id == host_id
    assert parsed.ssh.host == "remote.example.com"
    assert parsed.ssh.port == 2222
    assert parsed.ssh.key_path == Path("/tmp/key")


def test_emit_host_ssh_info_writes_published_endpoints(temp_config: MngrConfig) -> None:
    host_id = HostId.generate()
    ssh = SSHInfo(
        user="root",
        host="remote.example.com",
        port=2222,
        key_path=Path("/tmp/key"),
        command="ssh -i /tmp/key -p 2222 root@remote.example.com",
    )
    endpoint = PublishedEndpoint(
        guest_port=59000, protocol=PortProtocol.UDP, host="remote.example.com", host_port=32771
    )
    emit_host_ssh_info(temp_config, host_id, ssh, published_endpoints=(endpoint,))

    line = get_discovery_events_path(temp_config).read_text().splitlines()[0]
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, HostSSHInfoEvent)
    assert parsed.published_endpoints == [endpoint]
    assert json.loads(line)["published_endpoints"] == [
        {"guest_port": 59000, "protocol": "UDP", "host": "remote.example.com", "host_port": 32771}
    ]


def test_parse_host_ssh_info_event_defaults_published_endpoints_for_legacy_lines() -> None:
    """Lines written before the field existed must still parse, reporting no endpoints."""
    legacy = {
        "type": DiscoveryEventType.HOST_SSH_INFO.value,
        "timestamp": "2026-05-21T00:00:00.000000000Z",
        "event_id": "evt-legacy",
        "source": "mngr/discovery",
        "host_id": str(HostId.generate()),
        "ssh": {"user": "root", "host": "h", "port": 22, "key_path": "/tmp/key", "command": "ssh root@h"},
    }
    parsed = parse_discovery_event_line(json.dumps(legacy))
    assert isinstance(parsed, HostSSHInfoEvent)
    assert parsed.published_endpoints == []


def test_resolve_provider_names_returns_none_when_no_file(temp_mngr_ctx: MngrContext) -> None:
    """Should return None when the events file does not exist."""
    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["my-agent"])
    assert result is None


def test_resolve_provider_names_resolves_by_agent_name(temp_mngr_ctx: MngrContext) -> None:
    """Should resolve an agent name to its provider from a full snapshot."""
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("my-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    host = DiscoveredHost(
        host_id=agent.host_id,
        host_name=HostName("docker-host"),
        provider_name=ProviderInstanceName("docker"),
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [host])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["my-agent"])
    assert result == ("docker",)


def test_resolve_provider_names_resolves_by_agent_id(temp_mngr_ctx: MngrContext) -> None:
    """Should resolve an agent ID to its provider from a full snapshot."""
    agent_id = AgentId.generate()
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=agent_id,
        agent_name=AgentName("some-agent"),
        provider_name=ProviderInstanceName("modal"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, [str(agent_id)])
    assert result == ("modal",)


def test_resolve_provider_names_returns_none_for_unknown_identifier(temp_mngr_ctx: MngrContext) -> None:
    """Should return None when any identifier cannot be resolved."""
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("known-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["unknown-agent"])
    assert result is None


def test_resolve_provider_names_returns_none_when_any_identifier_missing(temp_mngr_ctx: MngrContext) -> None:
    """Should return None when even one identifier is unknown (partial match is not enough)."""
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("known-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["known-agent", "unknown-agent"])
    assert result is None


def test_resolve_provider_names_deduplicates_providers(temp_mngr_ctx: MngrContext) -> None:
    """Should deduplicate provider names when multiple agents share a provider."""
    agent1 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-a"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    agent2 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-b"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent1, agent2], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["agent-a", "agent-b"])
    assert result == ("docker",)


def test_resolve_provider_names_unions_providers_for_multiple_agents(temp_mngr_ctx: MngrContext) -> None:
    """Should return the union of providers when agents are on different providers."""
    agent1 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("local-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    agent2 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("docker-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent1, agent2], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["local-agent", "docker-agent"])
    assert result is not None
    assert set(result) == {"local", "docker"}


def test_resolve_provider_names_handles_same_name_on_multiple_providers(temp_mngr_ctx: MngrContext) -> None:
    """When the same agent name exists on multiple providers, should return all of them."""
    agent1 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared-name"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    agent2 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared-name"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent1, agent2], [])

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["shared-name"])
    assert result is not None
    assert set(result) == {"local", "docker"}


def test_resolve_provider_names_replays_incremental_events(temp_mngr_ctx: MngrContext) -> None:
    """Should pick up agents added via incremental events after the snapshot."""
    # Start with a snapshot containing one agent
    agent1 = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("old-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent1], [])

    # Add a new agent via an incremental event
    new_agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("new-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    emit_agent_discovered(temp_mngr_ctx.config, new_agent)

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["new-agent"])
    assert result == ("docker",)


def test_resolve_provider_names_respects_destroy_events_by_id(temp_mngr_ctx: MngrContext) -> None:
    """Should not resolve destroyed agents by ID."""
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("destroyed-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [])
    emit_agent_destroyed(temp_mngr_ctx.config, agent_id, host_id)

    # By ID should fail (destroyed)
    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, [str(agent_id)])
    assert result is None


def test_resolve_provider_names_respects_destroy_events_by_name(temp_mngr_ctx: MngrContext) -> None:
    """Should not resolve destroyed agents by name."""
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("destroyed-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [])
    emit_agent_destroyed(temp_mngr_ctx.config, agent_id, host_id)

    # By name should also fail (destroyed)
    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["destroyed-agent"])
    assert result is None


def test_resolve_provider_names_with_no_snapshot_only_incremental(temp_mngr_ctx: MngrContext) -> None:
    """Should work with only incremental events (no full snapshot)."""
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("incremental-agent"),
        provider_name=ProviderInstanceName("modal"),
        certified_data={},
    )
    emit_agent_discovered(temp_mngr_ctx.config, agent)

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["incremental-agent"])
    assert result == ("modal",)


def test_resolve_provider_names_from_legacy_full_snapshot(temp_mngr_ctx: MngrContext) -> None:
    """Back-compat: resolution still works from a historical DISCOVERY_FULL snapshot on disk.

    Old discovery logs predating per-provider snapshots contain DISCOVERY_FULL lines;
    ``_replay_discovery_events_into_maps`` must keep tolerating them.
    """
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("legacy-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    timestamp, event_id = _make_envelope_fields()
    legacy_event = FullDiscoverySnapshotEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        agents=(agent,),
        hosts=(),
    )
    append_discovery_event(temp_mngr_ctx.config, legacy_event)

    result = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["legacy-agent"])
    assert result == ("docker",)


def _seed_local_host_snapshot(
    mngr_ctx: MngrContext,
    local_provider: LocalProviderInstance,
    agent_name: str,
) -> tuple[AgentId, HostId]:
    """Write a per-provider snapshot with one agent on the real local host.

    Returns the agent ID and host ID so tests can resolve by either.
    """
    host_id = local_provider.host_id
    agent_id = AgentId.generate()
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName(agent_name),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    host = DiscoveredHost(
        host_id=host_id,
        host_name=HostName(LOCAL_HOST_NAME),
        provider_name=ProviderInstanceName("local"),
    )
    _write_provider_snapshots(mngr_ctx.config, [agent], [host])
    return agent_id, host_id


def test_resolve_hosts_resolves_agent_name_to_host(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """An agent name in the event stream resolves to its host without SSH."""
    _agent_id, host_id = _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "stoppable-agent")

    resolved = resolve_hosts_for_identifiers(temp_mngr_ctx, ["stoppable-agent"])

    assert set(resolved.keys()) == {"stoppable-agent"}
    result = resolved["stoppable-agent"]
    assert isinstance(result, ResolvedAgentHost)
    assert result.host_id == host_id
    assert result.provider_name == ProviderInstanceName("local")


def test_resolve_hosts_resolves_agent_id_to_host(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """An agent ID in the event stream resolves to its host."""
    agent_id, host_id = _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "by-id-agent")

    resolved = resolve_hosts_for_identifiers(temp_mngr_ctx, [str(agent_id)])

    assert resolved[str(agent_id)].host_id == host_id


def test_resolve_hosts_raises_when_no_event_stream(temp_mngr_ctx: MngrContext) -> None:
    """With no discovery event stream, resolution cannot proceed and raises."""
    with pytest.raises(AgentNotFoundError):
        resolve_hosts_for_identifiers(temp_mngr_ctx, ["any-agent"])


def test_resolve_hosts_raises_for_unknown_identifier(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """An identifier absent from the event stream raises AgentNotFoundError."""
    _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "known-agent")

    with pytest.raises(AgentNotFoundError):
        resolve_hosts_for_identifiers(temp_mngr_ctx, ["unknown-agent"])


def test_resolve_hosts_returns_recorded_host_without_validating_existence(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """Resolution maps to the recorded host_id without scanning live hosts.

    Existence of the host is deliberately not checked here -- the caller
    validates it when it fetches the host via the provider's SSH-free
    ``get_host`` (see the stop-command tests). So even a host_id that no
    longer exists resolves at this layer, which keeps resolution a pure,
    SSH-free read of the event stream.
    """
    stale_host_id = HostId.generate()
    agent = DiscoveredAgent(
        host_id=stale_host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("orphan-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    host = DiscoveredHost(
        host_id=stale_host_id,
        host_name=HostName(LOCAL_HOST_NAME),
        provider_name=ProviderInstanceName("local"),
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [agent], [host])

    resolved = resolve_hosts_for_identifiers(temp_mngr_ctx, ["orphan-agent"])
    assert resolved["orphan-agent"].host_id == stale_host_id


def test_resolve_hosts_respects_destroy_events(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """An agent destroyed after the snapshot must not resolve."""
    agent_id, host_id = _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "doomed-agent")
    emit_agent_destroyed(temp_mngr_ctx.config, agent_id, host_id)

    with pytest.raises(AgentNotFoundError):
        resolve_hosts_for_identifiers(temp_mngr_ctx, ["doomed-agent"])


def test_resolve_hosts_picks_up_incremental_agent_event(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """An agent added via an incremental event after the snapshot resolves."""
    host_id = local_provider.host_id
    emit_host_discovered(
        temp_mngr_ctx.config,
        DiscoveredHost(
            host_id=host_id,
            host_name=HostName(LOCAL_HOST_NAME),
            provider_name=ProviderInstanceName("local"),
        ),
    )
    new_agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("incremental-host-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    emit_agent_discovered(temp_mngr_ctx.config, new_agent)

    resolved = resolve_hosts_for_identifiers(temp_mngr_ctx, ["incremental-host-agent"])
    assert resolved["incremental-host-agent"].host_id == host_id


def _iso_at(at: datetime) -> IsoTimestamp:
    return IsoTimestamp(format_nanosecond_iso_timestamp(at))


def _agent_discovered_event_at(agent: DiscoveredAgent, at: datetime) -> AgentDiscoveryEvent:
    return AgentDiscoveryEvent(
        timestamp=_iso_at(at),
        event_id=EventId(generate_log_event_id()),
        source=DISCOVERY_EVENT_SOURCE,
        agent=agent,
    )


def _agent_destroyed_event_at(agent: DiscoveredAgent, at: datetime) -> AgentDestroyedEvent:
    return AgentDestroyedEvent(
        timestamp=_iso_at(at),
        event_id=EventId(generate_log_event_id()),
        source=DISCOVERY_EVENT_SOURCE,
        agent_id=agent.agent_id,
        host_id=agent.host_id,
    )


def test_replay_retains_agent_created_during_snapshot_span(temp_mngr_ctx: MngrContext) -> None:
    """An agent created mid-discovery is not dropped by a stale snapshot.

    The create event precedes a per-provider snapshot whose read began before the create
    (so the snapshot omits the agent). The span-aware replay must keep the agent --
    otherwise a freshly-created agent would vanish from resolution until the next poll.
    resolve_provider_names has no live fallback, so a non-None result proves the *replay*
    retained the agent rather than a live rescan masking the bug.
    """
    config = temp_mngr_ctx.config
    span_start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    created_at = span_start + timedelta(seconds=1)
    span_end = span_start + timedelta(seconds=2)
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("raced-in-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    append_discovery_event(config, _agent_discovered_event_at(agent, created_at))
    append_discovery_event(
        config,
        make_provider_discovery_snapshot_event(
            provider_name=ProviderInstanceName("local"),
            agents=(),
            hosts=(),
            discovery_started_at=span_start,
            discovery_finished_at=span_end,
        ),
    )

    resolved = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["raced-in-agent"])
    assert resolved == ("local",)


def test_replay_does_not_resurrect_agent_destroyed_during_snapshot_span(temp_mngr_ctx: MngrContext) -> None:
    """An agent destroyed mid-discovery is not resurrected by a stale snapshot that still lists it.

    The destroy event lands during a snapshot's discovery span, so the snapshot (whose
    read began before the destroy) still reports the agent alive. The span-aware replay
    must honor the newer destroy, leaving the agent unresolved.
    """
    config = temp_mngr_ctx.config
    span_start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    discovered_at = span_start + timedelta(seconds=1)
    destroyed_at = span_start + timedelta(seconds=2)
    span_end = span_start + timedelta(seconds=3)
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("doomed-raced-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    append_discovery_event(config, _agent_discovered_event_at(agent, discovered_at))
    append_discovery_event(config, _agent_destroyed_event_at(agent, destroyed_at))
    append_discovery_event(
        config,
        make_provider_discovery_snapshot_event(
            provider_name=ProviderInstanceName("local"),
            agents=(agent,),
            hosts=(),
            discovery_started_at=span_start,
            discovery_finished_at=span_end,
        ),
    )

    resolved = resolve_provider_names_for_identifiers(temp_mngr_ctx, ["doomed-raced-agent"])
    assert resolved is None


def _provider_snapshot_event_at(
    provider_name: str,
    agents: tuple[DiscoveredAgent, ...],
    at: datetime,
    error: DiscoveryError | None = None,
) -> ProviderDiscoverySnapshotEvent:
    """Build a per-provider snapshot whose envelope timestamp equals its discovery span."""
    return ProviderDiscoverySnapshotEvent(
        timestamp=_iso_at(at),
        event_id=EventId(generate_log_event_id()),
        source=DISCOVERY_EVENT_SOURCE,
        provider_name=ProviderInstanceName(provider_name),
        agents=agents,
        hosts=(),
        error=error,
        discovery_started_at=at,
        discovery_finished_at=at,
    )


def _docker_unavailable_error() -> DiscoveryError:
    return DiscoveryError(
        type_name="ProviderUnavailableError",
        message="Provider 'docker' is not available: Docker state container is stopped",
        provider_name=ProviderInstanceName("docker"),
    )


def test_replay_retains_provider_agents_across_errored_snapshots(temp_mngr_ctx: MngrContext) -> None:
    """Errored snapshots (agents unread) must not erase a provider's known agents from resolution.

    While a provider is down (e.g. the docker state container is stopped), its
    snapshots carry an error and no agents. Per the event contract, absence from
    an errored snapshot means "unread", not "gone" -- forgetting the agents makes
    resolution fall back to a full all-provider scan, which can stall for a minute
    on an unrelated unreachable provider.
    """
    config = temp_mngr_ctx.config
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("outage-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    # Another provider's older snapshot holds the replay window open far enough
    # to include docker's healthy snapshot below, isolating the retention rule
    # from the window rule.
    append_discovery_event(config, _provider_snapshot_event_at("modal", (), base))
    append_discovery_event(config, _provider_snapshot_event_at("docker", (agent,), base + timedelta(minutes=1)))
    for minutes in (2, 3):
        append_discovery_event(
            config,
            _provider_snapshot_event_at(
                "docker", (), base + timedelta(minutes=minutes), error=_docker_unavailable_error()
            ),
        )

    assert resolve_provider_names_for_identifiers(temp_mngr_ctx, [str(agent.agent_id)]) == ("docker",)


def test_replay_window_reaches_last_healthy_snapshot_when_provider_is_errored(temp_mngr_ctx: MngrContext) -> None:
    """Resolution reaches back past an errored tail to the provider's last agent-carrying snapshot.

    A window derived from each provider's *latest* snapshot starts at the errored
    one -- which carries no agents -- so the provider's membership would be
    unrecoverable for as long as the outage lasts. The window must instead reach
    the provider's latest non-errored snapshot.
    """
    config = temp_mngr_ctx.config
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("outage-window-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    append_discovery_event(config, _provider_snapshot_event_at("docker", (agent,), base))
    for minutes in (1, 2):
        append_discovery_event(
            config,
            _provider_snapshot_event_at(
                "docker", (), base + timedelta(minutes=minutes), error=_docker_unavailable_error()
            ),
        )

    assert resolve_provider_names_for_identifiers(temp_mngr_ctx, [str(agent.agent_id)]) == ("docker",)


def _live_discovery_fallback(mngr_ctx: MngrContext, identifiers: Sequence[str]) -> list[DiscoveredAgent]:
    """Test stand-in for the live-discovery fallback the stop CLI injects into resolution."""
    agents_by_host = discover_hosts_and_agents(
        mngr_ctx,
        provider_names=None,
        agent_identifiers=tuple(identifiers),
        include_destroyed=False,
        reset_caches=False,
    ).agents_by_host
    return [agent for agent_refs in agents_by_host.values() for agent in agent_refs]


def test_resolve_hosts_falls_back_to_live_discovery_for_agent_absent_from_stream(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """An agent present live but absent from the event stream still resolves via live fallback.

    Models an agent created during an in-flight discovery span: it exists on its host but
    the latest on-disk snapshot omits it. ``resolve_hosts_for_identifiers`` must consult the
    injected live-discovery fallback rather than raising, so ``mngr stop`` can act on a
    just-created agent (read-after-write).
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    create_test_agent_state(host, tmp_path, "fresh-unstreamed-agent")
    # Seed an unrelated per-provider snapshot so the stream exists but lacks this agent.
    _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "unrelated-agent")

    resolved = resolve_hosts_for_identifiers(
        temp_mngr_ctx,
        ["fresh-unstreamed-agent"],
        live_discovery_fallback=lambda identifiers: _live_discovery_fallback(temp_mngr_ctx, identifiers),
    )
    assert resolved["fresh-unstreamed-agent"].host_id == host.id


def test_resolve_hosts_without_fallback_still_raises_for_absent_agent(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """Without an injected fallback, an identifier absent from the stream still raises."""
    _seed_local_host_snapshot(temp_mngr_ctx, local_provider, "present-agent")
    with pytest.raises(AgentNotFoundError):
        resolve_hosts_for_identifiers(temp_mngr_ctx, ["never-existed-agent"])


def test_discovery_stream_emit_line_emits_valid_json_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test")
    event = make_agent_discovery_event(make_test_discovered_agent())
    line = json.dumps(event.model_dump(mode="json"))

    _discovery_stream_emit_line(line, warner, emitted_ids, lock, None)

    captured = capsys.readouterr()
    assert captured.out.strip()
    parsed = json.loads(captured.out.strip())
    assert parsed["type"] == DiscoveryEventType.AGENT_DISCOVERED


def test_discovery_stream_emit_line_deduplicates_by_event_id(capsys: pytest.CaptureFixture[str]) -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test")
    event = make_agent_discovery_event(make_test_discovered_agent())
    line = json.dumps(event.model_dump(mode="json"))

    # Emit the same event twice
    _discovery_stream_emit_line(line, warner, emitted_ids, lock, None)
    _discovery_stream_emit_line(line, warner, emitted_ids, lock, None)

    captured = capsys.readouterr()
    # Only one line should be emitted
    output_lines = [ln for ln in captured.out.splitlines() if ln.strip()]
    assert len(output_lines) == 1


def test_discovery_stream_emit_line_skips_empty_lines(capsys: pytest.CaptureFixture[str]) -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test")

    _discovery_stream_emit_line("", warner, emitted_ids, lock, None)
    _discovery_stream_emit_line("   ", warner, emitted_ids, lock, None)

    captured = capsys.readouterr()
    assert captured.out == ""


def test_discovery_stream_emit_line_skips_invalid_json(capsys: pytest.CaptureFixture[str]) -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test")

    _discovery_stream_emit_line("{invalid json}", warner, emitted_ids, lock, None)

    captured = capsys.readouterr()
    assert captured.out == ""


def test_discovery_stream_emit_line_warns_on_mid_stream_corruption() -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test stream")
    event = make_agent_discovery_event(make_test_discovered_agent())
    valid_line = json.dumps(event.model_dump(mode="json"))

    with capture_loguru(level="WARNING") as log_output:
        # Buffered: not yet flushed
        _discovery_stream_emit_line("garbage{", warner, emitted_ids, lock, lambda _: None)
        # Subsequent valid line proves the malformed line was not at EOF
        _discovery_stream_emit_line(valid_line, warner, emitted_ids, lock, lambda _: None)
    assert "Skipped corrupt JSONL line in test stream" in log_output.getvalue()


def test_discovery_stream_emit_line_uses_callback_when_provided() -> None:
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test")
    event = make_agent_discovery_event(make_test_discovered_agent())
    line = json.dumps(event.model_dump(mode="json"))
    received_lines: list[str] = []

    _discovery_stream_emit_line(line, warner, emitted_ids, lock, received_lines.append)

    assert len(received_lines) == 1
    parsed = json.loads(received_lines[0])
    assert parsed["type"] == DiscoveryEventType.AGENT_DISCOVERED


def test_discovery_stream_tail_detects_new_content(temp_config: MngrConfig) -> None:
    events_path = get_discovery_events_path(temp_config)

    # Write an initial event
    emit_agent_discovered(temp_config, make_test_discovered_agent())
    initial_offset = events_path.stat().st_size

    emitted_ids: set[str] = set()
    lock = Lock()
    stop_event = threading.Event()
    captured_lines: list[str] = []
    warner = MalformedJsonLineWarner(source_description="test")

    # Start tail thread with on_line callback instead of manipulating sys.stdout
    tail = threading.Thread(
        target=tail_discovery_events_from_offset,
        args=(events_path, initial_offset, stop_event, emitted_ids, lock, warner, captured_lines.append),
        daemon=True,
    )
    tail.start()

    # Write a new event while the tail is running
    emit_agent_discovered(temp_config, make_test_discovered_agent())

    # Poll until the tail thread picks up the new event
    poll_until(lambda: len(captured_lines) >= 1, timeout=5.0)

    stop_event.set()
    tail.join(timeout=5.0)

    # The tail should have picked up the new event
    assert len(captured_lines) == 1


def test_discovery_stream_tail_preserves_partial_writes(tmp_path: Path) -> None:
    """Regression test: the tail loop must not advance past a partial-write line.

    Before the fix, a poll that ended in a mid-flush partial line would parse
    the partial as malformed JSON and advance byte_offset past it; the rest of
    that line, written later, was never re-read and was silently lost.
    """
    events_path = tmp_path / "events.jsonl"
    events_path.touch()

    captured_lines: list[str] = []
    stop_event = threading.Event()
    emitted_ids: set[str] = set()
    lock = Lock()
    warner = MalformedJsonLineWarner(source_description="test partial")

    tail = threading.Thread(
        target=tail_discovery_events_from_offset,
        args=(events_path, 0, stop_event, emitted_ids, lock, warner, captured_lines.append),
        daemon=True,
    )
    tail.start()

    event_1 = make_agent_discovery_event(make_test_discovered_agent())
    event_2 = make_agent_discovery_event(make_test_discovered_agent())
    line_1 = json.dumps(event_1.model_dump(mode="json")) + "\n"
    line_2 = json.dumps(event_2.model_dump(mode="json")) + "\n"
    split_at = len(line_2) // 2
    partial_2 = line_2[:split_at]
    rest_2 = line_2[split_at:]

    try:
        # First write: a complete line followed by half of the second line (no trailing newline).
        with open(events_path, "w") as f:
            f.write(line_1 + partial_2)

        poll_until(lambda: len(captured_lines) >= 1, timeout=5.0)

        # Now flush the rest of the second line.
        with open(events_path, "a") as f:
            f.write(rest_2)

        poll_until(lambda: len(captured_lines) >= 2, timeout=5.0)
    finally:
        stop_event.set()
        tail.join(timeout=5.0)

    assert len(captured_lines) == 2
    parsed_ids = {json.loads(line)["event_id"] for line in captured_lines}
    assert parsed_ids == {str(event_1.event_id), str(event_2.event_id)}


_REPLAY_FINISHED: Final[str] = "<replay finished>"


def test_tail_discovery_events_file_emits_cached_snapshot_then_tails(temp_config: MngrConfig) -> None:
    """tail_discovery_events_file emits the latest cached snapshot on attach, says the
    replay is over, then picks up events appended by another writer -- a pure consumer
    that never polls."""
    events_path = get_discovery_events_path(temp_config)
    cached_agent = make_test_discovered_agent()
    _write_provider_snapshots(temp_config, [cached_agent], [])

    captured_lines: list[str] = []
    stop_event = threading.Event()
    tail = threading.Thread(
        target=tail_discovery_events_file,
        args=(events_path, stop_event, captured_lines.append, lambda: captured_lines.append(_REPLAY_FINISHED)),
        daemon=True,
    )
    tail.start()
    try:
        # The cached per-provider snapshot is emitted immediately on attach, and then
        # the replay is reported finished.
        assert poll_until(lambda: _REPLAY_FINISHED in captured_lines, timeout=5.0)
        assert captured_lines.index(_REPLAY_FINISHED) == 1
        snapshot = parse_discovery_event_line(captured_lines[0])
        assert isinstance(snapshot, ProviderDiscoverySnapshotEvent)
        assert any(agent.agent_id == cached_agent.agent_id for agent in snapshot.agents)

        # An event appended by another writer afterwards is tailed.
        appended_agent = make_test_discovered_agent()
        emit_agent_discovered(temp_config, appended_agent)
        assert poll_until(lambda: len(captured_lines) >= 3, timeout=5.0)
    finally:
        stop_event.set()
        tail.join(timeout=5.0)

    appended = parse_discovery_event_line(captured_lines[-1])
    assert isinstance(appended, AgentDiscoveryEvent)
    assert appended.agent.agent_id == appended_agent.agent_id


def test_tail_discovery_events_file_waits_for_absent_file(temp_config: MngrConfig) -> None:
    """If the events file does not exist yet, the tailer says the (empty) replay is over
    rather than failing, then emits events once a writer creates it (the minds startup race)."""
    events_path = get_discovery_events_path(temp_config)
    assert not events_path.exists()

    captured_lines: list[str] = []
    stop_event = threading.Event()
    tail = threading.Thread(
        target=tail_discovery_events_file,
        args=(events_path, stop_event, captured_lines.append, lambda: captured_lines.append(_REPLAY_FINISHED)),
        daemon=True,
    )
    tail.start()
    try:
        assert poll_until(lambda: _REPLAY_FINISHED in captured_lines, timeout=5.0)
        _write_provider_snapshots(temp_config, [make_test_discovered_agent()], [])
        assert poll_until(lambda: len(captured_lines) >= 2, timeout=5.0)
    finally:
        stop_event.set()
        tail.join(timeout=5.0)

    assert captured_lines[0] == _REPLAY_FINISHED
    assert isinstance(parse_discovery_event_line(captured_lines[1]), ProviderDiscoverySnapshotEvent)


def _fold_into_aggregator(lines: Sequence[str]) -> DiscoveryStateAggregator:
    aggregator = DiscoveryStateAggregator()
    for line in lines:
        event = parse_discovery_event_line(line)
        if event is not None:
            aggregator.apply_event(event)
    return aggregator


def _assert_same_aggregate_state(actual: DiscoveryStateAggregator, expected: DiscoveryStateAggregator) -> None:
    assert actual.get_agent_by_instance() == expected.get_agent_by_instance()
    assert actual.get_host_by_id() == expected.get_host_by_id()
    assert actual.get_error_by_provider_name() == expected.get_error_by_provider_name()
    assert actual.get_unknown_agent_instances() == expected.get_unknown_agent_instances()
    assert actual.get_unknown_host_ids() == expected.get_unknown_host_ids()
    actual_providers = {provider.provider_name: provider for provider in actual.get_providers()}
    expected_providers = {provider.provider_name: provider for provider in expected.get_providers()}
    assert actual_providers == expected_providers
    assert actual.get_last_snapshot_at() == expected.get_last_snapshot_at()


def test_tail_attach_skips_superseded_provider_snapshots(temp_config: MngrConfig) -> None:
    """The attach replay skips snapshots superseded by their provider's latest one(s),
    folds to the same state as the full backlog, and summarizes what it skipped.

    A provider that stopped writing (removed from config, or erroring for days) pins
    the replay window at its last healthy snapshot, so the backlog holds one snapshot
    per discovery cycle of that gap; re-folding each of them made a long-gap attach
    take minutes for a net-nil effect.
    """
    events_path = get_discovery_events_path(temp_config)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    modal = ProviderInstanceName("modal")
    modal_error = DiscoveryError(type_name="RuntimeError", message="modal API down", provider_name=modal)
    # docker's lone healthy snapshot pins the replay window at the start of the file.
    docker_snapshot = write_provider_discovery_snapshot(
        temp_config,
        provider_name=ProviderInstanceName("docker"),
        agents=[make_test_discovered_agent()],
        hosts=[],
        discovery_started_at=base,
        discovery_finished_at=base + timedelta(minutes=1),
    )
    # Superseded: a clean snapshot older than modal's latest clean one.
    write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[make_test_discovered_agent()],
        hosts=[],
        discovery_started_at=base + timedelta(hours=1),
        discovery_finished_at=base + timedelta(hours=1, minutes=1),
    )
    latest_clean = write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[make_test_discovered_agent()],
        hosts=[],
        discovery_started_at=base + timedelta(hours=2),
        discovery_finished_at=base + timedelta(hours=2, minutes=1),
    )
    # Superseded: an errored snapshot older than modal's latest errored one.
    write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[],
        hosts=[],
        discovery_started_at=base + timedelta(hours=3),
        discovery_finished_at=base + timedelta(hours=3, minutes=1),
        error=modal_error,
    )
    latest_errored = write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[],
        hosts=[],
        discovery_started_at=base + timedelta(hours=4),
        discovery_finished_at=base + timedelta(hours=4, minutes=1),
        error=modal_error,
    )

    captured_lines: list[str] = []
    stop_event = threading.Event()
    tail = threading.Thread(
        target=tail_discovery_events_file,
        args=(events_path, stop_event, captured_lines.append, lambda: None),
        daemon=True,
    )
    with capture_loguru(level="INFO") as log_output:
        tail.start()
        try:
            # The attach emits the three still-effective snapshots in one synchronous
            # pass, so seeing the third proves the superseded ones were not emitted
            # before it.
            poll_until(lambda: len(captured_lines) >= 3, timeout=5.0)
            # A snapshot appended after the attach scan is newer than anything scanned
            # and must be emitted even though it is not an attach-time keeper.
            appended = write_provider_discovery_snapshot(
                temp_config,
                provider_name=modal,
                agents=[make_test_discovered_agent()],
                hosts=[],
                discovery_started_at=base + timedelta(hours=5),
                discovery_finished_at=base + timedelta(hours=5, minutes=1),
            )
            poll_until(lambda: len(captured_lines) >= 4, timeout=5.0)
        finally:
            stop_event.set()
            tail.join(timeout=5.0)

    emitted_ids = {json.loads(line)["event_id"] for line in captured_lines}
    assert emitted_ids == {
        str(docker_snapshot.event_id),
        str(latest_clean.event_id),
        str(latest_errored.event_id),
        str(appended.event_id),
    }
    # The filtered stream reconstructs the identical world to a full-backlog replay.
    _assert_same_aggregate_state(
        _fold_into_aggregator(captured_lines),
        _fold_into_aggregator(events_path.read_text().splitlines()),
    )
    # The skipped snapshots are the on-disk record of the gap, so the attach summarizes
    # them: one counted line for modal (2 skipped, 1 errored) with its distinct error
    # message preserved, nothing for docker.
    log_text = log_output.getvalue()
    assert "skipped 2 superseded discovery snapshot(s) for provider modal (1 errored" in log_text
    assert "1x of the snapshots skipped for provider modal carried RuntimeError: modal API down" in log_text
    assert "for provider docker" not in log_text


def test_tail_attach_keeps_latest_snapshot_carrying_provider_config(temp_config: MngrConfig) -> None:
    """A superseded-looking snapshot is still emitted when it holds the provider's
    latest non-None ``provider`` config, which later snapshots never overwrite."""
    events_path = get_discovery_events_path(temp_config)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    modal = ProviderInstanceName("modal")
    discovered_provider = make_discovered_provider(
        modal, ProviderInstanceConfig(backend=ProviderBackendName("modal"), is_enabled=True)
    )
    with_config = write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[],
        hosts=[],
        discovery_started_at=base,
        discovery_finished_at=base + timedelta(minutes=1),
        provider=discovered_provider,
    )
    latest_clean = write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[],
        hosts=[],
        discovery_started_at=base + timedelta(hours=1),
        discovery_finished_at=base + timedelta(hours=1, minutes=1),
    )
    latest_errored = write_provider_discovery_snapshot(
        temp_config,
        provider_name=modal,
        agents=[],
        hosts=[],
        discovery_started_at=base + timedelta(hours=2),
        discovery_finished_at=base + timedelta(hours=2, minutes=1),
        error=DiscoveryError(type_name="RuntimeError", message="modal API down", provider_name=modal),
    )

    captured_lines: list[str] = []
    stop_event = threading.Event()
    tail = threading.Thread(
        target=tail_discovery_events_file,
        args=(events_path, stop_event, captured_lines.append, lambda: None),
        daemon=True,
    )
    tail.start()
    try:
        poll_until(lambda: len(captured_lines) >= 3, timeout=5.0)
    finally:
        stop_event.set()
        tail.join(timeout=5.0)

    emitted_ids = {json.loads(line)["event_id"] for line in captured_lines}
    assert emitted_ids == {
        str(with_config.event_id),
        str(latest_clean.event_id),
        str(latest_errored.event_id),
    }
    _assert_same_aggregate_state(
        _fold_into_aggregator(captured_lines),
        _fold_into_aggregator(events_path.read_text().splitlines()),
    )


def test_emit_lines_from_offset_warns_on_corruption_across_calls(tmp_path: Path) -> None:
    """Regression test: a single shared warner across phase reads must surface
    mid-file corruption that straddles phase boundaries.

    Before the fix, run_discovery_stream used a fresh MalformedJsonLineWarner
    for each synchronous phase, so a malformed line at the end of phase 1's
    read window was buffered, then silently discarded when phase 1 ended -- no
    warning fired even when phase 3 (or the tail) later read valid data after it.
    """
    events_path = tmp_path / "events.jsonl"
    valid_full = (
        '{"timestamp":"2026-01-01T00:00:00Z","type":"DISCOVERY_FULL","event_id":"evt-x",'
        '"source":"mngr/discovery","agents":[],"hosts":[]}'
    )
    valid_agent = (
        '{"timestamp":"2026-01-02T00:00:00Z","type":"AGENT_DISCOVERED","event_id":"evt-y",'
        '"source":"mngr/discovery","agent":{}}'
    )
    # Phase 1 input: valid snapshot then a malformed line at the end of the read window.
    events_path.write_text(f"{valid_full}\nthis is not json {{{{\n")

    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    emitted_ids: set[str] = set()
    lock = Lock()
    captured: list[str] = []

    with capture_loguru(level="WARNING") as log_output:
        # Phase 1: read from start to current EOF.
        _emit_lines_from_offset(events_path, 0, warner, emitted_ids, lock, captured.append)
        # The malformed line is buffered; nothing has flushed it yet.
        assert "Skipped corrupt JSONL line" not in log_output.getvalue()

        # Simulate data appended between phases (e.g. by the background sync).
        with open(events_path, "a") as f:
            f.write(f"{valid_agent}\n")

        # Phase 3 re-reads from the same offset after the sync. With a shared
        # warner, the buffered malformed line gets flushed when this read sees
        # the new valid line.
        _emit_lines_from_offset(events_path, 0, warner, emitted_ids, lock, captured.append)

    assert "Skipped corrupt JSONL line" in log_output.getvalue()


def test_emit_lines_from_offset_holds_back_partial_last_line(tmp_path: Path) -> None:
    """Regression test: a partial trailing line at the time of phase-1 read must be
    held back so the tail thread can re-read it in one piece once the writer flushes.

    Before the fix, _emit_lines_from_offset used Python's text-mode line iterator,
    which yields a trailing partial line. The partial got buffered in the warner
    as malformed, the returned offset advanced past it, the tail thread started at
    the post-partial position, and when the writer flushed the rest the tail saw
    only the suffix -- losing the event and producing two misleading mid-file-
    corruption warnings about its two halves.
    """
    events_path = tmp_path / "events.jsonl"
    event_1 = make_agent_discovery_event(make_test_discovered_agent())
    event_2 = make_agent_discovery_event(make_test_discovered_agent())
    line_1 = json.dumps(event_1.model_dump(mode="json")) + "\n"
    line_2 = json.dumps(event_2.model_dump(mode="json")) + "\n"
    split_at = len(line_2) // 2
    partial_2 = line_2[:split_at]
    rest_2 = line_2[split_at:]
    events_path.write_text(line_1 + partial_2)

    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    emitted_ids: set[str] = set()
    lock = Lock()
    captured: list[str] = []

    with capture_loguru(level="WARNING") as log_output:
        # Phase 1: should consume only line_1 and hold back the partial.
        consumed_offset = _emit_lines_from_offset(events_path, 0, warner, emitted_ids, lock, captured.append)

        # Writer flushes the rest of line_2.
        with open(events_path, "a") as f:
            f.write(rest_2)

        # Tail-equivalent read from the consumed_offset must reconstruct line_2.
        with open(events_path, "rb") as f:
            f.seek(consumed_offset)
            new_content = f.read().decode("utf-8")
        # The remainder must contain the full reconstructed line_2 (partial + rest)
        # exactly once -- not just the rest_2 suffix.
        assert new_content == partial_2 + rest_2

    # No false mid-file-corruption warnings about the partial line should fire.
    assert "Skipped corrupt JSONL line" not in log_output.getvalue()
    # Phase 1 emitted exactly one event (line_1).
    assert len(captured) == 1
    assert json.loads(captured[0])["event_id"] == str(event_1.event_id)


def test_rotate_discovery_events_does_nothing_when_file_is_small(tmp_path: Path) -> None:
    """Rotation should not trigger when the file is below the size threshold."""
    events_path = tmp_path / "events.jsonl"
    events_path.write_text('{"type":"test"}\n')

    _rotate_discovery_events_if_needed(events_path)

    # File should still exist and no rotated files should be created
    assert events_path.exists()
    rotated = [f for f in tmp_path.iterdir() if f.name.startswith("events.jsonl.")]
    assert len(rotated) == 0


def test_rotate_discovery_events_does_nothing_when_file_missing(tmp_path: Path) -> None:
    """Rotation should do nothing when the events file does not exist."""
    events_path = tmp_path / "events.jsonl"
    _rotate_discovery_events_if_needed(events_path)
    assert not events_path.exists()


def test_rotate_discovery_events_rotates_when_threshold_exceeded(tmp_path: Path) -> None:
    """Rotation should rename the file when it exceeds the size threshold."""
    events_path = tmp_path / "events.jsonl"
    events_path.write_text("")
    # Use truncate to set file size to exactly the threshold without writing real data
    with open(events_path, "ab") as f:
        f.truncate(_DISCOVERY_MAX_FILE_SIZE_BYTES)

    _rotate_discovery_events_if_needed(events_path)

    # The original file should have been renamed
    assert not events_path.exists()
    rotated = [f for f in tmp_path.iterdir() if f.name.startswith("events.jsonl.")]
    assert len(rotated) == 1


def test_rotate_discovery_events_cleans_up_old_rotated_files(tmp_path: Path) -> None:
    """Rotation should remove old rotated files beyond the max count."""
    events_path = tmp_path / "events.jsonl"

    # Create several pre-existing rotated files (more than the max of 1)
    (tmp_path / "events.jsonl.20250101000000000000").write_text("old1\n")
    (tmp_path / "events.jsonl.20250201000000000000").write_text("old2\n")
    (tmp_path / "events.jsonl.20250301000000000000").write_text("old3\n")

    # Create the current file at the threshold size
    events_path.write_text("")
    with open(events_path, "ab") as f:
        f.truncate(_DISCOVERY_MAX_FILE_SIZE_BYTES)

    _rotate_discovery_events_if_needed(events_path)

    # After rotation, there should be at most _DISCOVERY_MAX_ROTATED_COUNT (1) rotated files
    # plus the newly rotated file = the newest rotated file should survive
    rotated = sorted(f for f in tmp_path.iterdir() if f.name.startswith("events.jsonl."))
    # With max_rotated_count=1, only the newest file should remain
    assert len(rotated) == 1


def _write_same_id_agent_on_two_hosts(
    config: MngrConfig, local_provider: LocalProviderInstance
) -> tuple[AgentId, HostId, HostId]:
    """Seed snapshots with one shared agent id on the local host and a second host.

    Returns ``(shared_agent_id, host_id_a, host_id_b)`` where host A is the local
    provider's host -- the migration-overlap setup used by the duplicate-id tests.
    """
    shared_agent_id = AgentId.generate()
    host_id_a = local_provider.host_id
    host_id_b = HostId.generate()
    agents = [
        DiscoveredAgent(
            host_id=host_id,
            agent_id=shared_agent_id,
            agent_name=AgentName("migrating-agent"),
            provider_name=ProviderInstanceName("local"),
            certified_data={},
        )
        for host_id in (host_id_a, host_id_b)
    ]
    hosts = [
        DiscoveredHost(
            host_id=host_id_a, host_name=HostName(LOCAL_HOST_NAME), provider_name=ProviderInstanceName("local")
        ),
        DiscoveredHost(
            host_id=host_id_b, host_name=HostName("other-host"), provider_name=ProviderInstanceName("local")
        ),
    ]
    _write_provider_snapshots(config, agents, hosts)
    return shared_agent_id, host_id_a, host_id_b


def test_resolve_hosts_raises_disambiguation_for_agent_id_on_multiple_hosts(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """A bare agent id spanning two hosts must raise, not silently pick one.

    Agent ids are unique per host, not globally (the migration-overlap case);
    ``mngr stop --stop-host`` must never guess which host to stop.
    """
    shared_agent_id, _host_id_a, _host_id_b = _write_same_id_agent_on_two_hosts(temp_mngr_ctx.config, local_provider)

    with pytest.raises(AgentNotFoundError, match="multiple hosts"):
        resolve_hosts_for_identifiers(temp_mngr_ctx, [str(shared_agent_id)])


def test_resolve_candidate_hosts_returns_every_host_of_a_shared_id(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """The candidates form hands back both hosts so a caller with an ``@HOST`` qualifier can pick."""
    shared_agent_id, host_id_a, host_id_b = _write_same_id_agent_on_two_hosts(temp_mngr_ctx.config, local_provider)
    candidates = resolve_candidate_hosts_for_identifiers(temp_mngr_ctx, [str(shared_agent_id)])
    assert {candidate.host_id for candidate in candidates[str(shared_agent_id)]} == {host_id_a, host_id_b}


def test_resolve_hosts_destroy_on_one_host_leaves_same_id_on_other_host_resolvable(
    temp_mngr_ctx: MngrContext, local_provider: LocalProviderInstance
) -> None:
    """Destroying (host A, id X) must keep (host B, id X) resolvable -- destroys are host-scoped."""
    shared_agent_id, host_id_a, host_id_b = _write_same_id_agent_on_two_hosts(temp_mngr_ctx.config, local_provider)

    emit_agent_destroyed(temp_mngr_ctx.config, shared_agent_id, host_id_a)

    resolved = resolve_hosts_for_identifiers(temp_mngr_ctx, [str(shared_agent_id)])
    assert resolved[str(shared_agent_id)].host_id == host_id_b


def test_resolve_provider_names_unions_providers_for_duplicated_agent_id(temp_mngr_ctx: MngrContext) -> None:
    """An agent id with instances on two providers narrows discovery to BOTH providers."""
    shared_agent_id = AgentId.generate()
    agents = [
        DiscoveredAgent(
            host_id=HostId.generate(),
            agent_id=shared_agent_id,
            agent_name=AgentName("migrating-agent"),
            provider_name=provider_name,
            certified_data={},
        )
        for provider_name in (ProviderInstanceName("docker"), ProviderInstanceName("modal"))
    ]
    _write_provider_snapshots(temp_mngr_ctx.config, agents, [])

    resolved = resolve_provider_names_for_identifiers(temp_mngr_ctx, [str(shared_agent_id)])
    assert resolved == ("docker", "modal")


def test_emit_lines_from_offset_returns_a_raw_byte_offset_past_an_undecodable_byte(tmp_path: Path) -> None:
    """The returned offset must index the file's raw bytes.

    The offset is a binary seek position. Measuring the consumed length on a copy
    decoded with ``errors="replace"`` would count each undecodable byte as three
    (its U+FFFD), putting the offset two bytes ahead of the truth per bad byte --
    and since it seeds every later read, the drift never self-corrects: the next
    read starts mid-line and the source goes silent for the rest of the session.
    """
    events_path = tmp_path / "events.jsonl"
    event = make_agent_discovery_event(make_test_discovered_agent())
    good_line = (json.dumps(event.model_dump(mode="json")) + "\n").encode("utf-8")
    # A lone 0xFF is not valid UTF-8 anywhere, so it survives to the decoder.
    corrupt_line = b'{"bad":"\xff"}\n'
    events_path.write_bytes(corrupt_line + good_line)

    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    captured: list[str] = []
    consumed_offset = _emit_lines_from_offset(events_path, 0, warner, set(), Lock(), captured.append)

    assert consumed_offset == len(corrupt_line) + len(good_line)
    # Seeking to the returned offset lands at EOF, so the next poll starts on a line boundary.
    with open(events_path, "rb") as f:
        f.seek(consumed_offset)
        assert f.read() == b""


def test_discovery_tail_keeps_advancing_past_an_undecodable_byte(tmp_path: Path) -> None:
    """The tail loop must not wedge on a byte it cannot decode.

    Read in text mode, an undecodable byte raises UnicodeDecodeError. The loop's
    blanket exception handler logs that and leaves the offset untouched, so every
    later poll would re-read the same bytes -- an error line every second and a
    permanently silent tail.
    """
    events_path = tmp_path / "events.jsonl"
    good = make_agent_discovery_event(make_test_discovered_agent())
    good_line = (json.dumps(good.model_dump(mode="json")) + "\n").encode("utf-8")
    events_path.write_bytes(b'{"bad":"\xff"}\n' + good_line)

    captured: list[str] = []
    stop_event = threading.Event()
    warner = MalformedJsonLineWarner(source_description=f"discovery events file '{events_path}'")
    thread = threading.Thread(
        target=tail_discovery_events_from_offset,
        args=(events_path, 0, stop_event, set(), Lock(), warner, captured.append),
        daemon=True,
    )
    thread.start()
    try:
        # The corrupt line also decodes to valid JSON, so only the good line after it proves progress.
        poll_until(lambda: any(good.event_id in line for line in captured), timeout=10.0, poll_interval=0.05)
    finally:
        stop_event.set()
        thread.join(timeout=5.0)

    assert len(captured) >= 2, f"tail did not get past the undecodable byte (captured {len(captured)})"
    assert good.event_id in captured[-1]


def test_resolve_provider_names_survives_an_undecodable_byte_in_the_replay_window(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A corrupt byte in the replay window must cost one line, not the whole resolution.

    The replay seeks a raw byte offset, so it has to read raw bytes. Read in text mode, the line
    iterator raises UnicodeDecodeError -- a ValueError no caller handles -- so a single bad byte
    anywhere after the latest snapshot would make every identifier unresolvable.
    """
    snapshot_agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("snapshot-agent"),
        provider_name=ProviderInstanceName("docker"),
        certified_data={},
    )
    _write_provider_snapshots(temp_mngr_ctx.config, [snapshot_agent], [])

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    # A lone 0xFF is not valid UTF-8 anywhere, so it survives to the decoder.
    with open(events_path, "ab") as f:
        f.write(b'{"note":"\xff"}\n')

    later_agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("later-agent"),
        provider_name=ProviderInstanceName("modal"),
        certified_data={},
    )
    emit_agent_discovered(temp_mngr_ctx.config, later_agent)

    # The agent recorded *after* the corrupt line is the real claim: the replay got past it.
    with capture_loguru(level="WARNING") as log_output:
        assert resolve_provider_names_for_identifiers(temp_mngr_ctx, ["later-agent"]) == ("modal",)
    assert "does not match the current schema" in log_output.getvalue()


def _make_remote_ssh_info() -> SSHInfo:
    return SSHInfo(
        user="root",
        host="remote.example.com",
        port=2222,
        key_path=Path("/tmp/key"),
        command="ssh -i /tmp/key -p 2222 root@remote.example.com",
    )


def _make_published_endpoint(host_port: int) -> PublishedEndpoint:
    return PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="127.0.0.1", host_port=host_port)


def test_extract_agents_and_hosts_carries_published_endpoints_beside_ssh_info() -> None:
    endpoint = _make_published_endpoint(32768)
    details = make_test_agent_details(
        provider_name=ProviderInstanceName("docker"), ssh=_make_remote_ssh_info(), published_endpoints=[endpoint]
    )
    _, _, host_ssh_infos = extract_agents_and_hosts_from_full_listing([details])
    assert len(host_ssh_infos) == 1
    assert host_ssh_infos[0].published_endpoints == (endpoint,)


def test_emit_host_ssh_info_writes_published_endpoints_and_parses_them_back(temp_config: MngrConfig) -> None:
    host_id = HostId.generate()
    endpoint = _make_published_endpoint(32768)
    emit_host_ssh_info(temp_config, host_id, _make_remote_ssh_info(), published_endpoints=[endpoint])

    line = get_discovery_events_path(temp_config).read_text().splitlines()[0]
    data = json.loads(line)
    assert data["published_endpoints"] == [
        {"guest_port": 59000, "protocol": "UDP", "host": "127.0.0.1", "host_port": 32768}
    ]
    parsed = parse_discovery_event_line(line)
    assert isinstance(parsed, HostSSHInfoEvent)
    assert parsed.published_endpoints == [endpoint]


def test_parse_host_ssh_info_event_without_published_endpoints_reads_as_none_published() -> None:
    """A line written before the field existed parses with an empty list, not a rejection."""
    timestamp, event_id = _make_envelope_fields()
    event = HostSSHInfoEvent(
        timestamp=timestamp,
        event_id=event_id,
        source=DISCOVERY_EVENT_SOURCE,
        host_id=HostId.generate(),
        ssh=_make_remote_ssh_info(),
    )
    data = {key: value for key, value in event.model_dump(mode="json").items() if key != "published_endpoints"}
    parsed = parse_discovery_event_line(json.dumps(data, separators=(",", ":")))
    assert isinstance(parsed, HostSSHInfoEvent)
    assert parsed.published_endpoints == []
