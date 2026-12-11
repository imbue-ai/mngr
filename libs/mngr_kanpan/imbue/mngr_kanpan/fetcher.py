import json
import tempfile
import time
from collections.abc import Sequence
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from threading import Lock
from typing import Any
from typing import Final

from loguru import logger
from pydantic import Field
from pydantic import TypeAdapter

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.api.find import find_one_agent
from imbue.mngr.api.find import resolve_to_started_host_and_agent
from imbue.mngr.api.list import list_agents
from imbue.mngr.api.transcript import assert_agent_type_is_resolvable
from imbue.mngr.api.transcript import format_transcript_human
from imbue.mngr.api.transcript import read_live_transcript_events
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import ErrorBehavior
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import LOCAL_PROVIDER_NAME
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.read_deadline import reads_bounded_for
from imbue.mngr_kanpan.data_source import BoolField
from imbue.mngr_kanpan.data_source import FIELD_MUTED
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_source import KanpanDataSource
from imbue.mngr_kanpan.data_source import PLUGIN_NAME
from imbue.mngr_kanpan.data_source import deserialize_fields
from imbue.mngr_kanpan.data_source import is_muted
from imbue.mngr_kanpan.data_source import now_utc
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.errors import BoardQuitError
from imbue.mngr_kanpan.sections import arrange_board_entries

# Field an agent plugin publishes a WaitingReason under, in its own `plugin.<harness>` namespace.
_WAITING_REASON_FIELD: Final[str] = "waiting_reason"

# Serializes the board's reads through the provider caches: each listing resets them, evicting and
# disconnecting the cached hosts a concurrent listing or peek read is using.
_PROVIDER_CACHE_LOCK: Final[Lock] = Lock()

# The transcript roles the peek shows: the conversation without tool and system turns.
_PEEK_TRANSCRIPT_ROLES: Final[tuple[str, ...]] = ("user", "agent")

# Wall-clock budget shared by one peek read's host reads.
_PEEK_READ_BUDGET_SECONDS: Final[float] = 30.0


class FetchResult(FrozenModel):
    """Result of a fetch operation, carrying both the snapshot and new cached fields."""

    snapshot: BoardSnapshot = Field(description="The board snapshot")
    cached_fields: dict[AgentId, dict[str, FieldValue]] = Field(
        description="Updated cached fields for the next refresh cycle"
    )


def fetch_board_snapshot(
    mngr_ctx: MngrContext,
    data_sources: Sequence[KanpanDataSource],
    cached_fields: dict[AgentId, dict[str, FieldValue]],
    sections: BoardSections,
    include_filters: tuple[str, ...] = (),
    exclude_filters: tuple[str, ...] = (),
    quit_event: Event | None = None,
) -> FetchResult:
    """Full fetch: list agents, run data sources in parallel, build board entries placed in `sections`.

    Cached fields from the previous cycle are passed in-memory (not persisted to disk).
    Returns a FetchResult with the snapshot and updated cached fields for the next cycle.
    Raises BoardQuitError, before the listing or before the data sources, once `quit_event` is set.
    """
    start_time = time.monotonic()
    # Stamped before the read so `created` marks when the values below were true, which is
    # what orders a fetch against a mute pressed while it was still running.
    read_at = now_utc()
    errors: list[str] = []

    # Provider instances are cached per context for the life of the process, so the board re-reads every refresh.
    with _PROVIDER_CACHE_LOCK:
        _raise_if_board_quit(quit_event)
        result = list_agents(
            mngr_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.CONTINUE,
            include_filters=include_filters,
            exclude_filters=exclude_filters,
            reset_caches=True,
        )
    _raise_if_board_quit(quit_event)
    for error in result.errors:
        errors.append(f"{error.exception_type}: {error.message}")

    agents = tuple(result.agents)

    # Run all data sources in parallel, passing cached fields from previous cycle
    new_fields_by_source, source_errors = _run_data_sources_parallel(data_sources, agents, cached_fields, mngr_ctx)
    errors.extend(source_errors)

    # Merge new fields into flat dict
    all_fields: dict[AgentId, dict[str, FieldValue]] = {}
    for _source_name, source_fields in new_fields_by_source.items():
        for agent_id, agent_fields in source_fields.items():
            if agent_id not in all_fields:
                all_fields[agent_id] = {}
            all_fields[agent_id].update(agent_fields)

    # Build board entries. The muted bit rides on each AgentDetails (populated by
    # kanpan's agent_field_generators / offline_agent_field_generators during the
    # list_agents call above), so it is sourced as resiliently as the agent list itself.
    entries: list[AgentBoardEntry] = []
    for agent in agents:
        agent_fields = dict(all_fields.get(agent.id, {}))
        is_agent_muted = is_muted(agent.plugin.get(PLUGIN_NAME, {}))
        agent_fields[FIELD_MUTED] = BoolField(value=is_agent_muted, created=read_at)

        cells = {key: field.display() for key, field in agent_fields.items()}
        work_dir = _get_local_work_dir(agent)

        entries.append(
            AgentBoardEntry(
                agent_id=agent.id,
                host_id=agent.host.id,
                name=agent.name,
                agent=agent,
                state=agent.state,
                turn_end=agent.turn_end,
                waiting_reason=_waiting_reason(agent),
                background_tasks=agent.background_tasks,
                host_state=agent.host.state,
                provider_name=agent.host.provider_name,
                branch=agent.initial_branch,
                work_dir=work_dir,
                is_muted=is_agent_muted,
                fields=agent_fields,
                cells=cells,
            )
        )

    elapsed = time.monotonic() - start_time
    snapshot = BoardSnapshot(
        entries=tuple(entries),
        errors=tuple(errors),
        fetch_time_seconds=elapsed,
    )
    return FetchResult(snapshot=arrange_board_entries(snapshot, sections), cached_fields=all_fields)


