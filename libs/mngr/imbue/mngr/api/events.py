import hashlib
import heapq
import json
import queue
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from datetime import timezone
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any
from typing import Final
from uuid import uuid4

from loguru import logger
from pydantic import Field
from pydantic import model_validator
from pygtail import Pygtail

from imbue.concurrency_group.thread_utils import ObservableThread
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import ROTATED_JSONL_PATTERN
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.logging import trace_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.find import filter_one_host
from imbue.mngr.api.find import find_one_agent
from imbue.mngr.api.providers import get_all_provider_instances_and_skipped
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import EventsFollowReaderDiedError
from imbue.mngr.errors import MalformedJsonlLineError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.offline_host import try_resolve_readable_host
from imbue.mngr.interfaces.data_types import FileTailRead
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import VolumeFile
from imbue.mngr.interfaces.host import HostFileReadInterface
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentOrHostAddress
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.utils.cel_utils import apply_cel_filters_to_context
from imbue.mngr.utils.file_watch import DirectoryWatchGroup
from imbue.mngr.utils.file_watch import WATCHED_TAIL_FALLBACK_POLL_SECONDS
from imbue.mngr.utils.file_watch import start_event_forwarder
from imbue.mngr.utils.jsonl_warn import MalformedJsonLineWarner
from imbue.mngr.utils.jsonl_warn import split_complete_lines_from_bytes

# Poll interval for tails that cannot be woken by a directory watch: remote
# (SSH/volume) targets, and local targets whose watch could not be established.
# This is the delivery latency for those tails, so it must stay short.
FOLLOW_POLL_INTERVAL_SECONDS: Final[float] = 1.0
SOURCE_SCAN_INTERVAL_SECONDS: Final[float] = 10.0
# How long a follow rescans at FOLLOW_POLL_INTERVAL_SECONDS for a named source that has not
# appeared, counted from when a new source was last expected (see _source_scan_interval).
# Long enough for a workspace that just started to register its services.
NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS: Final[float] = 60.0
ONLINE_CHECK_INTERVAL_SECONDS: Final[float] = 30.0
# Interval between the follow loop's host probes while a tail reports that its reads are failing,
# in place of the regular online-check interval; each probe re-resolves the host handle.
READ_FAILURE_REPROBE_INTERVAL_SECONDS: Final[float] = 5.0
# Consecutive failed polls before a tail thread asks the follow loop to re-resolve the host; the
# first failure or two is often a transient the SSH layer's own retry already covers.
TAIL_READ_FAILURES_BEFORE_REPROBE: Final[int] = 3
# Consecutive failed polls after which a tail thread says so at warning level, once, so a follow
# that has quietly stopped delivering is visible in the log.
_TAIL_READ_FAILURES_BEFORE_WARNING: Final[int] = 30
# Consecutive failed host probes after which the follow loop says so at warning level, once: while
# the probe keeps failing the loop cannot notice the host going offline or coming back.
_ONLINE_CHECK_FAILURES_BEFORE_WARNING: Final[int] = 10
_EVENTS_JSONL_FILENAME: Final[str] = "events.jsonl"
_STREAM_HEADER_RECORD_TYPE: Final[str] = "header"
# How much of an event file one read pulls into memory at a time.
_EVENT_FILE_READ_CHUNK_BYTES: Final[int] = 8 * 1024 * 1024


class EventsTarget(FrozenModel):
    """Resolved target for the events command."""

    host: HostFileReadInterface | None = Field(
        default=None,
        description="Readable host (online host, or a stopped host whose volume is reachable) for reading events",
    )
    events_path: Path | None = Field(
        default=None, description="Absolute path to the events directory under the host's host_dir"
    )
    display_name: str = Field(description="Human-readable name for the target (agent or host)")
    provider: BaseProviderInstance | None = Field(
        default=None, description="Provider instance for re-checking online status"
    )
    host_id: HostId | None = Field(default=None, description="Host ID for re-checking online status")
    events_subpath: Path | None = Field(
        default=None, description="Events subpath relative to host_dir for refreshing the target"
    )

    model_config = {"arbitrary_types_allowed": True}

    @model_validator(mode="after")
    def _validate_host_and_events_path_are_paired(self) -> "EventsTarget":
        """Ensure host and events_path are either both set or both None."""
        is_host_set = self.host is not None
        is_path_set = self.events_path is not None
        if is_host_set != is_path_set:
            raise MngrError("host and events_path must both be set or both be None")
        return self


class EventRecord(FrozenModel):
    """A single parsed event from a JSONL event file."""

    raw_line: str = Field(description="The JSONL line (may be re-serialized if source was corrected)")
    timestamp: str = Field(description="ISO 8601 timestamp from the event envelope")
    event_id: str = Field(description="Unique event ID from the envelope")
    source: str = Field(description="Event source (subdirectory name)")
    data: dict[str, Any] = Field(description="Full parsed JSON dict for CEL filtering")
    original_source: str | None = Field(
        default=None,
        description="Original source from the event JSON if it differed from the path-derived source",
    )


class EventSourceInfo(FrozenModel):
    """Describes a discovered event source (a subdirectory containing events.jsonl)."""

    source_path: str = Field(description="Path relative to events dir, e.g. 'messages' or 'logs/mngr'")
    rotated_files: tuple[str, ...] = Field(
        description="Sorted rotated file names, oldest first (e.g. events.jsonl.20260301, events.jsonl.20260302)"
    )
    is_current_file_present: bool = Field(default=True, description="Whether events.jsonl exists in this source")


class _TailSourceFailure(FrozenModel):
    """The death of a follow's tail thread, handed to the follow loop through the event queue."""

    model_config = {"arbitrary_types_allowed": True}

    source_path: str = Field(description="Source whose tail thread died")
    error: BaseException = Field(description="The exception that ended the thread")


class _FoldedNewest(FrozenModel):
    """The newest timestamp a ``--latest-by`` value has had, and the events seen at exactly that time."""

    timestamp: str = Field(description="The newest timestamp emitted or folded away for the value")
    seen_event_ids: frozenset[str] = Field(description="Ids of the events at that timestamp already accounted for")


@pure
def _with_event_seen(newest: _FoldedNewest | None, timestamp: str, event_ids: frozenset[str]) -> _FoldedNewest:
    """``newest`` updated with events seen at ``timestamp``, which a newer timestamp replaces and an older one leaves."""
    if newest is None or timestamp > newest.timestamp:
        return _FoldedNewest(timestamp=timestamp, seen_event_ids=event_ids)
    if timestamp == newest.timestamp:
        return newest.model_copy_update(
            to_update(newest.field_ref().seen_event_ids, newest.seen_event_ids | event_ids)
        )
    return newest


class _AllEventsStreamState(MutableModel):
    """Mutable state for the all-events streaming loop."""

    emitted_event_ids: set[str] = Field(
        default_factory=set, description="Event IDs already emitted, for deduplication"
    )
    known_source_paths: set[str] = Field(
        default_factory=set, description="Source paths for which tail threads have been started"
    )
    known_rotated_files: dict[str, set[str]] = Field(
        default_factory=dict, description="Map from source_path to set of rotated file names already read"
    )
    is_online: bool = Field(default=False, description="Whether the target is currently considered online")
    last_source_scan_time: float = Field(default=0.0, description="Monotonic time of last directory scan")
    source_expected_since: float = Field(
        default=0.0,
        description="Monotonic time a new source was last expected: the follow's start, the last scan that "
        "found a new source, or the target coming online",
    )
    warned_incorrect_sources: set[str] = Field(
        default_factory=set,
        description="Original source values for which a mismatch warning has already been emitted",
    )
    consecutive_online_check_failure_count: int = Field(
        default=0, description="Host probes in a row that failed to answer online/offline"
    )
    latest_by_field_by_source: dict[str, str] = Field(
        default_factory=dict,
        description="Per source, the field whose newest event per value is all that is emitted (--latest-by)",
    )
    newest_by_fold_key: dict[tuple[str, str], _FoldedNewest] = Field(
        default_factory=dict,
        description="Per folded (source, field value), the newest timestamp seen and the events seen at it",
    )


