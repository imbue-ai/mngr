import json
import queue as queue_mod
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path

import pytest
from inline_snapshot import snapshot
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.mngr.agents.mock_host_file_read_test import FileListingAsItselfHostFileReader
from imbue.mngr.agents.mock_host_file_read_test import ListingRecordingHostFileReader
from imbue.mngr.api.events import EventRecord
from imbue.mngr.api.events import EventSourceInfo
from imbue.mngr.api.events import EventsTarget
from imbue.mngr.api.events import FOLLOW_POLL_INTERVAL_SECONDS
from imbue.mngr.api.events import NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS
from imbue.mngr.api.events import ONLINE_CHECK_INTERVAL_SECONDS
from imbue.mngr.api.events import READ_FAILURE_REPROBE_INTERVAL_SECONDS
from imbue.mngr.api.events import SOURCE_SCAN_INTERVAL_SECONDS
from imbue.mngr.api.events import TAIL_READ_FAILURES_BEFORE_REPROBE
from imbue.mngr.api.events import _AllEventsStreamState
from imbue.mngr.api.events import _EVENT_FILE_READ_CHUNK_BYTES
from imbue.mngr.api.events import _ONLINE_CHECK_FAILURES_BEFORE_WARNING
from imbue.mngr.api.events import _TailSourceFailure
from imbue.mngr.api.events import _build_event_sources_from_grouped_files
from imbue.mngr.api.events import _build_event_sources_from_listing
from imbue.mngr.api.events import _check_for_new_archived_events
from imbue.mngr.api.events import _consume_event_queue
from imbue.mngr.api.events import _create_source_mismatch_warning
from imbue.mngr.api.events import _discover_filtered_event_sources
from imbue.mngr.api.events import _emit_event_once
from imbue.mngr.api.events import _emit_history
from imbue.mngr.api.events import _handle_online_offline_transition
from imbue.mngr.api.events import _iter_events_from_file
from imbue.mngr.api.events import _maybe_emit_source_mismatch_warning
from imbue.mngr.api.events import _pygtail_offset_file_path
from imbue.mngr.api.events import _read_remote_source_once
from imbue.mngr.api.events import _record_from_event_data
from imbue.mngr.api.events import _rescan_and_start_new_tail_threads
from imbue.mngr.api.events import _seconds_until_next_housekeeping
from imbue.mngr.api.events import _sort_rotated_files_oldest_first
from imbue.mngr.api.events import _source_scan_interval
from imbue.mngr.api.events import _start_tail_thread
from imbue.mngr.api.events import _tail_source_thread
from imbue.mngr.api.events import discover_event_sources
from imbue.mngr.api.events import filter_sources_by_name
from imbue.mngr.api.events import parse_event_line
from imbue.mngr.api.events import read_common_transcript_content
from imbue.mngr.api.events import read_event_content
from imbue.mngr.api.events import refresh_events_target
from imbue.mngr.api.events import resolve_events_target
from imbue.mngr.api.events import sort_events_by_timestamp
from imbue.mngr.api.events import stream_all_events
from imbue.mngr.cli.testing import SAMPLE_ATIF_STREAM_EVENTS
from imbue.mngr.cli.testing import write_common_transcript_events
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import EXIT_CODE_TARGET_NOT_FOUND
from imbue.mngr.errors import EventsFollowReaderDiedError
from imbue.mngr.errors import MalformedJsonlLineError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import NoMatchingHostsError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.hosts.offline_host import OfflineHostWithVolume
from imbue.mngr.hosts.offline_host import make_readable_offline_host
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import FileTailRead
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import VolumeFile
from imbue.mngr.interfaces.host import HostFileReadInterface
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.local.config import LocalProviderConfig
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.utils.cel_utils import compile_cel_filters
from imbue.mngr.utils.file_watch import DirectoryWatchGroup
from imbue.mngr.utils.jsonl_warn import MalformedJsonLineWarner
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import capture_loguru


def _make_local_host_target(
    local_provider,
    events_dir: Path,
    *,
    display_name: str = "test",
) -> EventsTarget:
    """Build an EventsTarget backed by the local online host reading ``events_dir``.

    The local online host's ``read_file``/``list_directory`` operate on any
    absolute path, so pointing ``events_path`` at an arbitrary temp directory
    exercises the real ``HostFileReadInterface`` read/discovery code paths.
    """
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, OnlineHostInterface)
    return EventsTarget(host=host, events_path=events_dir, display_name=display_name)


def _make_refreshable_local_host_target(local_provider) -> EventsTarget:
    """Build an online local-host EventsTarget that ``refresh_events_target`` can re-resolve.

    Carries the provider / host_id / events_subpath the probe needs; the events
    path is a placeholder, since the probe never reads it.
    """
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, OnlineHostInterface)
    return EventsTarget(
        host=host,
        events_path=Path("/nowhere"),
        display_name="test",
        provider=local_provider,
        host_id=host.id,
        events_subpath=Path("agents") / "does-not-matter" / "events",
    )


@pytest.fixture
def events_volume_target(tmp_path: Path, local_provider) -> tuple[EventsTarget, Path]:
    """Create an EventsTarget backed by a readable host reading a temp directory.

    Returns (target, events_dir) so tests can write event files into the dir.
    """
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    target = _make_local_host_target(local_provider, events_dir)
    return target, events_dir


def test_read_event_content_returns_file_contents(events_volume_target: tuple[EventsTarget, Path]) -> None:
    target, events_dir = events_volume_target
    (events_dir / "test.log").write_text("hello world\nsecond line\n")

    content = read_event_content(target, "test.log")

    assert content == snapshot("hello world\nsecond line\n")


def _make_offline_volume_backed_host(local_provider, temp_mngr_ctx: MngrContext) -> OfflineHostWithVolume:
    """Build an OfflineHostWithVolume over the local provider's volume (a stopped, readable host)."""
    offline = OfflineHost(
        id=local_provider.host_id,
        provider_instance=local_provider,
        mngr_ctx=temp_mngr_ctx,
        certified_host_data=CertifiedHostData(
            host_id=str(local_provider.host_id),
            host_name="local",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        ),
    )
    readable = make_readable_offline_host(offline)
    assert isinstance(readable, OfflineHostWithVolume), "local provider should expose a readable volume"
    return readable