def fetch_local_snapshot(
    mngr_ctx: MngrContext,
    data_sources: Sequence[KanpanDataSource],
    cached_fields: dict[AgentId, dict[str, FieldValue]],
    sections: BoardSections,
    include_filters: tuple[str, ...] = (),
    exclude_filters: tuple[str, ...] = (),
    quit_event: Event | None = None,
) -> FetchResult:
    """Local-only snapshot: runs only non-remote data sources.

    Skips data sources with is_remote=True for speed.
    """
    local_sources = [s for s in data_sources if not s.is_remote]
    return fetch_board_snapshot(
        mngr_ctx,
        local_sources,
        cached_fields,
        sections,
        include_filters=include_filters,
        exclude_filters=exclude_filters,
        quit_event=quit_event,
    )


def read_peek_transcript(mngr_ctx: MngrContext, address: AgentAddress, quit_event: Event) -> str:
    """The agent's user and agent messages, as `mngr transcript --role user --role agent` prints them by default.

    Rendered without `--full` or `[commands.transcript]` defaults, with every line break as ``\\n``.
    Host reads issued on this thread share the `_PEEK_READ_BUDGET_SECONDS` budget.
    Raises BoardQuitError, before the agent lookup or before the transcript read, once `quit_event` is set.
    """
    with _provider_cache_lock_for(address), reads_bounded_for(_PEEK_READ_BUDGET_SECONDS):
        _raise_if_board_quit(quit_event)
        assert_agent_type_is_resolvable(address=address, mngr_ctx=mngr_ctx)
        _raise_if_board_quit(quit_event)
        events = read_live_transcript_events(address=address, roles=_PEEK_TRANSCRIPT_ROLES, mngr_ctx=mngr_ctx)
    return format_transcript_human(events, is_full=False).replace("\r\n", "\n").replace("\r", "\n")


def _provider_cache_lock_for(address: AgentAddress) -> AbstractContextManager[bool | None]:
    """The provider cache lock, unless the address pins the local provider, whose caches a listing never resets."""
    is_local = address.host is not None and address.host.provider == LOCAL_PROVIDER_NAME
    return nullcontext() if is_local else _PROVIDER_CACHE_LOCK


def _raise_if_board_quit(quit_event: Event | None) -> None:
    if quit_event is not None and quit_event.is_set():
        raise BoardQuitError("Stopped a board read because the board quit")


@pure
def _waiting_reason(agent: AgentDetails) -> WaitingReason | None:
    """The `waiting_reason` an agent plugin published for this agent, from whichever namespace holds it."""
    for plugin_fields in agent.plugin.values():
        if _WAITING_REASON_FIELD in plugin_fields:
            return WaitingReason(plugin_fields[_WAITING_REASON_FIELD])
    return None


def _get_local_work_dir(agent: AgentDetails) -> Path | None:
    """Get the local work directory for an agent, if it exists."""
    if agent.host.provider_name == LOCAL_PROVIDER_NAME and agent.work_dir.exists():
        return agent.work_dir
    return None


def _run_data_sources_parallel(
    data_sources: Sequence[KanpanDataSource],
    agents: tuple[AgentDetails, ...],
    cached_fields: dict[AgentId, dict[str, FieldValue]],
    mngr_ctx: MngrContext,
) -> tuple[dict[str, dict[AgentId, dict[str, FieldValue]]], list[str]]:
    """Run all data sources in parallel. Returns (results_by_source_name, errors)."""
    all_errors: list[str] = []
    results: dict[str, dict[AgentId, dict[str, FieldValue]]] = {}

    if not data_sources:
        return results, all_errors

    with ThreadPoolExecutor(max_workers=min(len(data_sources), 8)) as executor:
        futures: dict[str, Future[tuple[dict[AgentId, dict[str, FieldValue]], Sequence[str]]]] = {}
        for source in data_sources:
            futures[source.name] = executor.submit(source.compute, agents, cached_fields, mngr_ctx)

        for source_name, future in futures.items():
            try:
                source_fields, source_errors = future.result()
                results[source_name] = source_fields
                all_errors.extend(source_errors)
            except Exception as e:
                all_errors.append(f"Data source '{source_name}' failed: {e}")
                logger.debug("Data source '{}' failed: {}", source_name, e)

    return results, all_errors