class _LatestByFold(MutableModel):
    """A history replay's ``--latest-by`` fold: the newest event offered per folded (source, field value)."""

    field_by_source: dict[str, str] = Field(description="Per source, the field whose newest event per value is kept")
    kept_by_fold_key: dict[tuple[str, str], EventRecord] = Field(
        default_factory=dict, description="Per folded (source, field value), the newest event offered so far"
    )
    dropped_ids_at_kept_timestamp_by_fold_key: dict[tuple[str, str], frozenset[str]] = Field(
        default_factory=dict,
        description="Per folded value, the events dropped that share the kept event's timestamp",
    )

    def offer(self, event: EventRecord) -> bool:
        """Hold ``event`` if a rule folds it and it is the newest for its value; return whether a rule folds it."""
        fold_key = _latest_by_fold_key(event, self.field_by_source)
        if fold_key is None:
            return False
        kept = self.kept_by_fold_key.get(fold_key)
        if kept is None or event.timestamp > kept.timestamp:
            self.kept_by_fold_key[fold_key] = event
            self.dropped_ids_at_kept_timestamp_by_fold_key[fold_key] = frozenset()
        elif event.timestamp == kept.timestamp:
            dropped_ids = self.dropped_ids_at_kept_timestamp_by_fold_key[fold_key]
            # An id already offered at this time is a re-read (the rotation guard reads a
            # rotated file again), not a later event, so it must not displace anything.
            if event.event_id != kept.event_id and event.event_id not in dropped_ids:
                # The later of two events at one time wins, as in the file it was read from.
                self.dropped_ids_at_kept_timestamp_by_fold_key[fold_key] = dropped_ids | {kept.event_id}
                self.kept_by_fold_key[fold_key] = event
        else:
            pass
        return True

    def record_dropped_into(self, state: _AllEventsStreamState) -> None:
        """Record the dropped events that tie with a kept one, so a re-read of them is not emitted as new."""
        for fold_key, dropped_ids in self.dropped_ids_at_kept_timestamp_by_fold_key.items():
            if dropped_ids:
                state.newest_by_fold_key[fold_key] = _with_event_seen(
                    state.newest_by_fold_key.get(fold_key), self.kept_by_fold_key[fold_key].timestamp, dropped_ids
                )

    def kept_events(self) -> list[EventRecord]:
        """The newest event held per folded value, in timestamp order."""
        return sort_events_by_timestamp(tuple(self.kept_by_fold_key.values()))


def try_build_events_target_for_agent(
    *,
    mngr_ctx: MngrContext,
    agent_id: AgentId,
    agent_name: str,
    host_id: HostId,
    provider_name: ProviderInstanceName,
) -> EventsTarget | None:
    """Build an ``EventsTarget`` for an agent given its identity, or None if unreadable.

    Unlike ``resolve_events_target``, this skips the agent-name discovery step
    -- it assumes the caller already has an ``AgentDetails`` (e.g. from
    ``list_agents``) and just wants the events handle. Returns ``None`` when
    the agent's host has neither a readable volume nor an online interface to
    read events from (rather than raising) so a multi-agent walker can skip the
    agent and continue with the others.
    """
    provider = get_provider_instance(provider_name, mngr_ctx)
    agent_events_subpath = Path("agents") / str(agent_id) / "events"
    host, events_path = _try_get_readable_host_for_events(provider, host_id, agent_events_subpath)
    if host is None:
        return None
    return EventsTarget(
        host=host,
        events_path=events_path,
        display_name=f"agent '{agent_name}'",
        provider=provider,
        host_id=host_id,
        events_subpath=agent_events_subpath,
    )


def resolve_events_target(
    address: AgentOrHostAddress,
    mngr_ctx: MngrContext,
) -> EventsTarget:
    """Resolve an :class:`AgentOrHostAddress` to an :class:`EventsTarget`.

    Agent vs host is decided by the address type (no state-based fallback).
    When the target host is online, the returned :class:`EventsTarget`
    includes the online host and events path for direct command execution
    (e.g. ``tail -f``).
    """
    if isinstance(address, AgentAddress):
        return _resolve_agent_events_target(address, mngr_ctx)
    return _resolve_host_events_target(address, mngr_ctx)


def _resolve_agent_events_target(address: AgentAddress, mngr_ctx: MngrContext) -> EventsTarget:
    # An address that names the agent, its host and its provider by id
    # (``agent-...@host-....docker``, as a create's ``created`` event reports
    # them) needs no discovery, which on a machine with many containers and
    # providers costs seconds a caller following a short boot does not have.
    # The provider is loaded the way discovery loads it, so one that is removed,
    # disabled, empty or unreachable is left to the lookup below to report.
    if (
        isinstance(address.agent, AgentId)
        and address.host is not None
        and isinstance(address.host.host, HostId)
        and address.host.provider is not None
        and get_all_provider_instances_and_skipped(mngr_ctx, (str(address.host.provider),))[0]
    ):
        with log_span("Getting events access for agent {} by its ids", address.agent):
            direct_target = try_build_events_target_for_agent(
                mngr_ctx=mngr_ctx,
                agent_id=address.agent,
                agent_name=str(address.agent),
                host_id=address.host.host,
                provider_name=address.host.provider,
            )
        if direct_target is not None:
            return direct_target
        logger.debug("The host of {} is not readable by its ids; resolving it through discovery", address)
    host_ref, agent_ref = find_one_agent(address, mngr_ctx)
    return build_events_target_for_discovered_agent(host_ref, agent_ref, mngr_ctx)


def build_events_target_for_discovered_agent(
    host_ref: DiscoveredHost,
    agent_ref: DiscoveredAgent,
    mngr_ctx: MngrContext,
) -> EventsTarget:
    """Build the ``EventsTarget`` for an already-discovered agent, raising MngrError when its host is unreadable."""
    with log_span("Getting events access for agent {}", agent_ref.agent_name):
        target = try_build_events_target_for_agent(
            mngr_ctx=mngr_ctx,
            agent_id=agent_ref.agent_id,
            agent_name=str(agent_ref.agent_name),
            host_id=host_ref.host_id,
            provider_name=host_ref.provider_name,
        )
    if target is None:
        raise MngrError(
            f"Provider '{host_ref.provider_name}' does not support volumes and the host is not online. "
            "Cannot read events for this agent."
        )
    return target


def _resolve_host_events_target(address: HostAddress, mngr_ctx: MngrContext) -> EventsTarget:
    # Narrow discovery to the pinned provider when the address has one, so a
    # `@HOST.PROVIDER` target skips unrelated providers (the agent path gets
    # the same treatment via discover_by_address).
    provider_names: tuple[str, ...] | None = (str(address.provider),) if address.provider is not None else None
    outcome = discover_hosts_and_agents(
        mngr_ctx,
        provider_names=provider_names,
        agent_identifiers=None,
        include_destroyed=False,
        reset_caches=False,
    )
    host_agents_by_host = outcome.agents_by_host
    all_hosts = list(host_agents_by_host.keys())
    host_ref = filter_one_host(address, all_hosts)

    with log_span("Getting events access for host {}", host_ref.host_name):
        provider = get_provider_instance(host_ref.provider_name, mngr_ctx)

        host_events_subpath = Path("events")
        host, events_path = _try_get_readable_host_for_events(provider, host_ref.host_id, host_events_subpath)

        if host is None:
            raise MngrError(
                f"Provider '{host_ref.provider_name}' does not support volumes and the host is not online. "
                "Cannot read events for this host."
            )

    return EventsTarget(
        host=host,
        events_path=events_path,
        display_name=f"host '{host_ref.host_name}'",
        provider=provider,
        host_id=host_ref.host_id,
        events_subpath=host_events_subpath,
    )


def _try_get_readable_host_for_events(
    provider: BaseProviderInstance,
    host_id: HostId,
    events_subpath: Path,
) -> tuple[HostFileReadInterface | None, Path | None]:
    """Resolve a readable host and the absolute events path under its ``host_dir``.

    Prefers a live online host (so follow-mode can tail locally and remote
    reads use SSH). When the host is not online but its persisted volume is
    reachable, returns a readable offline host so historical events can still
    be read from the volume. Returns ``(None, None)`` when neither is available.

    Delegates the online-or-volume-backed-offline resolution rule to
    :func:`try_resolve_readable_host`; here we only compute the absolute events
    path under the resolved host's ``host_dir``.
    """
    host_interface = try_resolve_readable_host(provider, host_id)
    if host_interface is None:
        return None, None

    # Every readable host resolved here is also a HostInterface (an online host
    # or a volume-backed offline host), so it exposes a real host_dir under which
    # the events path lives.
    if not isinstance(host_interface, HostInterface):
        raise MngrError(f"Resolved readable host for {host_id} does not expose a host_dir")
    events_path = host_interface.host_dir / str(events_subpath)
    return host_interface, events_path


def read_event_content(target: EventsTarget, event_file_name: str) -> str:
    """Read the full content of an event file, relative to the events directory.

    Reads through :class:`HostFileReadInterface`, whose ``read_file`` is
    byte-exact (local reads bytes directly, remote uses SFTP), so the file's
    exact bytes -- including its trailing-newline state -- are preserved.
    """
    if target.host is None or target.events_path is None:
        raise MngrError(f"Cannot read event file for {target.display_name}: no readable host available")

    file_path = target.events_path / event_file_name
    with log_span("Reading event file '{}' for {}", event_file_name, target.display_name):
        try:
            content_bytes = target.host.read_file(file_path)
        except (FileNotFoundError, OSError) as e:
            raise MngrError(f"Failed to read event file '{event_file_name}': {e}") from e
        return content_bytes.decode("utf-8", errors="replace")


def read_event_tail_from_offset(
    target: EventsTarget, event_file_name: str, start_byte: int, max_byte_count: int | None = None
) -> FileTailRead:
    """Read an event file's bytes from ``start_byte`` to EOF (at most ``max_byte_count``), with the size the same call saw."""
    if target.host is None or target.events_path is None:
        raise MngrError(f"Cannot read event file for {target.display_name}: no readable host available")

    file_path = target.events_path / event_file_name
    try:
        return target.host.read_file_tail_from_offset(file_path, start_byte, max_byte_count)
    except (FileNotFoundError, OSError) as e:
        raise MngrError(f"Failed to read event file '{event_file_name}': {e}") from e