def test_discover_and_read_events_through_offline_volume_backed_host(
    local_provider,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Source discovery and content reads work end-to-end through the events API on a
    volume-backed *offline* host -- not just an online one.

    The online path is covered by ``events_volume_target`` elsewhere; this closes
    the gap the dual-path collapse opened by routing the same ``discover_event_sources``
    / ``read_event_content`` code through an ``OfflineHostWithVolume`` whose reads come
    off the persisted volume rather than a live host.
    """
    host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
    # A volume-backed offline host is a reader but explicitly NOT an online host.
    assert isinstance(host, HostFileReadInterface)
    assert not isinstance(host, OnlineHostInterface)

    events_dir = host.host_dir / "events"
    (events_dir / "messages").mkdir(parents=True)
    (events_dir / "messages" / "events.jsonl").write_text(
        '{"timestamp": "2026-01-01T00:00:00.000000000Z", "event_id": "e1", "source": "messages", "type": "msg"}\n'
    )
    # A root-level (empty source path) event file too.
    (events_dir / "events.jsonl").write_text(
        '{"timestamp": "2026-01-01T00:00:01.000000000Z", "event_id": "e2", "source": "", "type": "root"}\n'
    )

    target = EventsTarget(host=host, events_path=events_dir, display_name="offline host 'local'")

    sources = discover_event_sources(target)
    source_paths = {s.source_path for s in sources}
    assert "messages" in source_paths
    assert "" in source_paths

    content = read_event_content(target, "messages/events.jsonl")
    assert "e1" in content


def test_a_rotated_segment_that_ends_mid_line_does_not_swallow_the_next_segment(
    tmp_path: Path, local_provider
) -> None:
    """A torn rotated segment would otherwise glue two records into one malformed line.

    Which the jsonl warner skips, so the conversation would come back with a hole in it
    rather than an error.
    """
    events_dir = tmp_path / "events"
    transcript_dir = events_dir / "claude" / "common_transcript"
    transcript_dir.mkdir(parents=True)
    (transcript_dir / "events.jsonl.20260101000000000000").write_text(
        "\n".join(json.dumps(event) for event in SAMPLE_ATIF_STREAM_EVENTS[:2])
    )
    write_common_transcript_events(transcript_dir, SAMPLE_ATIF_STREAM_EVENTS[2:])

    _event_file_name, content = read_common_transcript_content(_make_local_host_target(local_provider, events_dir))

    lines = [line for line in content.splitlines() if line.strip()]
    assert len(lines) == len(SAMPLE_ATIF_STREAM_EVENTS), lines
    assert [json.loads(line)["event_id"] for line in lines] == [
        event["event_id"] for event in SAMPLE_ATIF_STREAM_EVENTS
    ]


def _create_agent_data_json(
    # The per-host directory (local_provider.host_dir)
    per_host_dir: Path,
    agent_name: str,
    command: str,
) -> AgentId:
    """Create an agent data.json file so the agent appears in agent references.

    Returns the generated AgentId.
    """
    agent_id = AgentId.generate()
    agent_dir = per_host_dir / "agents" / str(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "id": str(agent_id),
        "name": agent_name,
        "type": "generic",
        "command": command,
        "work_dir": "/tmp/test",
        "create_time": "2026-01-01T00:00:00+00:00",
    }
    (agent_dir / "data.json").write_text(json.dumps(data))
    return agent_id


def test_resolve_events_target_finds_agent(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """Verify resolve_events_target finds an agent and returns a scoped events volume."""
    per_host_dir = local_provider.host_dir
    agent_id = _create_agent_data_json(per_host_dir, "test-resolve-agent", "sleep 94817")

    # Create events in the agent's directory (volume and host_dir are the same path now)
    agent_events_dir = per_host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "output.log").write_text("agent log content\n")

    # Resolve should find the agent
    target = resolve_events_target(AgentAddress(agent=AgentName("test-resolve-agent")), temp_mngr_ctx)
    assert "test-resolve-agent" in target.display_name

    # Should be able to read event files via the online host
    content = read_event_content(target, "output.log")
    assert "agent log content" in content


def test_resolve_events_target_finds_agent_by_instance_key_address(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """An ``ID@HOST-ID`` address (an agent instance key) resolves to the agent.

    An agent instance key doubles as a CLI address, so host-id-qualified
    resolution must work.
    """
    per_host_dir = local_provider.host_dir
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    agent_id = _create_agent_data_json(per_host_dir, "test-resolve-instance", "sleep 94818")

    agent_events_dir = per_host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "output.log").write_text("instance log content\n")

    target = resolve_events_target(AgentAddress(agent=agent_id, host=HostAddress(host=host.id)), temp_mngr_ctx)
    assert "test-resolve-instance" in target.display_name

    content = read_event_content(target, "output.log")
    assert "instance log content" in content


def test_resolve_events_target_reads_an_agent_named_by_its_ids_and_provider_without_discovery(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """``ID@HOST-ID.PROVIDER`` (what a create's ``created`` event reports) resolves straight to the events.

    No agent record is written here, so discovery could not find this agent: the
    target comes from the ids alone.
    """
    per_host_dir = local_provider.host_dir
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    agent_id = AgentId.generate()
    agent_events_dir = per_host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "output.log").write_text("by-ids log content 51733\n")

    target = resolve_events_target(
        AgentAddress(agent=agent_id, host=HostAddress(host=host.id, provider=local_provider.name)), temp_mngr_ctx
    )

    assert target.host_id == host.id
    assert read_event_content(target, "output.log") == "by-ids log content 51733\n"


_DISABLED_LOCAL_PROVIDER_NAME = ProviderInstanceName("disabled-local")


@pytest.mark.parametrize(
    "provider_name", [_DISABLED_LOCAL_PROVIDER_NAME, ProviderInstanceName("removed-provider")], ids=str
)
def test_an_agent_named_by_its_ids_under_a_provider_discovery_would_not_load_is_not_found(
    temp_mngr_ctx: MngrContext,
    local_provider,
    provider_name: ProviderInstanceName,
) -> None:
    """A removed or disabled provider reads nothing, so the target is reported gone, as every other lookup does.

    The disabled instance runs the local backend, so reading it by its ids would
    find these events if the provider's enabled state were ignored.
    """
    providers = {
        _DISABLED_LOCAL_PROVIDER_NAME: LocalProviderConfig(backend=ProviderBackendName("local"), is_enabled=False)
    }
    config = temp_mngr_ctx.config.model_copy_update(to_update(temp_mngr_ctx.config.field_ref().providers, providers))
    mngr_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().config, config))
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    agent_id = AgentId.generate()
    agent_events_dir = local_provider.host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "output.log").write_text("unreadable log content 62844\n")

    address = AgentAddress(agent=agent_id, host=HostAddress(host=host.id, provider=provider_name))
    with pytest.raises(NoMatchingHostsError) as exc_info:
        resolve_events_target(address, mngr_ctx)
    assert exc_info.value.exit_code == EXIT_CODE_TARGET_NOT_FOUND


def test_resolve_events_target_finds_host(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """Verify resolve_events_target falls back to host when no agent matches."""
    per_host_dir = local_provider.host_dir
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))

    # Create an agent so the host appears in discover_hosts_and_agents
    _create_agent_data_json(per_host_dir, "unrelated-agent-47291", "sleep 47291")

    # Create events directly in the host volume (not under agents/)
    host_events_dir = per_host_dir / "events"
    host_events_dir.mkdir(parents=True, exist_ok=True)
    (host_events_dir / "host-output.log").write_text("host log content\n")

    # Resolve using the host ID
    target = resolve_events_target(HostAddress(host=host.id), temp_mngr_ctx)
    assert "host" in target.display_name

    # Should be able to read event files via the online host
    content = read_event_content(target, "host-output.log")
    assert "host log content" in content


def test_resolve_events_target_raises_for_unknown_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    with pytest.raises(UserInputError, match="Could not find agent"):
        resolve_events_target(AgentAddress(agent=AgentName("nonexistent-identifier-abc123")), temp_mngr_ctx)


@pytest.fixture
def events_host_target(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> tuple[EventsTarget, Path]:
    """Create an EventsTarget backed by a local online host (no volume).

    Returns (target, events_dir) so tests can write files into the events directory.
    """
    events_dir = tmp_path / "host_events"
    events_dir.mkdir()
    target = _make_local_host_target(local_provider, events_dir, display_name="test-host")
    return target, events_dir


def test_read_event_content_via_host(events_host_target: tuple[EventsTarget, Path]) -> None:
    """Verify read_event_content works via the readable host's read_file."""
    target, events_dir = events_host_target
    (events_dir / "test.log").write_text("hello from host\nsecond line\n")

    content = read_event_content(target, "test.log")

    assert content == "hello from host\nsecond line\n"


def test_read_event_content_via_host_preserves_no_trailing_newline(
    events_host_target: tuple[EventsTarget, Path],
) -> None:
    """Files that genuinely don't end with ``\n`` must round-trip without one too."""
    target, events_dir = events_host_target
    # Mid-write style content: line1 complete, line2 still being appended.
    (events_dir / "midwrite.log").write_bytes(b"line1\nline2_partial")

    content = read_event_content(target, "midwrite.log")

    assert content == "line1\nline2_partial"


def test_read_event_content_via_host_handles_empty_file(
    events_host_target: tuple[EventsTarget, Path],
) -> None:
    """An empty file must round-trip as the empty string."""
    target, events_dir = events_host_target
    (events_dir / "empty.log").write_bytes(b"")

    content = read_event_content(target, "empty.log")

    assert content == ""


def test_read_event_content_via_host_handles_only_newline(
    events_host_target: tuple[EventsTarget, Path],
) -> None:
    """A file that is just ``\n`` must round-trip as ``\n``, not as ``""``.

    Regression guard for the trailing-newline fidelity that the old
    sentinel-cat workaround existed to provide: the byte-exact
    ``HostFileReadInterface.read_file`` path must preserve a lone trailing
    newline rather than collapsing it to an empty string.
    """
    target, events_dir = events_host_target
    (events_dir / "just_newline.log").write_bytes(b"\n")

    content = read_event_content(target, "just_newline.log")

    assert content == "\n"


def test_read_event_content_via_host_raises_for_missing_file(events_host_target: tuple[EventsTarget, Path]) -> None:
    """Verify read_event_content via host raises MngrError for missing files."""
    target, _events_dir = events_host_target

    with pytest.raises(MngrError, match="Failed to read event file"):
        read_event_content(target, "nonexistent-file-58291.log")


def test_read_event_content_raises_when_no_host() -> None:
    """Verify read_event_content raises MngrError when no readable host is available."""
    target = EventsTarget(display_name="test-empty")

    with pytest.raises(MngrError, match="no readable host"):
        read_event_content(target, "test.log")


def test_resolve_events_target_populates_online_host_for_agent(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """Verify resolve_events_target sets a readable online host and absolute events_path."""
    per_host_dir = local_provider.host_dir
    agent_id = _create_agent_data_json(per_host_dir, "test-online-agent-82719", "sleep 82719")

    # Create events directory
    agent_events_dir = per_host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "output.log").write_text("test content\n")

    target = resolve_events_target(AgentAddress(agent=AgentName("test-online-agent-82719")), temp_mngr_ctx)

    # A live local host resolves to an OnlineHostInterface with an absolute events path.
    assert isinstance(target.host, OnlineHostInterface)
    assert target.events_path is not None
    assert str(target.events_path).endswith(f"agents/{agent_id}/events")


def test_parse_event_line_valid_json_with_all_fields() -> None:
    line = '{"timestamp":"2026-03-01T12:00:00Z","type":"test","event_id":"evt-abc123","source":"messages","message":"hello"}'
    record = parse_event_line(line, source_hint="messages")
    assert record is not None
    assert record.timestamp == "2026-03-01T12:00:00Z"
    assert record.event_id == "evt-abc123"
    assert record.source == "messages"
    assert record.data["message"] == "hello"
    assert record.original_source is None


def test_parse_event_line_missing_event_id_generates_hash() -> None:
    line = '{"timestamp":"2026-03-01T12:00:00Z","type":"test","source":"messages"}'
    record = parse_event_line(line, source_hint="messages")
    assert record is not None
    assert record.event_id.startswith("hash-")
    assert len(record.event_id) > 10


def test_parse_event_line_missing_source_uses_hint() -> None:
    line = '{"timestamp":"2026-03-01T12:00:00Z","type":"test","event_id":"evt-abc"}'
    record = parse_event_line(line, source_hint="my_source")
    assert record is not None
    assert record.source == "my_source"


def test_parse_event_line_missing_timestamp_raises() -> None:
    """Event JSON without a timestamp envelope field is treated as upstream corruption."""
    line = '{"type":"test","event_id":"evt-abc","source":"messages"}'
    with pytest.raises(MalformedJsonlLineError, match="timestamp"):
        parse_event_line(line, source_hint="fallback")


def test_parse_event_line_malformed_json_raises() -> None:
    """Malformed JSON surfaces as JSONDecodeError; callers that need partial-write tolerance use MalformedJsonLineWarner."""
    with pytest.raises(json.JSONDecodeError):
        parse_event_line("not json at all", source_hint="fallback")


def test_parse_event_line_empty_string_raises() -> None:
    """parse_event_line is for individual non-empty lines; the watcher pre-strips empties before calling."""
    with pytest.raises(json.JSONDecodeError):
        parse_event_line("", source_hint="fallback")


def test_parse_event_line_whitespace_only_raises() -> None:
    """Whitespace-only input is treated identically to empty: not a valid event line."""
    with pytest.raises(json.JSONDecodeError):
        parse_event_line("   \n  ", source_hint="fallback")


def test_sort_events_by_timestamp_orders_chronologically() -> None:
    events = [
        EventRecord(raw_line="c", timestamp="2026-03-03T00:00:00Z", event_id="c", source="s", data={}),
        EventRecord(raw_line="a", timestamp="2026-03-01T00:00:00Z", event_id="a", source="s", data={}),
        EventRecord(raw_line="b", timestamp="2026-03-02T00:00:00Z", event_id="b", source="s", data={}),
    ]
    sorted_events = sort_events_by_timestamp(events)
    assert [e.event_id for e in sorted_events] == ["a", "b", "c"]


def test_sort_events_by_timestamp_stable_for_equal_timestamps() -> None:
    events = [
        EventRecord(raw_line="x", timestamp="2026-03-01T00:00:00Z", event_id="x", source="s", data={}),
        EventRecord(raw_line="y", timestamp="2026-03-01T00:00:00Z", event_id="y", source="s", data={}),
    ]
    sorted_events = sort_events_by_timestamp(events)
    assert [e.event_id for e in sorted_events] == ["x", "y"]


def test_sort_rotated_files_oldest_first() -> None:
    files = [
        "events.jsonl.20260415130000000000",
        "events.jsonl.20260415110000000000",
        "events.jsonl.20260415120000000000",
    ]
    result = _sort_rotated_files_oldest_first(files)
    assert result == snapshot(
        [
            "events.jsonl.20260415110000000000",
            "events.jsonl.20260415120000000000",
            "events.jsonl.20260415130000000000",
        ]
    )


def test_sort_rotated_files_empty_list() -> None:
    assert _sort_rotated_files_oldest_first([]) == []


def test_sort_rotated_files_ignores_non_matching() -> None:
    files = ["events.jsonl.20260415110000000000", "events.jsonl", "other.log"]
    result = _sort_rotated_files_oldest_first(files)
    assert result == snapshot(["events.jsonl.20260415110000000000"])


def _file_entry(path: str) -> VolumeFile:
    """Build a FILE VolumeFile for an absolute path (mtime/size irrelevant here)."""
    return VolumeFile(path=path, file_type=FileType.FILE, mtime=0, size=0)


def _dir_entry(path: str) -> VolumeFile:
    """Build a DIRECTORY VolumeFile for an absolute path."""
    return VolumeFile(path=path, file_type=FileType.DIRECTORY, mtime=0, size=0)


def test_build_event_sources_from_listing_groups_by_directory() -> None:
    entries = [
        _dir_entry("/tmp/events/messages"),
        _file_entry("/tmp/events/messages/events.jsonl"),
        _file_entry("/tmp/events/messages/events.jsonl.20260415110000000000"),
        _dir_entry("/tmp/events/logs"),
        _dir_entry("/tmp/events/logs/mngr"),
        _file_entry("/tmp/events/logs/mngr/events.jsonl"),
    ]
    sources = _build_event_sources_from_listing(entries, Path("/tmp/events"))
    assert len(sources) == 2
    # Sources are sorted by path
    assert sources[0].source_path == "logs/mngr"
    assert sources[0].is_current_file_present is True
    assert sources[0].rotated_files == ()
    assert sources[1].source_path == "messages"
    assert sources[1].is_current_file_present is True
    assert sources[1].rotated_files == ("events.jsonl.20260415110000000000",)


def test_build_event_sources_from_listing_handles_empty_listing() -> None:
    assert _build_event_sources_from_listing([], Path("/tmp/events")) == []


def test_build_event_sources_from_listing_only_rotated_file() -> None:
    entries = [_file_entry("/tmp/events/old_source/events.jsonl.20260415110000000000")]
    sources = _build_event_sources_from_listing(entries, Path("/tmp/events"))
    assert len(sources) == 1
    assert sources[0].is_current_file_present is False
    assert sources[0].rotated_files == ("events.jsonl.20260415110000000000",)


def test_build_event_sources_from_listing_ignores_non_event_files_and_dirs() -> None:
    """Directories and non-events.jsonl files are skipped."""
    entries = [
        _dir_entry("/tmp/events/messages"),
        _file_entry("/tmp/events/messages/events.jsonl"),
        _file_entry("/tmp/events/messages/other.log"),
    ]
    sources = _build_event_sources_from_listing(entries, Path("/tmp/events"))
    assert len(sources) == 1
    assert sources[0].source_path == "messages"
    assert sources[0].rotated_files == ()


def test_build_event_sources_from_listing_root_level_events_file() -> None:
    """events.jsonl directly under events_path has an empty source_path."""
    entries = [_file_entry("/tmp/events/events.jsonl")]
    sources = _build_event_sources_from_listing(entries, Path("/tmp/events"))
    assert len(sources) == 1
    assert sources[0].source_path == ""
    assert sources[0].is_current_file_present is True


def test_discover_event_sources_finds_sources_recursively(tmp_path: Path, local_provider) -> None:
    """Verify discover_event_sources finds all event sources recursively via the host."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    # Create multiple source directories
    (events_dir / "messages").mkdir()
    (events_dir / "messages" / "events.jsonl").write_text('{"timestamp":"2026-01-01T00:00:00Z"}\n')
    (events_dir / "messages" / "events.jsonl.20251201000000000000").write_text(
        '{"timestamp":"2025-12-01T00:00:00Z"}\n'
    )

    (events_dir / "logs" / "mngr").mkdir(parents=True)
    (events_dir / "logs" / "mngr" / "events.jsonl").write_text('{"timestamp":"2026-01-02T00:00:00Z"}\n')

    target = _make_local_host_target(local_provider, events_dir)
    sources = discover_event_sources(target)

    assert len(sources) == 2
    source_paths = [s.source_path for s in sources]
    assert "messages" in source_paths
    assert "logs/mngr" in source_paths

    messages_source = next(s for s in sources if s.source_path == "messages")
    assert messages_source.is_current_file_present is True
    assert messages_source.rotated_files == ("events.jsonl.20251201000000000000",)


def test_discover_event_sources_empty_dir(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    target = _make_local_host_target(local_provider, events_dir)
    sources = discover_event_sources(target)
    assert sources == []


def test_filter_sources_by_name_returns_all_when_no_filters() -> None:
    sources = [
        EventSourceInfo(source_path="messages", rotated_files=(), is_current_file_present=True),
        EventSourceInfo(source_path="logs/mngr", rotated_files=(), is_current_file_present=True),
    ]
    result = filter_sources_by_name(sources, [])
    assert result == sources


def test_filter_sources_by_name_filters_to_matching() -> None:
    sources = [
        EventSourceInfo(source_path="messages", rotated_files=(), is_current_file_present=True),
        EventSourceInfo(source_path="logs/mngr", rotated_files=(), is_current_file_present=True),
        EventSourceInfo(source_path="other", rotated_files=(), is_current_file_present=True),
    ]
    result = filter_sources_by_name(sources, ["messages", "other"])
    assert len(result) == 2
    assert [s.source_path for s in result] == ["messages", "other"]


def test_filter_sources_by_name_returns_empty_for_no_match() -> None:
    sources = [
        EventSourceInfo(source_path="messages", rotated_files=(), is_current_file_present=True),
    ]
    result = filter_sources_by_name(sources, ["nonexistent"])
    assert result == []


def test_filter_sources_by_name_exact_match_not_prefix() -> None:
    """Verify that filtering is exact match, not prefix match."""
    sources = [
        EventSourceInfo(source_path="logs", rotated_files=(), is_current_file_present=True),
        EventSourceInfo(source_path="logs/mngr", rotated_files=(), is_current_file_present=True),
    ]
    result = filter_sources_by_name(sources, ["logs"])
    assert len(result) == 1
    assert result[0].source_path == "logs"


def _write_event_line(events_file: Path, event_id: str, timestamp: str, source: str) -> None:
    events_file.parent.mkdir(parents=True, exist_ok=True)
    events_file.write_text(json.dumps({"timestamp": timestamp, "event_id": event_id, "source": source}) + "\n")


def _write_event_source_tree(events_dir: Path) -> None:
    """Lay out one source of each shape discovery tells apart, plus an events file just outside the tree."""
    _write_event_line(events_dir / "events.jsonl", "root-1", "2026-01-04T00:00:00Z", "")
    _write_event_line(events_dir / "messages" / "events.jsonl", "messages-1", "2026-01-05T00:00:00Z", "messages")
    _write_event_line(
        events_dir / "logs" / "mngr" / "events.jsonl", "logs-mngr-1", "2026-01-06T00:00:00Z", "logs/mngr"
    )
    # The newer segment is written first, so the order reported comes from the names, not the listing.
    _write_event_line(
        events_dir / "services" / "events.jsonl.20260102000000000000", "services-2", "2026-01-02T00:00:00Z", "services"
    )
    _write_event_line(
        events_dir / "services" / "events.jsonl.20260101000000000000", "services-1", "2026-01-01T00:00:00Z", "services"
    )
    _write_event_line(events_dir / "services" / "events.jsonl", "services-3", "2026-01-03T00:00:00Z", "services")
    _write_event_line(
        events_dir / "archived" / "events.jsonl.20251201000000000000", "archived-1", "2025-12-01T00:00:00Z", "archived"
    )
    _write_event_line(events_dir.parent / "outside" / "events.jsonl", "outside-1", "2026-01-07T00:00:00Z", "outside")


def _make_listing_recording_target(
    local_provider, events_dir: Path
) -> tuple[EventsTarget, ListingRecordingHostFileReader]:
    target = _make_local_host_target(local_provider, events_dir)
    assert target.host is not None
    reader = ListingRecordingHostFileReader(inner=target.host)
    return EventsTarget(host=reader, events_path=events_dir, display_name=target.display_name), reader


@pytest.mark.parametrize(
    ("source_filters", "expected_event_ids", "expected_listing_requests"),
    [
        (("services",), ["services-1", "services-2", "services-3"], {("services", False)}),
        (
            (),
            ["archived-1", "services-1", "services-2", "services-3", "root-1", "messages-1", "logs-mngr-1"],
            {("", True)},
        ),
    ],
    ids=["named", "unnamed"],
)
def test_stream_all_events_lists_only_the_named_source_directories_or_else_the_whole_tree(
    tmp_path: Path,
    local_provider,
    source_filters: tuple[str, ...],
    expected_event_ids: list[str],
    expected_listing_requests: set[tuple[str, bool]],
) -> None:
    events_dir = tmp_path / "events"
    _write_event_source_tree(events_dir)
    target, reader = _make_listing_recording_target(local_provider, events_dir)
    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
        source_filters=source_filters,
    )

    assert captured == expected_event_ids
    assert set(reader.listing_requests) == {
        (events_dir / relative_dir, is_recursive) for relative_dir, is_recursive in expected_listing_requests
    }


@pytest.mark.parametrize(
    "source_filters",
    [
        (),
        ("services",),
        ("logs/mngr",),
        ("",),
        ("messages", "logs/mngr", "services"),
        ("archived",),
        ("missing",),
        ("logs",),
        ("services/",),
        ("./services",),
        ("services", "services"),
        ("services", "services/", "./services", "", "."),
        ("../outside",),
        ("services/../../outside",),
        ("services/events.jsonl",),
        ("messages/events.jsonl/x",),
    ],
)
@pytest.mark.parametrize("is_host_offline", [False, True], ids=["online", "offline-volume"])
def test_discover_filtered_event_sources_finds_what_filtering_the_whole_tree_finds(
    tmp_path: Path,
    local_provider,
    temp_mngr_ctx: MngrContext,
    source_filters: tuple[str, ...],
    is_host_offline: bool,
) -> None:
    if is_host_offline:
        host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
        events_dir = host.host_dir / "events"
        target = EventsTarget(host=host, events_path=events_dir, display_name="offline host 'local'")
    else:
        events_dir = tmp_path / "events"
        target = _make_local_host_target(local_provider, events_dir)
    _write_event_source_tree(events_dir)

    expected = filter_sources_by_name(discover_event_sources(target), source_filters)

    assert _discover_filtered_event_sources(target, source_filters) == expected


def test_discover_filtered_event_sources_reports_each_named_source_with_its_rotated_files_oldest_first(
    tmp_path: Path, local_provider
) -> None:
    events_dir = tmp_path / "events"
    _write_event_source_tree(events_dir)
    target = _make_local_host_target(local_provider, events_dir)

    assert _discover_filtered_event_sources(target, ["services", "archived", "missing"]) == [
        EventSourceInfo(
            source_path="archived",
            rotated_files=("events.jsonl.20251201000000000000",),
            is_current_file_present=False,
        ),
        EventSourceInfo(
            source_path="services",
            rotated_files=("events.jsonl.20260101000000000000", "events.jsonl.20260102000000000000"),
            is_current_file_present=True,
        ),
    ]


def test_discover_filtered_event_sources_reports_a_named_file_of_a_named_source_once(
    tmp_path: Path, local_provider
) -> None:
    """A host that lists a file path as that file (a Modal volume) must not double the file in its source."""
    events_dir = tmp_path / "events"
    _write_event_source_tree(events_dir)
    local_target = _make_local_host_target(local_provider, events_dir)
    assert local_target.host is not None
    target = EventsTarget(
        host=FileListingAsItselfHostFileReader(inner=local_target.host),
        events_path=events_dir,
        display_name=local_target.display_name,
    )

    sources = _discover_filtered_event_sources(target, ["services", "services/events.jsonl.20260101000000000000"])

    assert sources == filter_sources_by_name(discover_event_sources(target), ["services"])


def test_discover_filtered_event_sources_never_lists_a_name_no_source_can_have(tmp_path: Path, local_provider) -> None:
    """Only names spelled as discovery reports a source path are listed: no other name can match a source."""
    events_dir = tmp_path / "events"
    _write_event_source_tree(events_dir)
    target, reader = _make_listing_recording_target(local_provider, events_dir)

    sources = _discover_filtered_event_sources(
        target,
        [
            "../outside",
            "services/../../outside",
            str(events_dir.parent / "outside"),
            "services/",
            "./services",
            "logs//mngr",
            ".",
            "services",
            "",
        ],
    )

    assert [source.source_path for source in sources] == ["", "services"]
    assert sorted(reader.listing_requests) == [(events_dir, False), (events_dir / "services", False)]


def test_discover_filtered_event_sources_reads_named_sources_off_an_offline_volume_backed_host(
    local_provider,
    temp_mngr_ctx: MngrContext,
) -> None:
    host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
    events_dir = host.host_dir / "events"
    _write_event_source_tree(events_dir)
    target = EventsTarget(host=host, events_path=events_dir, display_name="offline host 'local'")

    sources = _discover_filtered_event_sources(target, ["", "logs/mngr", "missing"])

    assert [(s.source_path, s.rotated_files, s.is_current_file_present) for s in sources] == [
        ("", (), True),
        ("logs/mngr", (), True),
    ]


def test_follow_rescan_picks_up_a_named_source_created_after_the_follow_started(
    tmp_path: Path, local_provider
) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    target_holder = [_make_local_host_target(local_provider, events_dir)]
    state = _AllEventsStreamState(is_online=True)
    emitted: list[str] = []

    def rescan() -> None:
        _rescan_and_start_new_tail_threads(
            target_holder=target_holder,
            state=state,
            event_queue=queue_mod.Queue(),
            on_event=lambda event: emitted.append(event.event_id),
            cel_include_filters=[],
            cel_exclude_filters=[],
            stop_event=threading.Event(),
            online_event=threading.Event(),
            read_failure_event=threading.Event(),
            tail_threads=[],
            offset_dir_path=None,
            watch_group=DirectoryWatchGroup(),
            source_filters=["services"],
        )

    rescan()
    assert emitted == []
    assert state.source_expected_since == 0.0

    _write_event_line(events_dir / "services" / "events.jsonl", "services-late", "2026-01-08T00:00:00Z", "services")
    time_before_found = time.monotonic()
    rescan()

    assert emitted == ["services-late"]
    assert state.known_source_paths == {"services"}
    assert state.source_expected_since >= time_before_found


@contextmanager
def _running_consume_loop(target: EventsTarget, state: _AllEventsStreamState, on_event) -> Generator[None, None, None]:
    """Run the real follow consume loop for a follow naming ``services`` until the block exits."""
    assert target.events_path is not None
    offset_dir = target.events_path.parent / "offsets"
    offset_dir.mkdir()
    stop_event = threading.Event()
    online_event = threading.Event()
    online_event.set()
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    watch_group = DirectoryWatchGroup()
    tail_threads: list[threading.Thread] = []
    consumer = threading.Thread(
        target=_consume_event_queue,
        kwargs={
            "target_holder": [target],
            "state": state,
            "event_queue": event_queue,
            "on_event": on_event,
            "cel_include_filters": [],
            "cel_exclude_filters": [],
            "stop_event": stop_event,
            "online_event": online_event,
            "read_failure_event": threading.Event(),
            "tail_threads": tail_threads,
            "offset_dir_path": offset_dir,
            "watch_group": watch_group,
            "source_filters": ["services"],
        },
    )
    consumer.start()
    try:
        yield
    finally:
        stop_event.set()
        # The consumer only reads the stop between queue gets, so hand it one.
        event_queue.put(parse_event_line('{"timestamp":"2026-01-09T00:00:00Z","event_id":"wake"}', "services"))
        consumer.join(timeout=10.0)
        for thread in tail_threads:
            thread.join(timeout=5.0)
        watch_group.stop()


@pytest.mark.timeout(30)
def test_follow_delivers_a_named_source_created_after_it_started_within_the_scan_interval(
    tmp_path: Path, local_provider
) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    delivered = threading.Event()
    state = _AllEventsStreamState(is_online=True, source_expected_since=time.monotonic())

    target = _make_local_host_target(local_provider, events_dir)
    with _running_consume_loop(target, state, lambda event: delivered.set()):
        _write_event_line(
            events_dir / "services" / "events.jsonl", "services-late", "2026-01-08T00:00:00Z", "services"
        )
        is_delivered = delivered.wait(timeout=SOURCE_SCAN_INTERVAL_SECONDS / 2)

    assert is_delivered


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("seconds_since_source_expected", "is_rescan_expected"),
    [(0.0, True), (NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS, False)],
    ids=["inside_window", "after_window"],
)
def test_follow_rescans_for_a_missing_named_source_every_second_only_inside_the_fast_scan_window(
    tmp_path: Path, local_provider, seconds_since_source_expected: float, is_rescan_expected: bool
) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    target, reader = _make_listing_recording_target(local_provider, events_dir)
    state = _AllEventsStreamState(
        is_online=True, source_expected_since=time.monotonic() - seconds_since_source_expected
    )

    with _running_consume_loop(target, state, lambda event: None):
        is_rescanned = poll_until(lambda: len(reader.listing_requests) > 0, timeout=SOURCE_SCAN_INTERVAL_SECONDS / 2)

    assert is_rescanned == is_rescan_expected


def _history_event_ids(events_dir: Path, local_provider) -> list[str]:
    """Replay the history under ``events_dir`` (no follow) and return the emitted event ids."""
    captured: list[str] = []
    stream_all_events(
        target=_make_local_host_target(local_provider, events_dir),
        on_event=lambda event: captured.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
    )
    return captured


def test_history_includes_rotated_files(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "src").mkdir()
    (events_dir / "src" / "events.jsonl.1").write_text(
        '{"timestamp":"2025-12-01T00:00:00Z","event_id":"old1","source":"src"}\n'
    )
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"new1","source":"src"}\n'
    )

    assert _history_event_ids(events_dir, local_provider) == ["old1", "new1"]


def test_history_warns_on_mid_file_corruption(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    (events_dir / "src").mkdir()
    # Three lines: valid, malformed (mid-file), valid. The malformed line is followed
    # by a valid line, proving it was not a partial write at EOF.
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\n'
        "this is not valid json {{{\n"
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2","source":"src"}\n'
    )

    with capture_loguru(level="WARNING") as log_output:
        event_ids = _history_event_ids(events_dir, local_provider)

    assert event_ids == ["e1", "e2"]
    output = log_output.getvalue()
    assert "Skipped corrupt JSONL line" in output
    assert "this is not valid json" in output


def test_history_skips_a_valid_json_line_that_is_not_an_event(tmp_path: Path, local_provider) -> None:
    """A line with no timestamp costs that line, not the whole history read.

    Raised out of the history read, it would fail ``mngr event`` at startup on every attach.
    """
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    (events_dir / "src").mkdir()
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\n'
        '{"note":"no timestamp"}\n'
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2","source":"src"}\n'
    )

    with capture_loguru(level="WARNING") as log_output:
        event_ids = _history_event_ids(events_dir, local_provider)

    assert event_ids == ["e1", "e2"]
    assert "no timestamp" in log_output.getvalue()


def test_history_silent_when_only_last_line_corrupted(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    (events_dir / "src").mkdir()
    # Last line is malformed and not newline-terminated -- treat as partial write at EOF.
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\nincomplete{'
    )

    with capture_loguru(level="WARNING") as log_output:
        event_ids = _history_event_ids(events_dir, local_provider)

    assert event_ids == ["e1"]
    assert log_output.getvalue() == ""


class _StopStream(Exception):
    """Raised by test callbacks to break out of stream_all_events."""


def test_stream_all_events_emits_sorted_events_from_multiple_sources(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "alpha").mkdir()
    (events_dir / "alpha" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"a1","source":"alpha"}\n'
        '{"timestamp":"2026-01-03T00:00:00Z","event_id":"a3","source":"alpha"}\n'
    )
    (events_dir / "beta").mkdir()
    (events_dir / "beta" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"b2","source":"beta"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
    )

    assert captured == ["a1", "b2", "a3"]


def test_stream_all_events_head_mode(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "src").mkdir()
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\n'
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2","source":"src"}\n'
        '{"timestamp":"2026-01-03T00:00:00Z","event_id":"e3","source":"src"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=2,
        is_follow=False,
    )

    assert captured == ["e1", "e2"]


def test_stream_all_events_with_source_filters(tmp_path: Path, local_provider) -> None:
    """Verify source_filters restricts which sources are included."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "messages").mkdir()
    (events_dir / "messages" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"msg-1","source":"messages"}\n'
    )
    (events_dir / "logs").mkdir()
    (events_dir / "logs" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"log-1","source":"logs"}\n'
    )
    (events_dir / "other").mkdir()
    (events_dir / "other" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-03T00:00:00Z","event_id":"other-1","source":"other"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
        source_filters=["messages", "logs"],
    )

    assert "msg-1" in captured
    assert "log-1" in captured
    assert "other-1" not in captured