def set_agent_mute(
    mngr_ctx: MngrContext,
    agent_id: AgentId,
    host_id: HostId,
    provider_name: ProviderInstanceName,
    is_agent_muted: bool,
) -> None:
    """Set the mute state of the agent instance with this id on this host.

    Takes the state to write rather than flipping what is stored, so a caller that has
    already decided from what it shows cannot disagree with the stored value about which
    way the flip goes. Addresses the exact ``(provider, host, agent)`` instance -- agent
    ids are only unique per host -- so resolution is scoped to the one provider that owns
    the agent.
    """
    host_ref, agent_ref = find_one_agent(
        AgentAddress(agent=agent_id, host=HostAddress(host=host_id, provider=provider_name)), mngr_ctx
    )
    agent, _host = resolve_to_started_host_and_agent(
        host_ref=host_ref,
        agent_ref=agent_ref,
        allow_auto_start=False,
        mngr_ctx=mngr_ctx,
    )
    plugin_data = agent.get_plugin_data(PLUGIN_NAME)
    plugin_data[FIELD_MUTED] = is_agent_muted
    agent.set_plugin_data(PLUGIN_NAME, plugin_data)


def _cache_file_path(mngr_ctx: MngrContext) -> Path:
    """Get the path to the kanpan field cache file."""
    return mngr_ctx.profile_dir / "kanpan" / "field_cache.json"


def save_field_cache(
    mngr_ctx: MngrContext,
    cached_fields: dict[AgentId, dict[str, FieldValue]],
) -> None:
    """Persist cached fields to a local JSON file atomically.

    Writes a temporary file then renames it to avoid partial reads.
    Each field is stored as ``{field_key: model_dump}`` -- the dump
    includes the FieldValue subclass's ``kind`` discriminator, so no
    separate type envelope is needed.
    """
    cache_path = _cache_file_path(mngr_ctx)
    tmp_path: str | None = None
    try:
        serialized: dict[str, dict[str, Any]] = {}
        for agent_id, agent_fields in cached_fields.items():
            agent_data: dict[str, Any] = {}
            for key, field in agent_fields.items():
                # mode="json" emits JSON-native primitives (datetime -> ISO
                # string, enums -> str). The dump includes the FieldValue
                # subclass's `kind` discriminator, so no separate type
                # envelope is needed -- load_field_cache rehydrates via the
                # discriminated-union TypeAdapter.
                agent_data[key] = field.model_dump(mode="json")
            serialized[str(agent_id)] = agent_data

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=cache_path.parent, suffix=".tmp")
        with open(fd, "w") as f:
            json.dump(serialized, f)
        Path(tmp_path).rename(cache_path)
        tmp_path = None
    except Exception as e:
        logger.debug("Failed to save field cache: {}", e)
    finally:
        if tmp_path is not None:
            Path(tmp_path).unlink(missing_ok=True)


def load_field_cache(
    mngr_ctx: MngrContext,
    data_sources: Sequence[KanpanDataSource],
) -> dict[AgentId, dict[str, FieldValue]]:
    """Load cached fields from the local JSON file.

    Each slot's TypeAdapter (from ``KanpanDataSource.field_types``) validates
    the raw payload. For polymorphic slots the adapter wraps a discriminated
    union and dispatches on the ``kind`` tag in the payload. Returns an empty
    dict if the cache file doesn't exist or is corrupt; per-key validation
    failures are logged at debug and the offending key is dropped (see
    ``deserialize_fields``).
    """
    cache_path = _cache_file_path(mngr_ctx)
    if not cache_path.exists():
        return {}

    adapters: dict[str, TypeAdapter[FieldValue]] = {}
    for source in data_sources:
        adapters.update(source.field_types)

    try:
        raw = json.loads(cache_path.read_text())
        result: dict[AgentId, dict[str, FieldValue]] = {}
        for agent_id_str, agent_data in raw.items():
            # deserialize_fields drops per-key ValidationErrors with a debug
            # log (covers the legacy-entries-missing-`created` migration case).
            agent_fields = deserialize_fields(agent_data, adapters)
            if agent_fields:
                result[AgentId(agent_id_str)] = agent_fields
        return result
    except Exception as e:
        # Tolerate any read/parse/decode failure and behave as the docstring
        # promises ("returns empty dict if the cache file doesn't exist or
        # is corrupt"). The broad catch is intentional: it covers
        # UnicodeDecodeError from partial-write corruption, the narrower
        # OSError / json.JSONDecodeError cases, and an unparseable key (e.g. a
        # pre-existing cache keyed by AgentName, which is not a valid AgentId)
        # -- a dropped stale cache triggers a correct full refetch.
        logger.debug("Failed to load field cache: {}", e)
        return {}


def collect_data_sources(
    mngr_ctx: MngrContext,
) -> list[KanpanDataSource]:
    """Collect all data sources from plugins.

    Plugins are responsible for checking their own enabled status before
    returning sources (see plugin.py's _is_source_enabled).
    """
    raw_results = mngr_ctx.pm.hook.kanpan_data_sources(mngr_ctx=mngr_ctx)

    sources: list[KanpanDataSource] = []
    for result in raw_results:
        if result is None:
            continue
        for source in result:
            sources.append(source)

    return sources