@pure
def filter_sources_by_name(
    sources: list[EventSourceInfo],
    source_filters: Sequence[str],
) -> list[EventSourceInfo]:
    """Filter event sources to only those matching the given source names.

    If source_filters is empty, returns all sources unchanged.
    """
    if not source_filters:
        return sources
    allowed = set(source_filters)
    return [s for s in sources if s.source_path in allowed]


@pure
def _record_from_event_data(data: Mapping[str, Any], stripped_line: str, source_hint: str) -> EventRecord:
    """Build an EventRecord from already-parsed JSON data, applying source-hint correction.

    The input is a Mapping rather than a dict so the type system enforces that
    this function never mutates caller-owned state: the returned EventRecord's
    `data` field is always a fresh dict.

    Raises ``MalformedJsonlLineError`` when the event JSON is missing required
    envelope fields. Whichever process is producing the bad event needs to be
    fixed -- silently dropping it would just hide the underlying problem.
    """
    timestamp = data.get("timestamp", "")
    if not timestamp:
        raise MalformedJsonlLineError(f"Missing required 'timestamp' field in event JSON: {stripped_line[:200]!r}")

    event_id = data.get("event_id", "")
    if not event_id:
        # Generate deterministic fallback from line content
        event_id = "hash-" + hashlib.sha256(stripped_line.encode()).hexdigest()[:24]

    # The source_hint (derived from the file path) is always authoritative.
    # If the event JSON contains a different source, we correct it and record
    # the mismatch so a warning can be emitted downstream.
    event_source = data.get("source", "")
    original_source: str | None = None
    if event_source and event_source != source_hint:
        original_source = event_source
        logger.trace(
            "Correcting event source from '{}' to '{}' for event {}",
            event_source,
            source_hint,
            event_id,
        )

    corrected_data = {**data, "source": source_hint}
    # Re-serialize raw_line only when the JSON had a wrong source field;
    # backfilling a missing source doesn't require re-serializing because the
    # original line is still a faithful representation of the event.
    if original_source is not None:
        corrected_raw_line = json.dumps(corrected_data, separators=(",", ":"))
    else:
        corrected_raw_line = stripped_line

    return EventRecord(
        raw_line=corrected_raw_line,
        timestamp=timestamp,
        event_id=event_id,
        source=source_hint,
        data=corrected_data,
        original_source=original_source,
    )


@pure
def parse_event_line(line: str, source_hint: str) -> EventRecord:
    """Parse a single JSONL line into an EventRecord.

    Raises ``json.JSONDecodeError`` on malformed JSON and
    ``MalformedJsonlLineError`` when the line is valid JSON but is not a JSON
    object or is missing required envelope fields. Garbage input is treated as
    a real failure, not a soft skip: callers reading a multi-line stream where
    end-of-file partial writes are expected should use ``MalformedJsonLineWarner``
    instead of calling this directly.
    """
    stripped = line.strip()
    data = json.loads(stripped)
    if not isinstance(data, dict):
        raise MalformedJsonlLineError(
            f"Expected JSON object on event line but got {type(data).__name__}: {stripped[:200]!r}"
        )
    return _record_from_event_data(data, stripped, source_hint)


def _parse_stream_line(warner: MalformedJsonLineWarner, line: str, source_hint: str) -> EventRecord | None:
    """Parse one line of an events.jsonl stream, or None when the line holds no event.

    Besides the blank and malformed lines the warner skips, a common-transcript
    stream opens with a header record: stream framing with no timestamp to order it by.

    A line that is valid JSON but not an event (not an object, or missing a required
    envelope field) is logged and skipped rather than raised: a follow cannot advance
    past a line that raises.
    """
    try:
        parsed = warner.parse(line)
    except MalformedJsonlLineError as e:
        logger.warning("Skipped a line that is not a valid event in source '{}': {}", source_hint, e)
        return None
    if parsed is None:
        return None
    data, stripped = parsed
    if data.get("type") == _STREAM_HEADER_RECORD_TYPE and not data.get("timestamp"):
        return None
    try:
        return _record_from_event_data(data, stripped, source_hint)
    except MalformedJsonlLineError as e:
        logger.warning("Skipped a line that is not a valid event in source '{}': {}", source_hint, e)
        return None


def _create_source_mismatch_warning(original_source: str, correct_source: str) -> EventRecord:
    """Create a warning event about an incorrect source field encountered in the stream."""
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond * 1000:09d}Z"
    warning_event_id = f"evt-{uuid4().hex}"
    message = (
        f"Event source field mismatch: event had source='{original_source}' "
        f"but was found under path '{correct_source}'. "
        f"The source has been corrected to '{correct_source}'."
    )
    data: dict[str, Any] = {
        "timestamp": timestamp,
        "type": "warn_about_incorrect_source_field",
        "event_id": warning_event_id,
        "source": "event_watcher",
        "original_source": original_source,
        "correct_source": correct_source,
        "message": message,
    }
    return EventRecord(
        raw_line=json.dumps(data, separators=(",", ":")),
        timestamp=timestamp,
        event_id=warning_event_id,
        source="event_watcher",
        data=data,
    )


def _maybe_emit_source_mismatch_warning(
    event: EventRecord,
    warned_sources: set[str],
    on_event: Callable[[EventRecord], None],
) -> None:
    """If the event had an incorrect source, emit a warning event (at most once per source)."""
    if event.original_source is not None and event.original_source not in warned_sources:
        warned_sources.add(event.original_source)
        warning = _create_source_mismatch_warning(event.original_source, event.source)
        on_event(warning)


@pure
def sort_events_by_timestamp(events: Sequence[EventRecord]) -> list[EventRecord]:
    """Sort events by their timestamp field (lexicographic on ISO 8601 works correctly)."""
    return sorted(events, key=lambda e: e.timestamp)


def _event_passes_cel_filters(
    event: EventRecord,
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
) -> bool:
    """Check whether an event passes the given CEL include/exclude filters."""
    if not cel_include_filters and not cel_exclude_filters:
        return True
    return apply_cel_filters_to_context(
        event.data,
        cel_include_filters,
        cel_exclude_filters,
        error_context_description=f"event {event.event_id}",
    )


@pure
def _sort_rotated_files_oldest_first(filenames: Sequence[str]) -> list[str]:
    """Sort rotated file names so oldest (lowest timestamp) comes first.

    Input: ['events.jsonl.20260415130000000000', 'events.jsonl.20260415120000000000']
    Output: ['events.jsonl.20260415120000000000', 'events.jsonl.20260415130000000000']
    """
    timestamped: list[tuple[str, str]] = []
    for name in filenames:
        match = ROTATED_JSONL_PATTERN.match(name)
        if match:
            timestamped.append((match.group(1), name))
    timestamped.sort(key=lambda pair: pair[0])
    return [name for _, name in timestamped]


COMMON_TRANSCRIPT_SOURCE_SUFFIX: Final[str] = "common_transcript"


def find_common_transcript_source(target: EventsTarget) -> EventSourceInfo:
    """Find the event source ending with 'common_transcript'.

    Discovers all event sources for the target and returns the one whose
    source_path ends with 'common_transcript' (e.g. 'claude/common_transcript'),
    so callers do not need to know the agent type prefix. Raises MngrError when
    there is no such source, or more than one.
    """
    sources = discover_event_sources(target)
    matching_sources = [
        s
        for s in sources
        if (
            (
                s.source_path == COMMON_TRANSCRIPT_SOURCE_SUFFIX
                or s.source_path.endswith(f"/{COMMON_TRANSCRIPT_SOURCE_SUFFIX}")
            )
            and not s.source_path.startswith("logs/")
        )
    ]
    if len(matching_sources) == 0:
        raise MngrError(
            f"No common transcript found for {target.display_name}. "
            "The agent may not have produced any transcript events yet."
        )
    if len(matching_sources) > 1:
        source_paths = ", ".join(s.source_path for s in matching_sources)
        raise MngrError(
            f"Multiple common transcript sources found for {target.display_name}: {source_paths}. "
            "This is unexpected -- please report this as a bug."
        )
    return matching_sources[0]