def test_stream_all_events_with_source_filters_and_cel(tmp_path: Path, local_provider) -> None:
    """Verify source_filters and CEL filters can be used together."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "messages").mkdir()
    (events_dir / "messages" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"msg-a","source":"messages","type":"chat"}\n'
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"msg-b","source":"messages","type":"system"}\n'
    )
    (events_dir / "logs").mkdir()
    (events_dir / "logs" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-03T00:00:00Z","event_id":"log-1","source":"logs","type":"chat"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    includes, excludes = compile_cel_filters(['type == "chat"'], [])
    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=includes,
        cel_exclude_filters=excludes,
        tail_count=None,
        head_count=None,
        is_follow=False,
        source_filters=["messages"],
    )

    # Only messages source, and only type=="chat"
    assert captured == ["msg-a"]


def test_stream_all_events_empty_source_filters_shows_all(tmp_path: Path, local_provider) -> None:
    """Verify empty source_filters does not restrict sources."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "a").mkdir()
    (events_dir / "a" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"a1","source":"a"}\n'
    )
    (events_dir / "b").mkdir()
    (events_dir / "b" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"b1","source":"b"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
        source_filters=(),
    )

    assert captured == ["a1", "b1"]


def test_create_source_mismatch_warning_contains_details() -> None:
    warning = _create_source_mismatch_warning("wrong_source", "correct_source")
    assert warning.source == "event_watcher"
    assert "wrong_source" in warning.raw_line
    assert "correct_source" in warning.raw_line
    assert warning.data["type"] == "warn_about_incorrect_source_field"