def read_common_transcript_content(target: EventsTarget) -> tuple[str, str]:
    """Read the target's whole common-transcript stream, rotated segments included.

    Returns ``(event_file_name, content)`` where ``event_file_name`` is the
    path of the stream relative to the events directory (e.g.
    ``claude/common_transcript/events.jsonl``), suitable for use as a
    human-readable source description. Rotation splits one conversation across
    files, so the segments are read oldest first and the current file last:
    reading only the current file would render the tail of a conversation as
    though it were the whole of it. Raises :class:`MngrError` when the source
    cannot be found or read.
    """
    source = find_common_transcript_source(target)
    event_file_name = f"{source.source_path}/{_EVENTS_JSONL_FILENAME}"
    segment_names = list(source.rotated_files)
    if source.is_current_file_present:
        segment_names.append(_EVENTS_JSONL_FILENAME)
    segments = []
    for segment_name in segment_names:
        try:
            segment = read_event_content(target, f"{source.source_path}/{segment_name}")
        except (MngrError, OSError) as e:
            raise MngrError(f"Failed to read transcript for {target.display_name}: {e}") from e
        # A segment whose last line was written without its newline would
        # otherwise be glued onto the next segment's first line.
        if segment and not segment.endswith("\n"):
            segment += "\n"
        segments.append(segment)
    return event_file_name, "".join(segments)


def discover_event_sources(target: EventsTarget) -> list[EventSourceInfo]:
    """Find all event sources (subdirectories containing events.jsonl files).

    Lists the events directory recursively through the host's
    :class:`HostFileReadInterface`, filters for ``events.jsonl`` and its
    rotated variants (``events.jsonl.<timestamp>``), and groups the matches by
    their directory relative to ``events_path``.
    """
    host, events_path = _get_readable_host_and_events_path(target)
    with log_span("Discovering event sources for {}", target.display_name):
        entries = host.list_directory(events_path, recursive=True)
        return _build_event_sources_from_listing(entries, events_path)


def _get_readable_host_and_events_path(target: EventsTarget) -> tuple[HostFileReadInterface, Path]:
    if target.host is None or target.events_path is None:
        raise MngrError(f"Cannot discover event sources for {target.display_name}: no readable host available")
    return target.host, target.events_path


@pure
def _is_spelled_as_a_source_path(name: str) -> bool:
    """Whether ``name`` is spelled the way discovery reports source paths, so a source can match it exactly.

    Source paths are normalized and relative to the events directory, with the
    root source as the empty string, so names like 'services/', './services',
    '.', '../outside' or an absolute path can never match one.
    """
    if name == "":
        return True
    path = PurePosixPath(name)
    return str(path) == name and name != "." and not path.is_absolute() and ".." not in path.parts


def _discover_filtered_event_sources(target: EventsTarget, source_filters: Sequence[str]) -> list[EventSourceInfo]:
    """Find the event sources named in ``source_filters``, or every source when none is named.

    A named source is found by listing only its own directory instead of walking
    the whole events tree: on a remote host every directory listed costs network
    round trips (SFTP, or volume API calls for a stopped host).
    """
    if not source_filters:
        return discover_event_sources(target)
    host, events_path = _get_readable_host_and_events_path(target)
    listed_dirs = sorted({events_path / name for name in source_filters if _is_spelled_as_a_source_path(name)})
    # Trace, not debug: the follow rescans this often while a named source has yet to appear.
    with trace_span(
        "Discovering event sources in [{}] for {}", ", ".join(str(d) for d in listed_dirs), target.display_name
    ):
        # A Modal volume lists a file path as that file, so naming 'services/events.jsonl' lists a
        # file that also belongs to 'services': keep each entry once, and only the exact names.
        entry_by_path = {entry.path: entry for source_dir in listed_dirs for entry in host.list_directory(source_dir)}
        return filter_sources_by_name(
            _build_event_sources_from_listing(list(entry_by_path.values()), events_path), source_filters
        )


@pure
def _build_event_sources_from_grouped_files(
    files_by_dir: dict[str, list[str]],
) -> list[EventSourceInfo]:
    """Build EventSourceInfo objects from files grouped by directory."""
    sources: list[EventSourceInfo] = []
    for dir_path, filenames in sorted(files_by_dir.items()):
        rotated = [f for f in filenames if ROTATED_JSONL_PATTERN.match(f)]
        is_current_present = _EVENTS_JSONL_FILENAME in filenames
        sources.append(
            EventSourceInfo(
                source_path=dir_path,
                rotated_files=tuple(_sort_rotated_files_oldest_first(rotated)),
                is_current_file_present=is_current_present,
            )
        )
    return sources


def _build_event_sources_from_listing(
    entries: Sequence[VolumeFile],
    events_path: Path,
) -> list[EventSourceInfo]:
    """Group directory listing entries into EventSourceInfo objects.

    Keeps only regular files named ``events.jsonl`` or a rotated variant, and
    groups them by their parent directory relative to ``events_path`` (the
    root events file lives under the empty source path).
    """
    files_by_dir: dict[str, list[str]] = {}
    for entry in entries:
        if entry.file_type != FileType.FILE:
            continue
        absolute = Path(entry.path)
        file_part = absolute.name
        if file_part != _EVENTS_JSONL_FILENAME and not ROTATED_JSONL_PATTERN.match(file_part):
            continue
        try:
            relative_dir = absolute.parent.relative_to(events_path)
        except ValueError:
            continue
        dir_part = "" if str(relative_dir) == "." else str(relative_dir)
        files_by_dir.setdefault(dir_part, []).append(file_part)

    return _build_event_sources_from_grouped_files(files_by_dir)


def _probe_event_file_size(target: EventsTarget, relative_file_path: str) -> int | None:
    """The current size of an event file, or None when it cannot be read."""
    try:
        return read_event_tail_from_offset(target, relative_file_path, 0, max_byte_count=0).file_size
    except (MngrError, OSError) as e:
        logger.trace("Failed to read event file '{}': {}", relative_file_path, e)
        return None


def _iter_events_from_file(
    target: EventsTarget,
    # Path to the file relative to the events directory (e.g. "messages/events.jsonl")
    relative_file_path: str,
    source_hint: str,
    # Where to stop: the file's size when the caller sized it, so lines appended
    # since are left for the follow tail that starts there. None stops at the size
    # the first read reports, so a file nothing tails needs no separate sizing read.
    end_byte: int | None,
) -> Iterator[EventRecord]:
    """Parse the events in a file's first ``end_byte`` bytes, reading it a bounded chunk at a time.

    Only one chunk and the parsed lines of that chunk are held at once, however large
    the file. A host without a ranged read returns the rest of the file in one piece,
    which is held whole, but is still parsed a chunk at a time. The final line is
    parsed even without its newline: these are whole-file historical reads, where the
    last line is expected to be complete (partial writes during *streaming* are
    guarded by the follow tail instead). A read that fails part way, or before any of
    a file the caller sized, ends the history at the last complete line read, with a
    warning.
    """
    warner = MalformedJsonLineWarner(source_description=f"event file '{relative_file_path}'")
    is_sized_by_caller = end_byte is not None
    offset = 0
    pending = b""
    with log_span("Reading event file '{}' for {}", relative_file_path, target.display_name):
        while end_byte is None or offset < end_byte:
            max_byte_count = (
                _EVENT_FILE_READ_CHUNK_BYTES
                if end_byte is None
                else min(_EVENT_FILE_READ_CHUNK_BYTES, end_byte - offset)
            )
            try:
                chunk = read_event_tail_from_offset(target, relative_file_path, offset, max_byte_count)
            except (MngrError, OSError) as e:
                if offset == 0 and not is_sized_by_caller:
                    logger.trace("Failed to read event file '{}': {}", relative_file_path, e)
                else:
                    # The follow tail starts where the read was meant to stop, so the
                    # events in between are not shown at all.
                    logger.warning(
                        "Stopped reading event file '{}' at byte {} of {}; its later history is not shown: {}",
                        relative_file_path,
                        offset,
                        end_byte,
                        e,
                    )
                return
            if end_byte is None:
                end_byte = chunk.file_size
            # A host without a ranged read hands back the rest of the file at once,
            # which may run past where this read stops.
            content = chunk.content[: end_byte - offset]
            # A file that shrank under the read was rotated or truncated.
            if not content:
                break
            offset += len(content)
            for piece_start in range(0, len(content), _EVENT_FILE_READ_CHUNK_BYTES):
                unparsed = pending + content[piece_start : piece_start + _EVENT_FILE_READ_CHUNK_BYTES]
                lines, consumed = split_complete_lines_from_bytes(unparsed)
                pending = unparsed[consumed:]
                for line in lines:
                    record = _parse_stream_line(warner, line, source_hint)
                    if record is not None:
                        yield record
        if pending:
            record = _parse_stream_line(warner, pending.decode("utf-8", errors="replace"), source_hint)
            if record is not None:
                yield record


def _discover_and_register_sources(
    target: EventsTarget,
    state: _AllEventsStreamState,
    source_filters: Sequence[str],
) -> list[EventSourceInfo]:
    """Discover the target's event sources, keeping the requested ones, and record them as known."""
    sources = _discover_filtered_event_sources(target, source_filters)
    for source in sources:
        state.known_source_paths.add(source.source_path)
        state.known_rotated_files[source.source_path] = set(source.rotated_files)
    return sources


def _size_current_event_files(target: EventsTarget, sources: Sequence[EventSourceInfo]) -> dict[str, int]:
    """Each source's current events.jsonl size: where its history read stops and its follow tail starts."""
    end_byte_by_source: dict[str, int] = {}
    for source in sources:
        size = (
            _probe_event_file_size(target, _relative_event_file_path(source.source_path, _EVENTS_JSONL_FILENAME))
            if source.is_current_file_present
            else None
        )
        end_byte_by_source[source.source_path] = 0 if size is None else size
    return end_byte_by_source


@pure
def _relative_event_file_path(source_path: str, file_name: str) -> str:
    return f"{source_path}/{file_name}" if source_path else file_name


def _iter_source_history(
    target: EventsTarget, source: EventSourceInfo, current_end_byte: int
) -> Iterator[EventRecord]:
    """One source's historical events in file order: its rotated files oldest first, then its current file."""
    for rotated_file in source.rotated_files:
        yield from _iter_events_from_file(
            target, _relative_event_file_path(source.source_path, rotated_file), source.source_path, None
        )
    if source.is_current_file_present:
        yield from _iter_events_from_file(
            target,
            _relative_event_file_path(source.source_path, _EVENTS_JSONL_FILENAME),
            source.source_path,
            current_end_byte,
        )


def _iter_streamed_history(
    target: EventsTarget,
    state: _AllEventsStreamState,
    sources: Sequence[EventSourceInfo],
    current_end_byte_by_source: Mapping[str, int],
    source_filters: Sequence[str],
) -> Iterator[EventRecord]:
    """Every historical event, merged across sources by timestamp, then any file rotated while they were read.

    Each source is read in file order, which for an append-only log is time order,
    so merging the sources holds one pending event per source rather than the history.
    """
    yield from heapq.merge(
        *(
            _iter_source_history(target, source, current_end_byte_by_source.get(source.source_path, 0))
            for source in sources
        ),
        key=lambda event: event.timestamp,
    )
    with log_span("Checking for newly rotated files"):
        yield from _check_for_new_archived_events(target, state, source_filters)


@pure
def _latest_by_fold_key(event: EventRecord, latest_by_field_by_source: Mapping[str, str]) -> tuple[str, str] | None:
    """The key an event is folded under, or None when it is not folded (its source has no rule, or it lacks the field)."""
    field = latest_by_field_by_source.get(event.source)
    if field is None or field not in event.data:
        return None
    return event.source, json.dumps(event.data[field], sort_keys=True)


def _emit_history(
    history: Iterator[EventRecord],
    state: _AllEventsStreamState,
    on_event: Callable[[EventRecord], None],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    head_count: int | None,
    tail_count: int | None,
) -> None:
    """Emit the history as it is read, holding only the folded events and a ``--tail`` window.

    Events a ``--latest-by`` rule folds are emitted last, in timestamp order, one per
    value of the rule's field: the newest, so a re-read of an older file cannot bring
    back a superseded event. Every other event is emitted as it is read.
    """
    fold = _LatestByFold(field_by_source=state.latest_by_field_by_source)
    tail_window: deque[EventRecord] = deque(maxlen=tail_count)
    offered_count = 0
    for event in history:
        if not _event_passes_cel_filters(event, cel_include_filters, cel_exclude_filters):
            continue
        if fold.offer(event):
            pass
        elif tail_count is not None:
            tail_window.append(event)
        elif head_count is not None and offered_count >= head_count:
            break
        else:
            offered_count += 1
            _emit_event_once(event, state, on_event)
    for event in tail_window:
        _emit_event_once(event, state, on_event)
    fold.record_dropped_into(state)
    for event in fold.kept_events():
        _emit_event_once(event, state, on_event)


def _start_tail_threads_for_sources(
    target_holder: list[EventsTarget],
    sources: Sequence[EventSourceInfo],
    initial_byte_offsets: dict[str, int],
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
    online_event: threading.Event,
    read_failure_event: threading.Event,
    offset_dir_path: Path,
    watch_group: DirectoryWatchGroup,
) -> list[threading.Thread]:
    """Start one persistent tail thread per current events.jsonl file.

    The threads are started unconditionally (even while offline): each gates its
    own I/O on ``online_event`` and does nothing while the target is offline, so
    a stopped agent costs no reads without any thread teardown/restart churn.
    """
    threads: list[threading.Thread] = []
    for source in sources:
        if source.is_current_file_present:
            thread = _start_tail_thread(
                target_holder=target_holder,
                source_path=source.source_path,
                event_queue=event_queue,
                cel_include_filters=cel_include_filters,
                cel_exclude_filters=cel_exclude_filters,
                stop_event=stop_event,
                online_event=online_event,
                read_failure_event=read_failure_event,
                offset_dir_path=offset_dir_path,
                initial_byte_offset=initial_byte_offsets.get(source.source_path, 0),
                watch_group=watch_group,
            )
            threads.append(thread)
    return threads


def _emit_event_once(
    event: EventRecord, state: _AllEventsStreamState, on_event: Callable[[EventRecord], None]
) -> None:
    """Emit an event unless one with its id already went out, or a ``--latest-by`` rule has already passed it by.

    A folded event is checked against its value's newest event alone, which keeps a
    follow tail that re-reads a folded source from its start (after a rotation or a
    switch of reader) from replaying the history the fold dropped: an event older than
    the newest one seen for its value is superseded, and one at the same time is only
    new if it was not among the events seen at that time. That check also drops a
    re-read of an emitted event, so a folded event's id is not kept, and a long follow
    of a folded source holds one entry per value rather than one per event.
    """
    fold_key = _latest_by_fold_key(event, state.latest_by_field_by_source)
    if fold_key is None:
        if event.event_id in state.emitted_event_ids:
            return
        state.emitted_event_ids.add(event.event_id)
    else:
        newest = state.newest_by_fold_key.get(fold_key)
        if newest is not None and (
            event.timestamp < newest.timestamp
            or (event.timestamp == newest.timestamp and event.event_id in newest.seen_event_ids)
        ):
            return
        state.newest_by_fold_key[fold_key] = _with_event_seen(newest, event.timestamp, frozenset({event.event_id}))
    _maybe_emit_source_mismatch_warning(event, state.warned_incorrect_sources, on_event)
    on_event(event)


def stream_all_events(
    target: EventsTarget,
    on_event: Callable[[EventRecord], None],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    tail_count: int | None,
    head_count: int | None,
    is_follow: bool,
    source_filters: Sequence[str] = (),
    # Per source, the field whose latest value is all the history needs to show:
    # only the newest historical event per value of that field is emitted.
    latest_by_field_by_source: Mapping[str, str] | None = None,
) -> None:
    """Stream all events from all sources.

    The history is emitted as it is read, merged across sources by timestamp, so
    memory does not grow with its size (beyond the ids of the emitted events that no
    ``--latest-by`` rule folds, kept to drop duplicates).
    """
    latest_by_rules = dict(latest_by_field_by_source or {})
    if latest_by_rules and (head_count is not None or tail_count is not None):
        raise MngrError("Folding history to the latest event per field cannot be combined with --head or --tail")
    state = _AllEventsStreamState(
        is_online=isinstance(target.host, OnlineHostInterface),
        last_source_scan_time=time.monotonic(),
        latest_by_field_by_source=latest_by_rules,
    )
    stop_event = threading.Event()
    # Gates per-source tail I/O: set while online, cleared while offline. The
    # tail threads stay alive across transitions and simply park (no reads)
    # while it is clear, so a stopped agent costs nothing without thread churn.
    online_event = threading.Event()
    if state.is_online:
        online_event.set()
    # Set by a tail thread whose reads keep failing, so the consume loop re-resolves the host
    # handle ahead of its regular probe (see _handle_online_offline_transition).
    read_failure_event = threading.Event()
    # Shared, swappable handle to the current target. The consume loop swaps
    # target_holder[0] on an online/offline transition; the tail threads read
    # it each poll, so they follow the new target without being recreated.
    target_holder: list[EventsTarget] = [target]
    event_queue: queue.Queue[EventRecord | _TailSourceFailure] = queue.Queue()
    tail_threads: list[threading.Thread] = []
    offset_dir: tempfile.TemporaryDirectory[str] | None = None
    # Wakes local tail threads on directory changes so their poll interval only
    # covers missed filesystem events rather than delivery latency.
    watch_group = DirectoryWatchGroup()

    try:
        sources = _discover_and_register_sources(target, state, source_filters)
        initial_byte_offsets = _size_current_event_files(target, sources)

        # Start one persistent tail thread per source for follow mode. They are
        # started even while offline -- each gates its own I/O on online_event,
        # so an offline target drives no reads, and coming back online just sets
        # the gate (no teardown/restart).
        if is_follow:
            offset_dir = tempfile.TemporaryDirectory(prefix="mngr-events-offsets-")
            tail_threads = _start_tail_threads_for_sources(
                target_holder,
                sources,
                initial_byte_offsets,
                event_queue,
                cel_include_filters,
                cel_exclude_filters,
                stop_event,
                online_event,
                read_failure_event,
                Path(offset_dir.name),
                watch_group,
            )

        _emit_history(
            _iter_streamed_history(target, state, sources, initial_byte_offsets, source_filters),
            state,
            on_event,
            cel_include_filters,
            cel_exclude_filters,
            head_count,
            tail_count,
        )

        if head_count is not None or not is_follow:
            return

        # Follow mode: consume events from queue
        state.source_expected_since = time.monotonic()
        _consume_event_queue(
            target_holder=target_holder,
            state=state,
            event_queue=event_queue,
            on_event=on_event,
            cel_include_filters=cel_include_filters,
            cel_exclude_filters=cel_exclude_filters,
            stop_event=stop_event,
            online_event=online_event,
            read_failure_event=read_failure_event,
            tail_threads=tail_threads,
            offset_dir_path=Path(offset_dir.name) if offset_dir is not None else None,
            source_filters=source_filters,
            watch_group=watch_group,
        )

    finally:
        stop_event.set()
        # Wake any thread parked on the offline gate or on a directory-watch
        # wake event so it observes the stop and exits promptly rather than
        # after a full poll interval.
        online_event.set()
        watch_group.wake_all()
        for thread in tail_threads:
            thread.join(timeout=5.0)
        watch_group.stop()
        if offset_dir is not None:
            offset_dir.cleanup()