def test_maybe_emit_source_mismatch_warning_emits_once() -> None:
    event = EventRecord(
        raw_line="test",
        timestamp="2026-01-01T00:00:00Z",
        event_id="e1",
        source="correct",
        data={},
        original_source="wrong",
    )
    warned: set[str] = set()
    emitted: list[EventRecord] = []

    # First call should emit a warning
    _maybe_emit_source_mismatch_warning(event, warned, emitted.append)
    assert len(emitted) == 1

    # Second call with same source should not emit
    _maybe_emit_source_mismatch_warning(event, warned, emitted.append)
    assert len(emitted) == 1


def _make_event(event_id: str, timestamp: str, source: str = "test") -> EventRecord:
    """Create a minimal EventRecord for testing."""
    return EventRecord(
        raw_line=f'{{"event_id": "{event_id}", "timestamp": "{timestamp}"}}',
        timestamp=timestamp,
        event_id=event_id,
        source=source,
        data={"event_id": event_id, "timestamp": timestamp},
    )


def test_stream_all_events_tail_mode(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    (events_dir / "src").mkdir()
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\n'
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2","source":"src"}\n'
        '{"timestamp":"2026-01-03T00:00:00Z","event_id":"e3","source":"src"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=2,
        head_count=None,
        is_follow=False,
    )

    assert captured == ["e2", "e3"]


def test_stream_all_events_deduplicates(tmp_path: Path, local_provider) -> None:
    """Verify that events with the same event_id are not emitted twice."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    # Same event_id appears in both the rotated file and the current file
    (events_dir / "src").mkdir()
    (events_dir / "src" / "events.jsonl.1").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"dup1","source":"src"}\n'
    )
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"dup1","source":"src"}\n'
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"unique1","source":"src"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
    )

    # dup1 should appear only once even though it's in both files
    assert captured.count("dup1") == 1
    assert "unique1" in captured


def test_stream_all_events_empty_events_dir(tmp_path: Path, local_provider) -> None:
    events_dir = tmp_path / "events"
    events_dir.mkdir()

    target = _make_local_host_target(local_provider, events_dir)

    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda e: captured.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
    )

    assert captured == []


def test_resolve_events_target_populates_provider_and_host_id(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """Verify resolve_events_target sets provider, host_id, events_subpath for refresh capability."""
    per_host_dir = local_provider.host_dir
    agent_id = _create_agent_data_json(per_host_dir, "test-refresh-agent-93718", "sleep 93718")

    agent_events_dir = per_host_dir / "agents" / str(agent_id) / "events"
    agent_events_dir.mkdir(parents=True, exist_ok=True)
    (agent_events_dir / "messages").mkdir()
    (agent_events_dir / "messages" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"messages"}\n'
    )

    target = resolve_events_target(AgentAddress(agent=AgentName("test-refresh-agent-93718")), temp_mngr_ctx)

    assert target.provider is not None
    assert target.host_id is not None
    assert target.events_subpath is not None


class _RunningTailSourceThread(FrozenModel):
    """A started ``_tail_source_thread`` plus the handles its tests interact with."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure]
    stop_event: threading.Event
    read_failure_event: threading.Event
    watch_group: DirectoryWatchGroup
    thread: threading.Thread
    events_file: Path | None

    def wait_for_event(self, timeout: float = 15.0) -> EventRecord | None:
        """The next event the thread enqueues within ``timeout`` seconds, or None."""
        try:
            item = self.event_queue.get(timeout=timeout)
        except queue_mod.Empty:
            return None
        assert isinstance(item, EventRecord), f"the tail thread reported its own death: {item}"
        return item


@contextmanager
def _running_tail_source_thread(
    target_holder: list[EventsTarget],
    offset_dir: Path,
    online_event: threading.Event,
    events_file: Path | None = None,
) -> Generator[_RunningTailSourceThread, None, None]:
    """Run ``_tail_source_thread`` over source "src" of ``target_holder[0]`` for the block.

    Owns the queue, stop event, failure flag, and watch group the thread is
    given, and stops, wakes, and joins the thread on exit.
    """
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    stop_event = threading.Event()
    read_failure_event = threading.Event()
    watch_group = DirectoryWatchGroup()
    thread = threading.Thread(
        target=_tail_source_thread,
        kwargs=dict(
            source_path="src",
            target_holder=target_holder,
            event_queue=event_queue,
            cel_include_filters=[],
            cel_exclude_filters=[],
            stop_event=stop_event,
            online_event=online_event,
            read_failure_event=read_failure_event,
            offset_dir_path=offset_dir,
            initial_byte_offset=0,
            watch_group=watch_group,
        ),
        daemon=True,
    )
    thread.start()
    try:
        yield _RunningTailSourceThread(
            event_queue=event_queue,
            stop_event=stop_event,
            read_failure_event=read_failure_event,
            watch_group=watch_group,
            thread=thread,
            events_file=events_file,
        )
    finally:
        stop_event.set()
        online_event.set()
        watch_group.wake_all()
        thread.join(timeout=5.0)
        watch_group.stop()


@contextmanager
def _running_local_tail_source_thread(
    tmp_path: Path, local_provider
) -> Generator[_RunningTailSourceThread, None, None]:
    """Run ``_tail_source_thread`` over a fresh, empty local "src" source.

    Yields once the thread has completed its first read (the offset file
    exists, so the directory watch is bound by then), and stops and joins the
    thread on exit.
    """
    events_dir = tmp_path / "events"
    (events_dir / "src").mkdir(parents=True)
    events_file = events_dir / "src" / "events.jsonl"
    events_file.write_text("")

    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    online_event = threading.Event()
    online_event.set()
    target_holder = [_make_local_host_target(local_provider, events_dir)]

    with _running_tail_source_thread(target_holder, offset_dir, online_event, events_file=events_file) as tail:
        offset_file = offset_dir / "src.offset"
        poll_for_value(
            producer=lambda: True if offset_file.exists() else None,
            timeout=5.0,
            poll_interval=0.2,
        )
        yield tail


@pytest.mark.timeout(30)
def test_tail_source_thread_local_picks_up_new_events(tmp_path: Path, local_provider) -> None:
    """The persistent tail thread detects new content appended to a local events.jsonl (pygtail path)."""
    with _running_local_tail_source_thread(tmp_path, local_provider) as tail:
        assert tail.events_file is not None
        with tail.events_file.open("a") as f:
            f.write('{"timestamp":"2026-01-01T00:00:00Z","event_id":"t1","source":"src"}\n')
            f.flush()

        result = tail.wait_for_event()
        assert result is not None
        assert result.event_id == "t1"