def _check_for_new_archived_events(
    target: EventsTarget,
    state: _AllEventsStreamState,
    source_filters: Sequence[str] = (),
) -> Iterator[EventRecord]:
    """Re-scan for rotated files that appeared since the initial scan.

    This handles the case where rotation happens while we are reading
    directories and starting tail threads. Any newly rotated files
    are read a chunk at a time and their events yielded, unfiltered:
    the caller applies the CEL filters.
    """
    try:
        current_sources = _discover_filtered_event_sources(target, source_filters)
    except (MngrError, OSError) as e:
        logger.trace("Failed to re-scan for rotated files: {}", e)
        return

    for source in current_sources:
        known_rotated = state.known_rotated_files.get(source.source_path, set())
        for rotated_file in source.rotated_files:
            if rotated_file not in known_rotated:
                logger.debug("Found new rotated file during rotation guard: {}/{}", source.source_path, rotated_file)
                yield from _iter_events_from_file(
                    target,
                    _relative_event_file_path(source.source_path, rotated_file),
                    source.source_path,
                    None,
                )
                # Record that we've now read this rotated file
                if source.source_path not in state.known_rotated_files:
                    state.known_rotated_files[source.source_path] = set()
                state.known_rotated_files[source.source_path].add(rotated_file)


def _resolve_read_plan(target: EventsTarget, source_path: str) -> tuple[bool, Path] | None:
    """Return ``(is_local, events_file_path)`` for reading ``source_path`` from ``target`` now.

    ``is_local`` selects the read mechanism: pygtail incremental tailing of a
    local online host's file, versus offset-read polling (an SSH-remote online
    host, or a volume-backed offline host). ``events_file_path`` is the absolute
    path to the source's ``events.jsonl`` and also serves as the switch-detection
    key -- a change in either the mechanism or the path means the tail thread
    must re-initialize its reader. Returns ``None`` when the target exposes no
    readable events path.
    """
    if target.events_path is None:
        return None
    is_local = isinstance(target.host, OnlineHostInterface) and target.host.is_local
    return is_local, target.events_path / source_path / _EVENTS_JSONL_FILENAME


def _start_tail_thread(
    target_holder: list[EventsTarget],
    source_path: str,
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
    online_event: threading.Event,
    read_failure_event: threading.Event,
    offset_dir_path: Path,
    initial_byte_offset: int,
    watch_group: DirectoryWatchGroup,
) -> ObservableThread:
    """Start a persistent daemon thread that tails one source into the queue.

    The thread lives for the whole follow session: it reads the current target
    from ``target_holder`` each poll and gates its I/O on ``online_event``, so a
    target going offline/online needs only a flag flip, never a thread restart.

    If the thread dies it puts a ``_TailSourceFailure`` on the queue, and the
    follow loop ends the follow with it: a follow that kept running without
    this source's reader would look healthy while delivering nothing from it.
    """
    plan = _resolve_read_plan(target_holder[0], source_path)
    if plan is not None and plan[0]:
        # Local initial plan: pre-write the pygtail offset so the first read
        # resumes exactly where the historical read left off (no gap, no
        # needless re-read). On a later mechanism/path switch the thread itself
        # resets to the start and relies on dedup.
        _write_pygtail_offset_file(plan[1], source_path, offset_dir_path, initial_byte_offset)
    thread = ObservableThread(
        target=_tail_source_thread,
        args=(
            source_path,
            target_holder,
            event_queue,
            cel_include_filters,
            cel_exclude_filters,
            stop_event,
            online_event,
            read_failure_event,
            offset_dir_path,
            initial_byte_offset,
            watch_group,
        ),
        name=f"events-tail-{source_path}",
        on_failure=lambda error: event_queue.put(_TailSourceFailure(source_path=source_path, error=error)),
        # The follow loop raises the failure itself, so the shutdown join must not raise it again.
        suppressed_exceptions=(Exception,),
    )
    thread.start()
    return thread


def _pygtail_offset_file_path(source_path: str, offset_dir_path: Path) -> str:
    """Return the path to the pygtail offset file for a given source."""
    offset_file_name = source_path.replace("/", "_") if source_path else "root"
    return str(offset_dir_path / f"{offset_file_name}.offset")


def _write_pygtail_offset_file(
    events_file_path: Path,
    source_path: str,
    offset_dir_path: Path,
    byte_offset: int,
) -> None:
    """Pre-write a pygtail offset file so tailing starts from the given byte position.

    Pygtail's offset file format is: inode\\noffset\\n
    This ensures no gap between the historical read (Phase 1) and the tail (Phase 2).
    """
    offset_file = _pygtail_offset_file_path(source_path, offset_dir_path)
    try:
        inode = events_file_path.stat().st_ino
        Path(offset_file).write_text(f"{inode}\n{byte_offset}\n")
    except OSError as e:
        logger.trace("Failed to pre-write pygtail offset file for '{}': {}", source_path, e)


def _read_local_source_once(
    events_file_path: Path,
    source_path: str,
    offset_dir_path: Path,
    warner: MalformedJsonLineWarner,
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
) -> None:
    """Read any new lines from a local events.jsonl via pygtail and enqueue them.

    Pygtail reads from the offset file on construction, so each call picks up
    where the previous one left off (the offset file is pre-written before the
    first call, and reset on a mechanism/path switch).
    """
    offset_file = _pygtail_offset_file_path(source_path, offset_dir_path)
    tail = Pygtail(
        str(events_file_path),
        offset_file=offset_file,
        save_on_end=True,
        read_from_end=False,
        full_lines=True,
        copytruncate=True,
        # Rotated files are named events.jsonl.<timestamp>. Pygtail's built-in
        # patterns only check for .1 and dateext with '-', so we add a custom
        # glob so it can find the rotated file and read any events written
        # between our last read and the rotation.
        log_patterns=["%s.[0-9]*"],
    )
    for line in tail:
        if stop_event.is_set():
            break
        record = _parse_stream_line(warner, line, source_path)
        if record is None or not _event_passes_cel_filters(record, cel_include_filters, cel_exclude_filters):
            continue
        event_queue.put(record)


def _read_remote_source_once(
    target: EventsTarget,
    source_path: str,
    byte_offset: int,
    warner: MalformedJsonLineWarner,
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
) -> int:
    """Poll a source by offset reads, enqueue new lines, and return the new byte offset.

    Each read is a stat + capped ranged read in one host call. Used for any non-local
    target (SSH-remote online host, or a volume-backed offline host). Only the bytes
    past ``byte_offset`` are transferred; the size seen by the same call detects
    rotation (size below the offset), which re-reads from the start with event-id
    dedup as the backstop. May raise ``MngrError``/``OSError`` from a read; the
    caller handles that and retries on the next poll from the offset it passed in,
    with event-id dedup dropping anything the failed poll already enqueued.
    """
    relative_file_path = _relative_event_file_path(source_path, _EVENTS_JSONL_FILENAME)
    tail = read_event_tail_from_offset(target, relative_file_path, byte_offset, _EVENT_FILE_READ_CHUNK_BYTES)

    if tail.file_size < byte_offset:
        # File was rotated -- re-read from beginning, dedup via event_ids.
        # Drop any malformed line still buffered in the warner: it came from
        # the now-rotated file's tail, so treating it as mid-file corruption
        # in the new file would be misleading.
        logger.debug("Remote event file for source '{}' was rotated", source_path)
        byte_offset = 0
        warner.reset()
        tail = read_event_tail_from_offset(target, relative_file_path, byte_offset, _EVENT_FILE_READ_CHUNK_BYTES)

    # Reads are capped so a large backlog (a re-read from the start) is held a piece at
    # a time; the poll keeps reading until a read reaches the size it saw.
    read_start_byte = byte_offset
    while tail.content:
        # Split on the raw bytes, since ``byte_offset`` counts them. Any trailing partial
        # line stays in the file for the next poll, so a mid-flush write is not split.
        lines, bytes_consumed = split_complete_lines_from_bytes(tail.content)
        for line in lines:
            record = _parse_stream_line(warner, line, source_path)
            if record is None or not _event_passes_cel_filters(record, cel_include_filters, cel_exclude_filters):
                continue
            event_queue.put(record)
        byte_offset += bytes_consumed
        if read_start_byte + len(tail.content) >= tail.file_size:
            break
        # A piece holding no complete line is part of one longer line, so the next read
        # asks for more rather than stalling on it.
        max_byte_count = _EVENT_FILE_READ_CHUNK_BYTES if bytes_consumed else 2 * len(tail.content)
        read_start_byte = byte_offset
        tail = read_event_tail_from_offset(target, relative_file_path, byte_offset, max_byte_count)

    return byte_offset


def _tail_source_thread(
    source_path: str,
    target_holder: list[EventsTarget],
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
    online_event: threading.Event,
    read_failure_event: threading.Event,
    offset_dir_path: Path,
    initial_byte_offset: int,
    watch_group: DirectoryWatchGroup,
) -> None:
    """Persistent per-source tail thread for the whole follow session.

    Does no I/O while offline (``online_event`` clear): a stopped agent's files
    cannot change, so polling them would just burn reads (one ``docker exec``
    each for the Docker provider). On each online poll it reads from the current
    target (``target_holder[0]``), which the consume loop swaps on a transition.
    When the target's read mechanism or path changes, the thread re-initializes
    its reader and re-reads from the start; the consume loop's dedup
    (``_emit_event_once``) suppresses anything already emitted or passed by, so
    the re-read never double-emits.

    Pacing: a local source directory is watched via ``watch_group``, so the
    thread sleeps until something in the directory changes and its fallback
    interval only covers missed filesystem events. Remote sources (and local
    ones whose watch could not be established) keep the short poll, which is
    their delivery latency. Setting ``stop_event`` wakes and stops the loop
    immediately in every branch (a parked forwarder thread bridges it to the
    wake event, as in the discovery tail).

    A read that keeps failing is reported through ``read_failure_event`` rather
    than retried in silence: the handle this thread reads through can go dead
    while the host stays online (a Docker restart re-maps the SSH port), and only
    the consume loop can swap in a re-resolved one.
    """
    warner = MalformedJsonLineWarner(source_description=f"event source '{source_path}'")
    byte_offset = initial_byte_offset
    consecutive_read_failures = 0
    wake_event = threading.Event()
    start_event_forwarder(stop_event, wake_event, name=f"events-tail-stop-forwarder-{source_path}")
    watched_dir: Path | None = None
    # Seed the switch-detection key from the target the thread was created
    # against, so the first online poll on the initial target uses the
    # pre-written offset rather than treating it as a switch (which would reset).
    last_plan = _resolve_read_plan(target_holder[0], source_path)

    while not stop_event.is_set():
        # Pause all I/O while offline. Coming back online (and shutdown) set the
        # gate, so the timeout only bounds how late a missed set is noticed.
        if not online_event.is_set():
            online_event.wait(timeout=WATCHED_TAIL_FALLBACK_POLL_SECONDS)
            continue

        plan = _resolve_read_plan(target_holder[0], source_path)
        if plan is None:
            stop_event.wait(timeout=FOLLOW_POLL_INTERVAL_SECONDS)
            continue

        is_local, events_file_path = plan
        if plan != last_plan:
            # Mechanism/path changed (an online/offline transition). Re-read
            # from the start; dedup backstops against re-emitting old events.
            byte_offset = 0
            warner.reset()
            if is_local:
                _write_pygtail_offset_file(events_file_path, source_path, offset_dir_path, 0)
            last_plan = plan

        # Keep the directory watch bound to the current plan: watch a local
        # source's directory, drop the watch when the plan turns remote.
        desired_watch_dir = events_file_path.parent if is_local else None
        if desired_watch_dir != watched_dir:
            if watched_dir is not None:
                watch_group.unwatch(watched_dir, wake_event)
            if desired_watch_dir is not None:
                watched_dir = desired_watch_dir if watch_group.watch(desired_watch_dir, wake_event) else None
            else:
                watched_dir = None

        is_read_ok = False
        try:
            if is_local:
                _read_local_source_once(
                    events_file_path,
                    source_path,
                    offset_dir_path,
                    warner,
                    event_queue,
                    cel_include_filters,
                    cel_exclude_filters,
                    stop_event,
                )
            else:
                byte_offset = _read_remote_source_once(
                    target_holder[0],
                    source_path,
                    byte_offset,
                    warner,
                    event_queue,
                    cel_include_filters,
                    cel_exclude_filters,
                )
            is_read_ok = True
        except (MngrError, OSError, IOError) as e:
            consecutive_read_failures += 1
            if consecutive_read_failures == 1:
                logger.debug("Tail read failed for source '{}': {}", source_path, e)
            elif consecutive_read_failures == _TAIL_READ_FAILURES_BEFORE_WARNING:
                logger.warning(
                    "Tail reads for source '{}' have failed {} times in a row (last: {}); "
                    "re-resolving the host until a read succeeds",
                    source_path,
                    consecutive_read_failures,
                    e,
                )
            else:
                logger.trace("Tail read error for source '{}': {}", source_path, e)
            if consecutive_read_failures >= TAIL_READ_FAILURES_BEFORE_REPROBE:
                read_failure_event.set()
        if is_read_ok and consecutive_read_failures > 0:
            logger.debug(
                "Tail reads for source '{}' recovered after {} failure(s)", source_path, consecutive_read_failures
            )
            consecutive_read_failures = 0

        if watched_dir is not None:
            # A change landing between the clear below and the next read sets
            # the event again, so the next wait returns immediately -- no loss.
            wake_event.wait(timeout=WATCHED_TAIL_FALLBACK_POLL_SECONDS)
            wake_event.clear()
        else:
            stop_event.wait(timeout=FOLLOW_POLL_INTERVAL_SECONDS)


@pure
def _online_check_interval(is_read_failing: bool) -> float:
    """How long the consume loop waits between host probes: short while a tail cannot read."""
    return READ_FAILURE_REPROBE_INTERVAL_SECONDS if is_read_failing else ONLINE_CHECK_INTERVAL_SECONDS


@pure
def _source_scan_interval(
    source_filters: Sequence[str], known_source_paths: Set[str], seconds_since_source_expected: float
) -> float:
    """How long the consume loop waits between source scans: short while a named source is likely to appear soon.

    A caller that names a source is waiting on it, so until its directory exists the scan is that
    source's delivery latency, as the poll is for a tail. A missing source usually appears shortly
    after the follow starts, another source appears, or the target comes online, so the short
    interval holds for NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS after the latest of those.
    """
    if seconds_since_source_expected >= NAMED_SOURCE_FAST_SCAN_WINDOW_SECONDS:
        return SOURCE_SCAN_INTERVAL_SECONDS
    is_named_source_awaited = any(
        _is_spelled_as_a_source_path(name) and name not in known_source_paths for name in source_filters
    )
    return FOLLOW_POLL_INTERVAL_SECONDS if is_named_source_awaited else SOURCE_SCAN_INTERVAL_SECONDS


@pure
def _seconds_until_next_housekeeping(
    now: float,
    last_source_scan_time: float,
    last_online_check_time: float,
    is_online: bool,
    is_read_failing: bool,
    source_scan_interval: float,
) -> float:
    """How long the consume loop may block on the queue before a periodic duty is due.

    The queue get returns the moment an event arrives, so this bounds only the
    housekeeping cadence -- the new-source rescan (online targets only) and the
    online/offline probe -- never the delivery latency of a source already tailed.
    Clamped at zero so an overdue duty makes the get non-blocking rather than raising.
    """
    deadlines = [last_online_check_time + _online_check_interval(is_read_failing)]
    if is_online:
        deadlines.append(last_source_scan_time + source_scan_interval)
    return max(0.0, min(deadlines) - now)