@pytest.mark.timeout(30)
def test_tail_source_thread_watched_tail_stops_on_stop_event_alone(tmp_path: Path, local_provider) -> None:
    """A tail sleeping on its directory-watch wake event exits promptly on stop_event, without wake_all."""
    with _running_local_tail_source_thread(tmp_path, local_provider) as tail:
        # Stop without wake_all: the stop forwarder must wake the watched wait,
        # well inside the 10s fallback poll the wait would otherwise sleep for.
        tail.stop_event.set()
        tail.thread.join(timeout=5.0)
        assert not tail.thread.is_alive()


@pytest.mark.timeout(30)
def test_stream_all_events_follow_detects_new_content(tmp_path: Path, local_provider) -> None:
    """Verify that a tail thread started by _start_tail_thread picks up newly appended events."""
    events_dir = tmp_path / "events"
    (events_dir / "src").mkdir(parents=True)
    events_file = events_dir / "src" / "events.jsonl"
    events_file.write_text('{"timestamp":"2026-01-01T00:00:00Z","event_id":"h1","source":"src"}\n')

    host_target = _make_local_host_target(local_provider, events_dir)

    # Verify historical events are read in non-follow mode
    captured_historical: list[str] = []
    stream_all_events(
        target=host_target,
        on_event=lambda e: captured_historical.append(e.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
    )
    assert "h1" in captured_historical

    # Start a tail thread and verify it picks up new content
    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    stop_event = threading.Event()
    online_event = threading.Event()
    online_event.set()

    watch_group = DirectoryWatchGroup()
    thread = _start_tail_thread(
        target_holder=[host_target],
        source_path="src",
        event_queue=event_queue,
        cel_include_filters=[],
        cel_exclude_filters=[],
        stop_event=stop_event,
        online_event=online_event,
        read_failure_event=threading.Event(),
        offset_dir_path=offset_dir,
        initial_byte_offset=len(events_file.read_bytes()),
        watch_group=watch_group,
    )

    try:
        # Wait for the thread to initialize by polling for the offset file
        offset_file = offset_dir / "src.offset"
        poll_for_value(
            producer=lambda: True if offset_file.exists() else None,
            timeout=5.0,
            poll_interval=0.2,
        )

        # Append new content
        with events_file.open("a") as f:
            f.write('{"timestamp":"2026-01-02T00:00:00Z","event_id":"new1","source":"src"}\n')
            f.flush()

        # Poll for the new event
        result, _, _ = poll_for_value(
            producer=lambda: event_queue.get_nowait() if not event_queue.empty() else None,
            timeout=15.0,
            poll_interval=0.5,
        )
        assert isinstance(result, EventRecord)
        assert result.event_id == "new1"
    finally:
        stop_event.set()
        online_event.set()
        watch_group.wake_all()
        thread.join(timeout=5.0)
        watch_group.stop()


def test_tail_thread_follows_a_common_transcript_written_after_it_starts(tmp_path: Path, local_provider) -> None:
    """A transcript's header (no timestamp) is appended live when a new agent's stream begins."""
    events_dir = tmp_path / "events"
    (events_dir / "claude" / "common_transcript").mkdir(parents=True)
    events_file = events_dir / "claude" / "common_transcript" / "events.jsonl"
    events_file.write_text("")

    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    stop_event = threading.Event()
    online_event = threading.Event()
    online_event.set()
    watch_group = DirectoryWatchGroup()
    thread = _start_tail_thread(
        target_holder=[_make_local_host_target(local_provider, events_dir)],
        source_path="claude/common_transcript",
        event_queue=event_queue,
        cel_include_filters=[],
        cel_exclude_filters=[],
        stop_event=stop_event,
        online_event=online_event,
        read_failure_event=threading.Event(),
        offset_dir_path=offset_dir,
        initial_byte_offset=0,
        watch_group=watch_group,
    )

    try:
        write_common_transcript_events(events_file.parent, SAMPLE_ATIF_STREAM_EVENTS)

        first_event, _, _ = poll_for_value(
            producer=lambda: event_queue.get_nowait() if not event_queue.empty() else None,
            timeout=15.0,
            poll_interval=0.5,
        )
        assert isinstance(first_event, EventRecord)
        assert first_event.event_id == "u1-user"
    finally:
        stop_event.set()
        online_event.set()
        watch_group.wake_all()
        thread.join(timeout=5.0)
        watch_group.stop()


def test_check_for_new_archived_events_finds_newly_rotated_files(tmp_path: Path, local_provider) -> None:
    """Verify _check_for_new_archived_events detects rotated files that appeared after initial scan."""
    events_dir = tmp_path / "events"
    (events_dir / "src").mkdir(parents=True)
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2","source":"src"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    # State says we know about "src" but have seen no rotated files yet
    state = _AllEventsStreamState(
        known_source_paths={"src"},
        known_rotated_files={"src": set()},
    )

    # Simulate a new rotated file appearing
    (events_dir / "src" / "events.jsonl.20260101000000000000").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"old1","source":"src"}\n'
    )

    new_events = list(_check_for_new_archived_events(target, state))

    assert len(new_events) == 1
    assert new_events[0].event_id == "old1"
    assert "events.jsonl.20260101000000000000" in state.known_rotated_files["src"]


def test_check_for_new_archived_events_skips_already_known(tmp_path: Path, local_provider) -> None:
    """Verify _check_for_new_archived_events does not re-read already known rotated files."""
    events_dir = tmp_path / "events"
    (events_dir / "src").mkdir(parents=True)
    (events_dir / "src" / "events.jsonl").write_text("")
    (events_dir / "src" / "events.jsonl.20260101000000000000").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"old1","source":"src"}\n'
    )

    target = _make_local_host_target(local_provider, events_dir)

    # State already knows about the rotated file
    state = _AllEventsStreamState(
        known_source_paths={"src"},
        known_rotated_files={"src": {"events.jsonl.20260101000000000000"}},
    )

    new_events = list(_check_for_new_archived_events(target, state))
    assert new_events == []


def test_refresh_events_target_returns_same_when_no_provider() -> None:
    """Verify refresh_events_target is a no-op when provider info is missing."""
    target = EventsTarget(display_name="test")

    refreshed = refresh_events_target(target)
    assert refreshed is target


def test_refresh_events_target_returns_same_when_no_host_id() -> None:
    """refresh_events_target returns same target when host_id is None."""
    target = EventsTarget(display_name="test", host_id=None)
    result = refresh_events_target(target)
    assert result is target


def test_refresh_events_target_returns_same_when_no_events_subpath() -> None:
    """refresh_events_target returns same target when events_subpath is None."""
    target = EventsTarget(display_name="test", events_subpath=None)
    result = refresh_events_target(target)
    assert result is target


def test_seconds_until_next_housekeeping_online_uses_earlier_of_both_deadlines() -> None:
    timeout = _seconds_until_next_housekeeping(
        now=100.0,
        last_source_scan_time=100.0,
        last_online_check_time=100.0,
        is_online=True,
        is_read_failing=False,
        source_scan_interval=SOURCE_SCAN_INTERVAL_SECONDS,
    )
    assert timeout == min(SOURCE_SCAN_INTERVAL_SECONDS, ONLINE_CHECK_INTERVAL_SECONDS)


def test_seconds_until_next_housekeeping_probes_sooner_while_reads_fail() -> None:
    # A tail that cannot read through its handle should not wait out the whole online interval
    # for the re-resolution that fixes it.
    timeout = _seconds_until_next_housekeeping(
        now=100.0,
        last_source_scan_time=100.0,
        last_online_check_time=100.0,
        is_online=True,
        is_read_failing=True,
        source_scan_interval=SOURCE_SCAN_INTERVAL_SECONDS,
    )
    assert timeout == READ_FAILURE_REPROBE_INTERVAL_SECONDS
    assert timeout < ONLINE_CHECK_INTERVAL_SECONDS


def test_seconds_until_next_housekeeping_offline_ignores_source_scan_deadline() -> None:
    # Offline targets never rescan sources, so only the online probe bounds the wait.
    timeout = _seconds_until_next_housekeeping(
        now=100.0,
        last_source_scan_time=0.0,
        last_online_check_time=100.0,
        is_online=False,
        is_read_failing=False,
        source_scan_interval=SOURCE_SCAN_INTERVAL_SECONDS,
    )
    assert timeout == ONLINE_CHECK_INTERVAL_SECONDS


def test_seconds_until_next_housekeeping_waits_no_longer_than_the_source_scan_interval() -> None:
    timeout = _seconds_until_next_housekeeping(
        now=100.0,
        last_source_scan_time=100.0,
        last_online_check_time=100.0,
        is_online=True,
        is_read_failing=False,
        source_scan_interval=FOLLOW_POLL_INTERVAL_SECONDS,
    )
    assert timeout == FOLLOW_POLL_INTERVAL_SECONDS


def test_source_scan_interval_is_the_follow_poll_while_a_named_source_has_not_appeared() -> None:
    assert _source_scan_interval(["services", "requests"], {"services"}, 0.0) == FOLLOW_POLL_INTERVAL_SECONDS


def test_source_scan_interval_stays_the_follow_poll_until_the_window_ends() -> None:
    seconds = NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS - 0.1
    assert _source_scan_interval(["services"], set(), seconds) == FOLLOW_POLL_INTERVAL_SECONDS


def test_source_scan_interval_is_the_regular_one_once_the_window_ends_without_the_source() -> None:
    seconds = NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS
    assert _source_scan_interval(["services"], set(), seconds) == SOURCE_SCAN_INTERVAL_SECONDS


def test_source_scan_interval_is_the_regular_one_once_every_named_source_is_known() -> None:
    assert _source_scan_interval(["services"], {"services"}, 0.0) == SOURCE_SCAN_INTERVAL_SECONDS


def test_source_scan_interval_is_the_regular_one_when_no_source_is_named() -> None:
    assert _source_scan_interval([], set(), 0.0) == SOURCE_SCAN_INTERVAL_SECONDS


def test_source_scan_interval_ignores_a_name_no_source_can_match() -> None:
    assert _source_scan_interval(["services/"], set(), 0.0) == SOURCE_SCAN_INTERVAL_SECONDS


def test_seconds_until_next_housekeeping_overdue_deadline_clamps_to_zero() -> None:
    timeout = _seconds_until_next_housekeeping(
        now=1000.0,
        last_source_scan_time=0.0,
        last_online_check_time=0.0,
        is_online=True,
        is_read_failing=False,
        source_scan_interval=SOURCE_SCAN_INTERVAL_SECONDS,
    )
    assert timeout == 0.0


def test_handle_online_offline_transition_comes_online_sets_gate(
    local_provider,
) -> None:
    """Coming online swaps in the online target and opens the I/O gate.

    No threads are created or torn down here -- the persistent tail threads pick
    up the swapped target and resume reading once ``online_event`` is set.
    """
    agent_events_subpath = Path("agents") / "does-not-matter" / "events"
    # A target that is currently offline (no readable host) but carries the
    # provider/host_id/events_subpath that lets refresh resolve the online host.
    target = EventsTarget(
        display_name="test",
        provider=local_provider,
        host_id=local_provider.get_host(HostName(LOCAL_HOST_NAME)).id,
        events_subpath=agent_events_subpath,
    )

    state = _AllEventsStreamState(is_online=False)
    target_holder = [target]
    # Starts clear (offline).
    online_event = threading.Event()
    time_before_transition = time.monotonic()

    is_transitioned = _handle_online_offline_transition(
        target_holder=target_holder, state=state, online_event=online_event, is_read_failing=False
    )

    # The local host resolves as online, so the transition should fire (and
    # report itself so the consume loop wakes the watched tails).
    assert is_transitioned is True
    assert state.is_online is True
    assert isinstance(target_holder[0].host, OnlineHostInterface)
    # The gate is opened so the persistent tail threads resume reading.
    assert online_event.is_set()
    # A host that just came online may be about to create the sources the follow names.
    assert state.source_expected_since >= time_before_transition


def test_handle_online_offline_transition_no_change_when_same_state() -> None:
    """A no-op when the online/offline state hasn't changed; the gate is left untouched."""
    target = EventsTarget(display_name="test")

    # No provider info means refresh returns the same target (still offline).
    state = _AllEventsStreamState(is_online=False)
    target_holder = [target]
    # Clear, matching the offline state.
    online_event = threading.Event()

    is_transitioned = _handle_online_offline_transition(
        target_holder=target_holder, state=state, online_event=online_event, is_read_failing=False
    )

    # No transition should have occurred (no provider to refresh).
    assert is_transitioned is False
    assert state.is_online is False
    assert target_holder[0] is target
    assert not online_event.is_set()


def test_handle_online_offline_transition_clears_gate_when_going_offline(
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """Going offline clears the I/O gate so the persistent tail threads stop reading.

    A stopped agent's persisted event files cannot change until its host
    returns, so the follow loop must stop re-reading them every poll -- the
    repeated volume reads (one ``docker exec`` each) are the high-CPU load this
    fix targets. The handler clears ``online_event`` (parking the tail threads
    with zero I/O) while leaving them alive for a later resume.
    """
    host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
    # The volume-backed host is a reader but explicitly not online.
    assert not isinstance(host, OnlineHostInterface)
    events_dir = host.host_dir / "events"
    events_dir.mkdir(parents=True, exist_ok=True)

    # provider / host_id / events_subpath are left unset so refresh_events_target
    # is a no-op and the target stays the offline host built above.
    target = EventsTarget(host=host, events_path=events_dir, display_name="offline host 'local'")

    state = _AllEventsStreamState(is_online=True)
    target_holder = [target]
    online_event = threading.Event()
    # Currently online.
    online_event.set()

    is_transitioned = _handle_online_offline_transition(
        target_holder=target_holder, state=state, online_event=online_event, is_read_failing=False
    )

    # Transitioned online -> offline: the gate is cleared so tailing pauses.
    assert is_transitioned is True
    assert state.is_online is False
    assert not online_event.is_set()


def test_handle_online_offline_transition_re_resolves_an_online_target_whose_reads_fail(
    local_provider,
) -> None:
    """A host that restarted between two probes is online before and after, so no state flip
    ever arrives -- yet the handle the tails hold is dead (Docker re-maps the SSH port). Failing
    reads must make the probe adopt a freshly resolved handle even though the state is the same,
    and leave the gate open so the tails try it at once."""
    stale = _make_refreshable_local_host_target(local_provider)
    state = _AllEventsStreamState(is_online=True)
    target_holder = [stale]
    online_event = threading.Event()
    online_event.set()

    is_transitioned = _handle_online_offline_transition(
        target_holder=target_holder, state=state, online_event=online_event, is_read_failing=True
    )

    assert is_transitioned is True
    assert state.is_online is True
    assert target_holder[0] is not stale
    assert target_holder[0].host is not stale.host
    assert isinstance(target_holder[0].host, OnlineHostInterface)
    assert online_event.is_set()


def test_handle_online_offline_transition_keeps_an_online_target_whose_reads_succeed(
    local_provider,
) -> None:
    """Without failing reads a same-state probe changes nothing: the tails keep the handle and
    the connection they have, rather than being handed a new one every probe."""
    healthy = _make_refreshable_local_host_target(local_provider)
    state = _AllEventsStreamState(is_online=True)
    target_holder = [healthy]
    online_event = threading.Event()
    online_event.set()

    is_transitioned = _handle_online_offline_transition(
        target_holder=target_holder, state=state, online_event=online_event, is_read_failing=False
    )

    assert is_transitioned is False
    assert target_holder[0] is healthy
    assert online_event.is_set()


class _ProviderWithUnreachableHosts(MockProviderInstance):
    """A provider whose host lookup raises ``OSError`` while ``is_lookup_failing`` is set, as with no network."""

    is_lookup_failing: bool = Field(default=True, description="Whether get_host raises")

    def get_host(self, host: HostId | HostName) -> HostInterface:
        if self.is_lookup_failing:
            raise OSError("Network is unreachable")
        return super().get_host(host)


def test_handle_online_offline_transition_warns_once_per_streak_of_failed_online_checks(
    temp_host_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """A probe that keeps failing warns once per streak, and a probe that answers ends the streak.

    While the probe fails, the follow cannot notice its host going offline or coming back,
    so a long streak has to show in the log without a warning on every attempt.
    """
    provider = _ProviderWithUnreachableHosts(
        name=ProviderInstanceName("unreachable"), host_dir=temp_host_dir, mngr_ctx=temp_mngr_ctx
    )
    target = EventsTarget(
        display_name="test",
        provider=provider,
        host_id=HostId.generate(),
        events_subpath=Path("agents") / "does-not-matter" / "events",
    )
    # Offline, so the answering probe (which resolves no host) leaves the state as it is.
    state = _AllEventsStreamState(is_online=False)
    online_event = threading.Event()

    def probe(count: int) -> None:
        for _ in range(count):
            is_transitioned = _handle_online_offline_transition(
                target_holder=[target], state=state, online_event=online_event, is_read_failing=False
            )
            assert is_transitioned is False

    with capture_loguru(level="WARNING") as log_output:
        probe(_ONLINE_CHECK_FAILURES_BEFORE_WARNING - 1)
        assert log_output.getvalue() == ""

        probe(1)
        warnings = log_output.getvalue().splitlines()
        assert len(warnings) == 1
        assert f"{_ONLINE_CHECK_FAILURES_BEFORE_WARNING} times in a row" in warnings[0]
        assert "still treating it as offline" in warnings[0]

        probe(5)
        assert len(log_output.getvalue().splitlines()) == 1

        provider.is_lookup_failing = False
        probe(1)
        assert state.consecutive_online_check_failure_count == 0

        provider.is_lookup_failing = True
        probe(_ONLINE_CHECK_FAILURES_BEFORE_WARNING)
        assert len(log_output.getvalue().splitlines()) == 2


@pytest.mark.timeout(30)
def test_tail_source_thread_does_no_io_while_gate_closed_then_resumes(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """The persistent tail thread reads nothing while ``online_event`` is clear, then
    picks up events once it is set -- the core "no docker exec while offline" guarantee.

    Uses a volume-backed offline host (the offset-read polling path) so any read would
    go through ``read_event_tail_from_offset``; with the gate closed the thread must not
    read at all, so the pre-existing ``e1`` stays out of the queue until the gate opens.
    """
    host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
    assert not isinstance(host, OnlineHostInterface)
    events_dir = host.host_dir / "events"
    (events_dir / "src").mkdir(parents=True, exist_ok=True)
    (events_dir / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src"}\n'
    )

    target = EventsTarget(host=host, events_path=events_dir, display_name="offline host 'local'")
    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    # Clear: gate closed (offline).
    online_event = threading.Event()

    with _running_tail_source_thread([target], offset_dir, online_event) as tail:
        # Give the thread well over a poll interval to (not) act while gated off.
        threading.Event().wait(timeout=FOLLOW_POLL_INTERVAL_SECONDS * 2)
        assert tail.event_queue.empty()

        # Open the gate: the thread now reads the offline volume and delivers e1.
        online_event.set()
        result = tail.wait_for_event()
        assert result is not None
        assert result.event_id == "e1"


@pytest.mark.timeout(30)
def test_tail_source_thread_follows_target_swap_without_recreation(
    tmp_path: Path,
    local_provider,
) -> None:
    """Swapping ``target_holder[0]`` to a new path makes the same thread re-read the new
    source from the start -- the thread follows the target without being recreated.

    (The downstream consume-loop dedup, covered elsewhere, suppresses the repeated ids
    on a real resume; here we assert the thread picks up the swapped path's content.)
    """
    dir_a = tmp_path / "a"
    (dir_a / "src").mkdir(parents=True)
    (dir_a / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-01T00:00:00Z","event_id":"a1","source":"src"}\n'
    )

    dir_b = tmp_path / "b"
    (dir_b / "src").mkdir(parents=True)
    (dir_b / "src" / "events.jsonl").write_text(
        '{"timestamp":"2026-01-02T00:00:00Z","event_id":"b1","source":"src"}\n'
    )

    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    online_event = threading.Event()
    online_event.set()
    target_holder = [_make_local_host_target(local_provider, dir_a)]

    with _running_tail_source_thread(target_holder, offset_dir, online_event) as tail:
        # The thread first reads source A.
        first = tail.wait_for_event()
        assert first is not None
        assert first.event_id == "a1"

        # Swap to a different path (B); the same thread must follow it. A bare
        # holder swap fires no directory event on the old watch, so wake the
        # tail explicitly -- exactly what the consume loop does on the
        # online/offline transition that accompanies every production swap.
        target_holder[0] = _make_local_host_target(local_provider, dir_b)
        tail.watch_group.wake_all()

        second = tail.wait_for_event()
        assert second is not None
        assert second.event_id == "b1"


@pytest.mark.timeout(30)
def test_tail_source_thread_flags_reads_that_keep_failing(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    local_provider,
) -> None:
    """A remote-mechanism tail whose every read fails must say so through the failure event
    once the failures stop looking transient, so the follow loop re-resolves the host instead of
    retrying a dead handle forever in silence."""
    # A volume-backed host reads by offset-read poll (the remote mechanism); pointing it at a
    # directory with no events file makes every poll fail.
    host = _make_offline_volume_backed_host(local_provider, temp_mngr_ctx)
    events_dir = tmp_path / "events"
    (events_dir / "src").mkdir(parents=True)
    target_holder = [EventsTarget(host=host, events_path=events_dir, display_name="test")]
    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    online_event = threading.Event()
    online_event.set()

    with _running_tail_source_thread(target_holder, offset_dir, online_event) as tail:
        # One poll per FOLLOW_POLL_INTERVAL_SECONDS; the flag rises after
        # TAIL_READ_FAILURES_BEFORE_REPROBE failures.
        is_flagged, _, _ = poll_for_value(
            producer=lambda: True if tail.read_failure_event.is_set() else None,
            timeout=FOLLOW_POLL_INTERVAL_SECONDS * (TAIL_READ_FAILURES_BEFORE_REPROBE + 10),
            poll_interval=0.2,
        )
        assert is_flagged is True
        assert tail.event_queue.empty()


class _UnexpectedReaderError(Exception):
    """An exception no layer of the tail's read path handles."""


class _ReaderRaisingUnexpectedError(HostFileReadInterface):
    """A readable host on which every path exists, but every file read raises an error the tail loop does not catch."""

    def read_file(self, path: Path) -> bytes:
        raise _UnexpectedReaderError(f"cannot read {path}")

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        raise _UnexpectedReaderError(f"cannot read {path}")

    def read_text_file(self, path: Path, encoding: str = "utf-8") -> str:
        return self.read_file(path).decode(encoding)

    def path_exists(self, path: Path) -> bool:
        return True

    def get_file_mtime(self, path: Path) -> datetime | None:
        return None

    def list_directory(self, path: Path, *, recursive: bool = False) -> list[VolumeFile]:
        return []


def _follow_one_source(reader: HostFileReadInterface, events_dir: Path) -> None:
    """Follow source "services" of ``reader`` until the follow loop raises, then stop and join the tail thread."""
    stop_event = threading.Event()
    target_holder = [EventsTarget(host=reader, events_path=events_dir, display_name="test")]
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    online_event = threading.Event()
    online_event.set()
    read_failure_event = threading.Event()
    watch_group = DirectoryWatchGroup()
    thread = _start_tail_thread(
        target_holder=target_holder,
        source_path="services",
        event_queue=event_queue,
        cel_include_filters=[],
        cel_exclude_filters=[],
        stop_event=stop_event,
        online_event=online_event,
        read_failure_event=read_failure_event,
        offset_dir_path=events_dir,
        initial_byte_offset=0,
        watch_group=watch_group,
    )
    try:
        _consume_event_queue(
            target_holder=target_holder,
            state=_AllEventsStreamState(is_online=True),
            event_queue=event_queue,
            on_event=lambda event: None,
            cel_include_filters=[],
            cel_exclude_filters=[],
            stop_event=stop_event,
            online_event=online_event,
            read_failure_event=read_failure_event,
            tail_threads=[thread],
            offset_dir_path=events_dir,
            watch_group=watch_group,
        )
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        watch_group.stop()


@pytest.mark.timeout(30)
@pytest.mark.allow_warnings(match=r"Error in thread 'events-tail-services'")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_follow_ends_with_the_readers_error_when_a_tail_thread_dies(tmp_path: Path) -> None:
    """A tail thread killed by an error nothing handles ends the follow, instead of leaving it deaf.

    A follow that outlived its reader would keep running its housekeeping and
    look healthy while that source's events went undelivered.
    """
    with pytest.raises(EventsFollowReaderDiedError, match="source 'services' died") as raised:
        # The helper's shutdown join runs inside this block, so a join that raised the thread's error
        # again would replace the follow's own error and fail the match.
        _follow_one_source(_ReaderRaisingUnexpectedError(), tmp_path / "events")
    assert isinstance(raised.value.__cause__, _UnexpectedReaderError)


def test_build_event_sources_from_grouped_files_multiple_dirs() -> None:
    """Multiple directories should produce multiple EventSourceInfo objects."""
    files_by_dir = {
        "messages": [
            "events.jsonl",
            "events.jsonl.20260415110000000000",
            "events.jsonl.20260415120000000000",
        ],
        "logs": ["events.jsonl"],
    }
    sources = _build_event_sources_from_grouped_files(files_by_dir)

    assert len(sources) == 2
    # Results should be sorted by directory path
    assert sources[0].source_path == "logs"
    assert sources[0].is_current_file_present is True
    assert sources[0].rotated_files == ()

    assert sources[1].source_path == "messages"
    assert sources[1].is_current_file_present is True
    assert len(sources[1].rotated_files) == 2
    # Rotated files should be oldest first (lowest timestamp first)
    assert sources[1].rotated_files == (
        "events.jsonl.20260415110000000000",
        "events.jsonl.20260415120000000000",
    )


def test_build_event_sources_from_grouped_files_only_rotated() -> None:
    """A directory with only rotated files should have is_current_file_present=False."""
    files_by_dir = {
        "messages": ["events.jsonl.20260415110000000000"],
    }
    sources = _build_event_sources_from_grouped_files(files_by_dir)

    assert len(sources) == 1
    assert sources[0].is_current_file_present is False
    assert sources[0].rotated_files == ("events.jsonl.20260415110000000000",)


def test_build_event_sources_from_grouped_files_empty() -> None:
    """Empty input should produce empty output."""
    assert _build_event_sources_from_grouped_files({}) == []


def test_pygtail_offset_file_path_with_source_path() -> None:
    """Source path with slashes should have slashes replaced by underscores."""
    result = _pygtail_offset_file_path("logs/mngr", Path("/tmp/offsets"))
    assert result == "/tmp/offsets/logs_mngr.offset"


def test_pygtail_offset_file_path_with_empty_source_path() -> None:
    """Empty source path should use 'root' as filename."""
    result = _pygtail_offset_file_path("", Path("/tmp/offsets"))
    assert result == "/tmp/offsets/root.offset"


def test_pygtail_offset_file_path_with_simple_source_path() -> None:
    """Simple source path without slashes should be used as-is."""
    result = _pygtail_offset_file_path("messages", Path("/tmp/offsets"))
    assert result == "/tmp/offsets/messages.offset"


def test_events_target_rejects_host_without_events_path(
    local_provider,
) -> None:
    """EventsTarget should reject host set without events_path."""
    host = local_provider.get_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, HostFileReadInterface)
    with pytest.raises(MngrError, match="host and events_path must both be set"):
        EventsTarget(host=host, events_path=None, display_name="bad-target")


def test_parse_event_line_non_dict_json_raises() -> None:
    """JSON arrays cannot be valid events; parse_event_line raises rather than returning None."""
    with pytest.raises(MalformedJsonlLineError, match="Expected JSON object"):
        parse_event_line("[1, 2, 3]", "test")


def test_parse_event_line_backfills_source_into_data() -> None:
    """When 'source' is missing from JSON, it should be backfilled into data."""
    line = '{"timestamp": "2025-01-01T00:00:00Z", "event_id": "evt-1"}'
    result = parse_event_line(line, "my-source")
    assert result is not None
    assert result.source == "my-source"
    assert result.data["source"] == "my-source"


def test_parse_event_line_corrects_mismatched_source() -> None:
    """When 'source' differs from source_hint, it should be corrected."""
    line = '{"timestamp": "2025-01-01T00:00:00Z", "event_id": "evt-1", "source": "wrong_source"}'
    result = parse_event_line(line, "correct_source")
    assert result is not None
    assert result.source == "correct_source"
    assert result.data["source"] == "correct_source"
    assert result.original_source == "wrong_source"
    # raw_line should contain the corrected source
    assert '"source":"correct_source"' in result.raw_line


def test_parse_event_line_matching_source_has_no_original() -> None:
    """When 'source' matches source_hint, original_source should be None."""
    line = '{"timestamp": "2025-01-01T00:00:00Z", "event_id": "evt-1", "source": "messages"}'
    result = parse_event_line(line, "messages")
    assert result is not None
    assert result.source == "messages"
    assert result.original_source is None


def test_record_from_event_data_does_not_mutate_input_when_source_mismatched() -> None:
    """_record_from_event_data must not mutate caller-owned input dicts.

    The function is marked @pure and now accepts dicts owned by
    MalformedJsonLineWarner.parse(); a regression to in-place source-field
    mutation would silently affect callers that retain the dict.
    """
    data = {
        "timestamp": "2025-01-01T00:00:00Z",
        "event_id": "evt-1",
        "source": "wrong_source",
    }
    original_data = dict(data)
    record = _record_from_event_data(data, '{"event_id":"evt-1"}', "correct_source")
    assert record is not None
    assert record.source == "correct_source"
    assert record.data["source"] == "correct_source"
    # Caller-owned input dict must be untouched.
    assert data == original_data


def test_record_from_event_data_does_not_mutate_input_when_source_missing() -> None:
    """Backfilling a missing source must not mutate the caller-owned dict."""
    data = {"timestamp": "2025-01-01T00:00:00Z", "event_id": "evt-1"}
    original_data = dict(data)
    record = _record_from_event_data(data, '{"event_id":"evt-1"}', "my-source")
    assert record is not None
    assert record.data["source"] == "my-source"
    assert data == original_data


def test_create_source_mismatch_warning_has_correct_fields() -> None:
    warning = _create_source_mismatch_warning("bad_source", "good_source")
    assert warning.source == "event_watcher"
    assert warning.data["type"] == "warn_about_incorrect_source_field"
    assert warning.data["original_source"] == "bad_source"
    assert warning.data["correct_source"] == "good_source"
    assert warning.event_id.startswith("evt-")
    assert "bad_source" in warning.data["message"]
    assert "good_source" in warning.data["message"]


def test_maybe_emit_source_mismatch_warning_skips_when_no_mismatch() -> None:
    """No warning emitted when original_source is None."""
    emitted: list[EventRecord] = []
    warned: set[str] = set()

    event_no_mismatch = EventRecord(
        raw_line="{}",
        timestamp="2025-01-01T00:00:00Z",
        event_id="evt-1",
        source="messages",
        data={"source": "messages"},
    )

    _maybe_emit_source_mismatch_warning(event_no_mismatch, warned, emitted.append)
    assert len(emitted) == 0


def test_sort_rotated_files_mixed_valid_and_invalid() -> None:
    """Non-matching filenames should be ignored."""
    result = _sort_rotated_files_oldest_first(
        [
            "events.jsonl.20260415130000000000",
            "not-a-rotated-file.txt",
            "events.jsonl.20260415110000000000",
            "events.jsonl.20260415120000000000",
        ]
    )
    assert result == [
        "events.jsonl.20260415110000000000",
        "events.jsonl.20260415120000000000",
        "events.jsonl.20260415130000000000",
    ]


def test_build_event_sources_from_listing_skips_paths_not_under_base() -> None:
    """Entries whose path is not under events_path should be ignored."""
    entries = [
        _file_entry("/other/path/events.jsonl"),
        _file_entry("/base/path/messages/events.jsonl"),
    ]
    result = _build_event_sources_from_listing(entries, Path("/base/path"))
    assert len(result) == 1
    assert result[0].source_path == "messages"


class _InMemoryTailReader(HostFileReadInterface):
    """Reader serving one in-memory events file through the real ranged-read contract.

    Reproduces what a remote host's ``read_file_tail_from_offset`` returns -- the size
    the same call saw, and empty content at or past EOF -- so the offset walk under
    test is the production one rather than a paraphrase of it.
    """

    content: bytes = b""
    requested_start_bytes: list[int] = Field(default_factory=list)
    requested_max_byte_counts: list[int | None] = Field(default_factory=list)

    def read_file(self, path: Path) -> bytes:
        return self.content

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        self.requested_start_bytes.append(start_byte)
        self.requested_max_byte_counts.append(max_byte_count)
        return FileTailRead(
            file_size=len(self.content),
            content=self.content[start_byte : None if max_byte_count is None else start_byte + max_byte_count],
        )

    def read_text_file(self, path: Path, encoding: str = "utf-8") -> str:
        return self.content.decode(encoding)

    def path_exists(self, path: Path) -> bool:
        return True

    def get_file_mtime(self, path: Path) -> datetime | None:
        return None

    def list_directory(self, path: Path, *, recursive: bool = False) -> list[VolumeFile]:
        return []


def _event_line(event_id: str, day: int = 1) -> bytes:
    return f'{{"timestamp":"2026-01-{day:02d}T00:00:00Z","event_id":"{event_id}","source":"src"}}\n'.encode("utf-8")


def _lines_spanning_more_than_one_read_chunk() -> list[bytes]:
    """Event lines ``e0000000``, ``e0000001``, ... whose total size exceeds one event-file read chunk."""
    lines = [_event_line(f"e{idx:07d}") for idx in range(_EVENT_FILE_READ_CHUNK_BYTES // 60 + 1_000)]
    assert sum(len(line) for line in lines) > _EVENT_FILE_READ_CHUNK_BYTES
    return lines


def _poll_remote_source(
    reader: _InMemoryTailReader,
    byte_offset: int,
    warner: MalformedJsonLineWarner,
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure],
) -> tuple[int, list[str]]:
    """Run one poll and return the new offset plus the event ids it enqueued."""
    target = EventsTarget(host=reader, events_path=Path("/fake/events"), display_name="test")
    new_offset = _read_remote_source_once(target, "src", byte_offset, warner, event_queue, [], [])
    emitted = []
    while not event_queue.empty():
        item = event_queue.get_nowait()
        assert isinstance(item, EventRecord)
        emitted.append(item.event_id)
    return new_offset, emitted


def test_read_remote_source_once_walks_the_offset_across_partials_eof_and_rotation() -> None:
    """The poll sequence a follow session actually drives, with no event lost or doubled.

    Grow with a torn trailing line, complete it, idle at EOF, then rotate. Each step's
    offset must land on a line boundary in the file's real bytes, since the next ranged
    read starts exactly there.
    """
    first = _event_line("e1")
    torn = b'{"timestamp":"2026-01-02T00:00:00Z","event_id":"e2"'
    rest_of_torn = b',"source":"src"}\n'
    reader = _InMemoryTailReader(content=first + torn)
    warner = MalformedJsonLineWarner(source_description="test")
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()

    with capture_loguru(level="WARNING") as log_output:
        # The torn line is held back rather than emitted as two halves.
        offset, emitted = _poll_remote_source(reader, 0, warner, event_queue)
        assert emitted == ["e1"]
        assert offset == len(first)

        # Once the writer flushes the rest, the held-back line arrives whole and once.
        reader.content = first + torn + rest_of_torn
        offset, emitted = _poll_remote_source(reader, offset, warner, event_queue)
        assert emitted == ["e2"]
        assert offset == len(reader.content)

        # Idling at EOF transfers nothing and leaves the offset alone.
        offset, emitted = _poll_remote_source(reader, offset, warner, event_queue)
        assert emitted == []
        assert offset == len(reader.content)

        # Rotation: the file is now shorter than the saved offset, so the poll re-reads
        # from the start (the consume loop's event-id dedup is the backstop for events
        # the new file happens to repeat).
        reader.content = _event_line("e3", day=3)
        offset, emitted = _poll_remote_source(reader, offset, warner, event_queue)
        assert emitted == ["e3"]
        assert offset == len(reader.content)

    assert log_output.getvalue() == ""
    # Every poll asks only for the bytes past its saved offset; the rotation poll then
    # re-reads from the start.
    whole_length = len(first + torn + rest_of_torn)
    assert reader.requested_start_bytes == [0, len(first), whole_length, whole_length, 0]


def test_read_remote_source_once_offset_stays_on_a_line_boundary_past_an_undecodable_byte() -> None:
    """An undecodable byte must not push the offset past the line it sits in.

    The offset indexes the file's real bytes, but the line is reported as text, where
    the byte becomes a 3-byte U+FFFD. Counting the text would leave every later poll
    starting mid-line, which drops every subsequent event for the rest of the session.
    """
    corrupt = b'{"timestamp":"2026-01-01T00:00:00Z","event_id":"e1","source":"src","note":"\xff"}\n'
    reader = _InMemoryTailReader(content=corrupt)
    warner = MalformedJsonLineWarner(source_description="test")
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()

    offset, emitted = _poll_remote_source(reader, 0, warner, event_queue)
    assert emitted == ["e1"]
    assert offset == len(corrupt)

    # The next line is then read whole, rather than truncated at the front.
    reader.content = corrupt + _event_line("e2", day=2)
    offset, emitted = _poll_remote_source(reader, offset, warner, event_queue)
    assert emitted == ["e2"]
    assert offset == len(reader.content)


def test_read_remote_source_once_advances_past_valid_json_lines_that_are_not_events() -> None:
    """A line the follow cannot turn into an event must not stop the follow at that line.

    The tail loop treats an exception from a poll as a failed read and retries from the
    same offset, so a line that raised would be re-read forever and nothing after it
    would ever be delivered.
    """
    content = _event_line("e1") + b'{"bad":"\xff"}\n' + b"[1, 2, 3]\n" + _event_line("e2", day=2)
    reader = _InMemoryTailReader(content=content)
    warner = MalformedJsonLineWarner(source_description="test")
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()

    with capture_loguru(level="WARNING") as log_output:
        offset, emitted = _poll_remote_source(reader, 0, warner, event_queue)

    assert emitted == ["e1", "e2"]
    assert offset == len(content)
    assert "timestamp" in log_output.getvalue()
    assert "not a JSON object" in log_output.getvalue()


@pytest.mark.parametrize("is_sized_by_caller", [True, False])
def test_a_history_larger_than_one_read_is_parsed_whole_from_bounded_reads(is_sized_by_caller: bool) -> None:
    """A history bigger than one read chunk comes back complete, with no read ever unbounded.

    Lines straddle the chunk boundaries, so a line split across two reads must be
    joined rather than parsed as two halves. A file the caller did not size (a rotated
    file) stops at the size its first read reports.
    """
    lines = _lines_spanning_more_than_one_read_chunk()
    content = b"".join(lines)
    reader = _InMemoryTailReader(content=content)
    target = EventsTarget(host=reader, events_path=Path("/events"), display_name="test")

    end_byte = len(content) if is_sized_by_caller else None
    events = list(_iter_events_from_file(target, "src/events.jsonl", "src", end_byte))

    assert [event.event_id for event in events] == [f"e{idx:07d}" for idx in range(len(lines))]
    assert len(reader.requested_start_bytes) > 1
    assert all(
        max_byte_count is not None and max_byte_count <= _EVENT_FILE_READ_CHUNK_BYTES
        for max_byte_count in reader.requested_max_byte_counts
    )


def _service_event(event_id: str, timestamp: str, service: str, event_type: str = "service_registered") -> str:
    return json.dumps(
        {"timestamp": timestamp, "type": event_type, "event_id": event_id, "source": "services", "service": service}
    )


def test_latest_by_emits_only_the_newest_past_event_per_field_value(tmp_path: Path, local_provider) -> None:
    """A services history re-announcing the same apps is replayed as each service's latest registration.

    A deregistration is the latest event for its service, so a removed service stays
    removed; an event without the field is passed through; an older rotated file
    cannot override a newer registration.
    """
    services_dir = tmp_path / "events" / "services"
    services_dir.mkdir(parents=True)
    (services_dir / "events.jsonl.20260101000000000000").write_text(
        _service_event("rotated-web", "2026-01-01T00:00:00Z", "web") + "\n"
    )
    current_lines = [_service_event(f"web-{idx}", f"2026-01-02T00:00:{idx:02d}Z", "web") for idx in range(20)] + [
        _service_event("chat-up", "2026-01-02T00:01:00Z", "chat"),
        json.dumps({"timestamp": "2026-01-02T00:01:30Z", "type": "note", "event_id": "note", "source": "services"}),
        _service_event("chat-down", "2026-01-02T00:02:00Z", "chat", event_type="service_deregistered"),
        _service_event("docs-up", "2026-01-02T00:03:00Z", "docs"),
    ]
    (services_dir / "events.jsonl").write_text("\n".join(current_lines) + "\n")
    target = _make_local_host_target(local_provider, tmp_path / "events")
    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda event: captured.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
        latest_by_field_by_source={"services": "service"},
    )

    assert captured == ["note", "web-19", "chat-down", "docs-up"]


def test_latest_by_leaves_other_sources_unfolded(tmp_path: Path, local_provider) -> None:
    """A rule names one source: another source's events sharing the field are all emitted."""
    events_dir = tmp_path / "events"
    (events_dir / "services").mkdir(parents=True)
    (events_dir / "requests").mkdir(parents=True)
    (events_dir / "services" / "events.jsonl").write_text(
        _service_event("s1", "2026-01-01T00:00:00Z", "web")
        + "\n"
        + _service_event("s2", "2026-01-01T00:00:01Z", "web")
        + "\n"
    )
    (events_dir / "requests" / "events.jsonl").write_text(
        json.dumps({"timestamp": "2026-01-01T00:00:02Z", "event_id": "r1", "source": "requests", "service": "web"})
        + "\n"
        + json.dumps({"timestamp": "2026-01-01T00:00:03Z", "event_id": "r2", "source": "requests", "service": "web"})
        + "\n"
    )
    target = _make_local_host_target(local_provider, events_dir)
    captured: list[str] = []

    stream_all_events(
        target=target,
        on_event=lambda event: captured.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        tail_count=None,
        head_count=None,
        is_follow=False,
        latest_by_field_by_source={"services": "service"},
    )

    assert sorted(captured) == ["r1", "r2", "s2"]


def test_a_reread_of_a_folded_source_replays_nothing_the_fold_accounted_for() -> None:
    """A follow tail re-reading a folded source from its start emits only events it has not passed by.

    The history fold never emitted the events it dropped, so dropping duplicates by id
    alone would let a re-read replay all of them. Services timestamps have whole-second
    precision, so a tie is not proof of a re-read: a new event in the same second as
    the newest one still goes out, while a dropped event from that second does not.
    """
    state = _AllEventsStreamState(latest_by_field_by_source={"services": "service"})
    emitted: list[str] = []
    history = [
        _service_event("web-old", "2026-01-01T00:00:01Z", "web"),
        _service_event("web-up", "2026-01-01T00:00:02Z", "web"),
        _service_event("web-down", "2026-01-01T00:00:02Z", "web", event_type="service_deregistered"),
        _service_event("chat-up", "2026-01-01T00:00:01Z", "chat"),
    ]

    def emit(line: str) -> None:
        _emit_event_once(parse_event_line(line, "services"), state, lambda event: emitted.append(event.event_id))

    _emit_history(
        iter([parse_event_line(line, "services") for line in history]),
        state,
        lambda event: emitted.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        head_count=None,
        tail_count=None,
    )
    assert emitted == ["chat-up", "web-down"]

    for line in history:
        emit(line)
    assert emitted == ["chat-up", "web-down"]

    followed = [
        _service_event("web-up-again", "2026-01-01T00:00:02Z", "web"),
        _service_event("web-later", "2026-01-01T00:00:03Z", "web"),
    ]
    for line in followed + followed:
        emit(line)
    assert emitted == ["chat-up", "web-down", "web-up-again", "web-later"]
    # A long follow of a folded source must not keep an id per event it emits.
    assert state.emitted_event_ids == set()


def test_a_folded_history_offering_events_again_still_emits_each_values_newest_event() -> None:
    """The rotation guard re-reads a file rotated after the history read it, so the fold sees those events twice.

    A re-offered event is the same event, not a later one at the same time: it must
    neither hide the kept event nor displace a later event that shares its timestamp.
    """
    history = [
        _service_event("web-up", "2026-01-01T00:00:01Z", "web"),
        _service_event("web-down", "2026-01-01T00:00:01Z", "web", event_type="service_deregistered"),
        _service_event("chat-up", "2026-01-01T00:00:02Z", "chat"),
    ]
    state = _AllEventsStreamState(latest_by_field_by_source={"services": "service"})
    emitted: list[str] = []

    _emit_history(
        iter([parse_event_line(line, "services") for line in history + history]),
        state,
        lambda event: emitted.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        head_count=None,
        tail_count=None,
    )

    assert emitted == ["web-down", "chat-up"]


class _NoRangedReadReader(_InMemoryTailReader):
    """A reader like an offline host's volume: every read returns the rest of the file, whatever the cap."""

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        self.requested_start_bytes.append(start_byte)
        return FileTailRead(file_size=len(self.content), content=self.content[start_byte:])


def test_a_host_without_ranged_reads_is_read_once_and_only_up_to_the_sized_end() -> None:
    """A host that ignores the cap is read in one piece, and lines appended after sizing are left for the tail."""
    sized = _event_line("e1") + _event_line("e2", day=2)
    reader = _NoRangedReadReader(content=sized + _event_line("appended", day=3))
    target = EventsTarget(host=reader, events_path=Path("/events"), display_name="test")

    events = list(_iter_events_from_file(target, "src/events.jsonl", "src", len(sized)))

    assert [event.event_id for event in events] == ["e1", "e2"]
    assert reader.requested_start_bytes == [0]


def test_a_rotated_file_on_a_host_without_ranged_reads_is_read_once() -> None:
    """An unsized read takes its end from its one read, rather than reading the whole file once more just to size it.

    The one piece is bigger than a read chunk and is parsed a chunk at a time, so lines
    straddling the chunk boundaries must still be joined.
    """
    lines = _lines_spanning_more_than_one_read_chunk()
    content = b"".join(lines)
    reader = _NoRangedReadReader(content=content)
    target = EventsTarget(host=reader, events_path=Path("/events"), display_name="test")

    events = list(_iter_events_from_file(target, "src/events.jsonl.20260101000000000000", "src", None))

    assert [event.event_id for event in events] == [f"e{idx:07d}" for idx in range(len(lines))]
    assert reader.requested_start_bytes == [0]


class _FailingFromByteReader(_InMemoryTailReader):
    """Serves the file's first line, then fails every read from ``first_failing_byte`` on, like a dropped connection."""

    first_failing_byte: int = 1

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        if start_byte >= self.first_failing_byte:
            raise OSError("connection lost")
        return FileTailRead(file_size=len(self.content), content=self.content[: self.content.index(b"\n") + 1])


@pytest.mark.parametrize(
    ("first_failing_byte", "expected_event_ids"),
    [(0, []), (1, ["e1"])],
)
def test_a_sized_history_read_failing_short_of_its_end_says_so(
    first_failing_byte: int, expected_event_ids: list[str]
) -> None:
    """The follow tail starts past the unread part, so losing it must not go unreported, even from the first read."""
    content = _event_line("e1") + _event_line("e2", day=2)
    target = EventsTarget(
        host=_FailingFromByteReader(content=content, first_failing_byte=first_failing_byte),
        events_path=Path("/events"),
        display_name="test",
    )

    with capture_loguru(level="WARNING") as log_output:
        events = list(_iter_events_from_file(target, "src/events.jsonl", "src", len(content)))

    assert [event.event_id for event in events] == expected_event_ids
    assert "Stopped reading event file 'src/events.jsonl' at byte" in log_output.getvalue()


def test_a_source_first_seen_during_follow_has_its_history_folded(tmp_path: Path, local_provider) -> None:
    """--latest-by folds a source's past events even when the source only appears after the follow started."""
    services_dir = tmp_path / "events" / "services"
    services_dir.mkdir(parents=True)
    (services_dir / "events.jsonl").write_text(
        "\n".join(
            [
                _service_event("web-old", "2026-01-01T00:00:00Z", "web"),
                json.dumps(
                    {"timestamp": "2026-01-01T00:00:30Z", "type": "note", "event_id": "note", "source": "services"}
                ),
                _service_event("web-new", "2026-01-01T00:01:00Z", "web"),
            ]
        )
        + "\n"
    )
    state = _AllEventsStreamState(latest_by_field_by_source={"services": "service"})
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()
    emitted: list[str] = []

    _rescan_and_start_new_tail_threads(
        target_holder=[_make_local_host_target(local_provider, tmp_path / "events")],
        state=state,
        event_queue=event_queue,
        on_event=lambda event: emitted.append(event.event_id),
        cel_include_filters=[],
        cel_exclude_filters=[],
        stop_event=threading.Event(),
        online_event=threading.Event(),
        read_failure_event=threading.Event(),
        tail_threads=[],
        offset_dir_path=None,
        watch_group=DirectoryWatchGroup(),
    )

    assert emitted == ["note", "web-new"]
    assert event_queue.empty()


def test_read_remote_source_once_takes_a_large_backlog_in_capped_reads() -> None:
    """A re-read from the start of a large file is held a piece at a time, yet one poll still delivers all of it.

    The backlog includes a line longer than one piece, which must be read whole rather than stall the follow.
    """
    short_lines = _lines_spanning_more_than_one_read_chunk()
    long_line = json.dumps(
        {
            "timestamp": "2026-01-02T00:00:00Z",
            "event_id": "long",
            "source": "src",
            "note": "x" * _EVENT_FILE_READ_CHUNK_BYTES,
        }
    ).encode("utf-8")
    reader = _InMemoryTailReader(content=b"".join(short_lines) + long_line + b"\n" + _event_line("last", day=3))
    warner = MalformedJsonLineWarner(source_description="test")
    event_queue: queue_mod.Queue[EventRecord | _TailSourceFailure] = queue_mod.Queue()

    offset, emitted = _poll_remote_source(reader, 0, warner, event_queue)

    assert emitted == [f"e{idx:07d}" for idx in range(len(short_lines))] + ["long", "last"]
    assert offset == len(reader.content)
    assert None not in reader.requested_max_byte_counts