def _consume_event_queue(
    target_holder: list[EventsTarget],
    state: _AllEventsStreamState,
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    on_event: Callable[[EventRecord], None],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
    online_event: threading.Event,
    read_failure_event: threading.Event,
    tail_threads: list[threading.Thread],
    offset_dir_path: Path | None,
    watch_group: DirectoryWatchGroup,
    source_filters: Sequence[str] = (),
) -> None:
    """Consume events from the queue, periodically re-scanning for new sources and checking online/offline.

    Raises ``EventsFollowReaderDiedError`` as soon as a tail thread reports its
    own death, since the follow could no longer deliver that source's events.

    The queue get blocks until an event arrives or the next housekeeping
    deadline passes, so an idle stream wakes only for housekeeping (every
    SOURCE_SCAN_INTERVAL_SECONDS / ONLINE_CHECK_INTERVAL_SECONDS, the former
    shortened to FOLLOW_POLL_INTERVAL_SECONDS for a while when a named source
    has yet to appear, the latter to READ_FAILURE_REPROBE_INTERVAL_SECONDS while a tail
    reports failing reads) rather than on a short fixed poll. Housekeeping runs
    whenever its deadline has passed -- also under a continuous event stream,
    which a queue-empty-gated design would starve.
    """
    state.last_source_scan_time = time.monotonic()
    last_online_check_time = time.monotonic()
    # Holds the shortened probe interval from a probe that answered failing reads until one that
    # did not: the flag is cleared at each probe and a still-failing tail only raises it again on
    # its next poll, so the flag alone would let the wait right after a probe fall back to the
    # regular interval.
    is_last_probe_for_failing_reads = False

    while not stop_event.is_set():
        loop_start_time = time.monotonic()
        source_scan_interval = _source_scan_interval(
            source_filters, state.known_source_paths, loop_start_time - state.source_expected_since
        )
        timeout = _seconds_until_next_housekeeping(
            now=loop_start_time,
            last_source_scan_time=state.last_source_scan_time,
            last_online_check_time=last_online_check_time,
            is_online=state.is_online,
            is_read_failing=read_failure_event.is_set() or is_last_probe_for_failing_reads,
            source_scan_interval=source_scan_interval,
        )
        event: EventRecord | _TailSourceFailure | None
        try:
            event = event_queue.get(timeout=timeout)
        except queue.Empty:
            event = None

        if isinstance(event, _TailSourceFailure):
            raise EventsFollowReaderDiedError(event.source_path, event.error) from event.error

        if event is not None:
            _emit_event_once(event, state, on_event)

        now = time.monotonic()

        # Re-scan for new source directories when due. A new source directory
        # only appears when the agent writes a new kind of event, which requires
        # a running (online) host, so while the target is offline we skip the
        # scan and its per-directory listing cost. When the host returns,
        # _handle_online_offline_transition flips the gate back on and the next
        # scan picks up any genuinely new sources.
        if state.is_online and now - state.last_source_scan_time > source_scan_interval:
            _rescan_and_start_new_tail_threads(
                target_holder=target_holder,
                state=state,
                event_queue=event_queue,
                on_event=on_event,
                cel_include_filters=cel_include_filters,
                cel_exclude_filters=cel_exclude_filters,
                stop_event=stop_event,
                online_event=online_event,
                read_failure_event=read_failure_event,
                tail_threads=tail_threads,
                offset_dir_path=offset_dir_path,
                source_filters=source_filters,
                watch_group=watch_group,
            )
            state.last_source_scan_time = now

        # Check for online/offline transitions when due -- sooner while a tail reports failing
        # reads, since the handle it holds may be dead under a host that is still online.
        if now - last_online_check_time > _online_check_interval(
            read_failure_event.is_set() or is_last_probe_for_failing_reads
        ):
            is_read_failing = read_failure_event.is_set()
            # Cleared before the probe: a failure landing after this point is a fresh signal for
            # the next probe, so a swap that did not help is retried rather than forgotten.
            read_failure_event.clear()
            is_transitioned = _handle_online_offline_transition(
                target_holder=target_holder,
                state=state,
                online_event=online_event,
                is_read_failing=is_read_failing,
            )
            if is_transitioned:
                # Wake watched tails so they re-resolve the swapped target now
                # instead of at their fallback interval.
                watch_group.wake_all()
            last_online_check_time = now
            is_last_probe_for_failing_reads = is_read_failing


def _rescan_and_start_new_tail_threads(
    target_holder: list[EventsTarget],
    state: _AllEventsStreamState,
    event_queue: queue.Queue[EventRecord | _TailSourceFailure],
    on_event: Callable[[EventRecord], None],
    cel_include_filters: Sequence[Any],
    cel_exclude_filters: Sequence[Any],
    stop_event: threading.Event,
    online_event: threading.Event,
    read_failure_event: threading.Event,
    tail_threads: list[threading.Thread],
    offset_dir_path: Path | None,
    watch_group: DirectoryWatchGroup,
    source_filters: Sequence[str] = (),
) -> None:
    """Re-scan for new event source directories, emit their history as it is read, and start tail threads for them."""
    target = target_holder[0]
    try:
        current_sources = _discover_filtered_event_sources(target, source_filters)
    except (MngrError, OSError) as e:
        logger.trace("Failed to re-scan event sources: {}", e)
        return

    for source in current_sources:
        if source.source_path in state.known_source_paths:
            continue

        # New source discovered -- read its historical events and start tailing
        logger.debug("Discovered new event source during follow: {}", source.source_path)
        state.known_source_paths.add(source.source_path)
        state.known_rotated_files[source.source_path] = set(source.rotated_files)
        state.source_expected_since = time.monotonic()

        end_byte = _size_current_event_files(target, [source])[source.source_path]
        _emit_history(
            _iter_source_history(target, source, end_byte),
            state,
            on_event,
            cel_include_filters,
            cel_exclude_filters,
            head_count=None,
            tail_count=None,
        )

        # Start a persistent tail thread for the new source
        if source.is_current_file_present and offset_dir_path is not None:
            thread = _start_tail_thread(
                target_holder=target_holder,
                source_path=source.source_path,
                event_queue=event_queue,
                cel_include_filters=cel_include_filters,
                cel_exclude_filters=cel_exclude_filters,
                stop_event=stop_event,
                online_event=online_event,
                read_failure_event=read_failure_event,
                offset_dir_path=offset_dir_path,
                initial_byte_offset=end_byte,
                watch_group=watch_group,
            )
            tail_threads.append(thread)


def refresh_events_target(
    target: EventsTarget,
) -> EventsTarget:
    """Re-check whether the host is online/offline and return an updated EventsTarget."""
    if target.provider is None or target.host_id is None or target.events_subpath is None:
        return target

    host, events_path = _try_get_readable_host_for_events(target.provider, target.host_id, target.events_subpath)
    if host is None:
        # Neither online nor a readable volume right now -- keep the previous
        # handle rather than producing an unreadable target.
        return target

    return EventsTarget(
        host=host,
        events_path=events_path,
        display_name=target.display_name,
        provider=target.provider,
        host_id=target.host_id,
        events_subpath=target.events_subpath,
    )


def _record_failed_online_check(state: _AllEventsStreamState, display_name: str, error: Exception) -> None:
    """Count a failed host probe, logging the first at debug and the streak at warning once it gets long."""
    state.consecutive_online_check_failure_count += 1
    if state.consecutive_online_check_failure_count == 1:
        logger.debug("Failed to check whether {} is online: {}", display_name, error)
    elif state.consecutive_online_check_failure_count == _ONLINE_CHECK_FAILURES_BEFORE_WARNING:
        logger.warning(
            "Failed to check whether {} is online {} times in a row (last: {}); "
            "still treating it as {} until a check succeeds",
            display_name,
            state.consecutive_online_check_failure_count,
            error,
            "online" if state.is_online else "offline",
        )
    else:
        logger.trace("Failed to check whether {} is online: {}", display_name, error)


def _record_answered_online_check(state: _AllEventsStreamState, display_name: str) -> None:
    """End any streak of failed host probes."""
    if state.consecutive_online_check_failure_count == 0:
        return
    logger.debug(
        "Checked whether {} is online after {} failed attempt(s)",
        display_name,
        state.consecutive_online_check_failure_count,
    )
    state.consecutive_online_check_failure_count = 0


def _handle_online_offline_transition(
    target_holder: list[EventsTarget],
    state: _AllEventsStreamState,
    online_event: threading.Event,
    is_read_failing: bool,
) -> bool:
    """Detect an online/offline transition and update shared state accordingly.

    On a net change this swaps ``target_holder[0]`` to the refreshed target and
    sets/clears ``online_event``, and returns True so the caller can wake the
    tail threads (a watched tail otherwise notices the swap only at its fallback
    interval). The persistent tail threads read both on their next poll: they
    follow the new target and either resume reading (online) or park doing no
    I/O (offline). No threads are created or torn down here -- that churn, and
    its teardown races, is gone. The consume loop's dedup (``_emit_event_once``)
    ensures no events are emitted twice when tailing resumes (a thread re-reads
    its source from the start after the switch).

    ``is_read_failing`` covers the restart no state flip announces: a host that
    went down and came back between two probes (a Docker restart, which also
    re-maps the SSH port) is online before and after, yet the handle the tails
    hold is dead. When the tails report failing reads, the refreshed target is
    adopted whenever its handle is not the one the tails hold, even though the
    state did not change. The tails keep their offsets, since the file itself
    did not move.
    """
    target = target_holder[0]
    try:
        new_target = refresh_events_target(target)
    except (MngrError, OSError) as e:
        _record_failed_online_check(state, target.display_name, e)
        return False
    _record_answered_online_check(state, target.display_name)

    was_online = state.is_online
    is_now_online = isinstance(new_target.host, OnlineHostInterface)

    if was_online == is_now_online:
        if is_now_online and is_read_failing and new_target.host is not target.host:
            logger.debug("Target {} re-resolved after failing reads", target.display_name)
            target_holder[0] = new_target
            return True
        return False

    logger.debug(
        "Target {} {}",
        target.display_name,
        "came online" if is_now_online else "went offline",
    )
    state.is_online = is_now_online
    target_holder[0] = new_target

    if is_now_online:
        state.source_expected_since = time.monotonic()
        online_event.set()
    else:
        online_event.clear()
    return True
