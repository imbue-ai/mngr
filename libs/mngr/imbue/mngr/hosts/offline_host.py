from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Callable

from loguru import logger
from pydantic import Field

from imbue.imbue_common.logging import log_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentNotFoundOnHostError
from imbue.mngr.errors import DuplicateAgentNameError
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.data_types import ActivityConfig
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import FileTailRead
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.interfaces.data_types import VolumeFile
from imbue.mngr.interfaces.host import HostFileReadInterface
from imbue.mngr.interfaces.host import HostFileWriteInterface
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.interfaces.volume import Volume
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint


def validate_and_create_discovered_agent(
    agent_data: dict[str, Any],
    host_id: HostId,
    provider_name: ProviderInstanceName,
) -> DiscoveredAgent | None:
    """Validate agent data and create a DiscoveredAgent if valid.

    Returns None if the agent data is malformed (missing or invalid id/name).
    Logs warnings for malformed records.
    """
    agent_id_str = agent_data.get("id")
    if agent_id_str is None:
        logger.warning("Skipping malformed agent record for host {}: missing 'id': {}", host_id, agent_data)
        return None
    try:
        agent_id = AgentId(agent_id_str)
    except ValueError as e:
        logger.opt(exception=e).warning(
            "Skipping malformed agent record for host {}: invalid 'id': {}", host_id, agent_data
        )
        return None

    agent_name_str = agent_data.get("name")
    if agent_name_str is None:
        logger.warning("Skipping malformed agent record for host {}: missing 'name': {}", host_id, agent_data)
        return None
    try:
        agent_name = AgentName(agent_name_str)
    except ValueError as e:
        logger.opt(exception=e).warning(
            "Skipping malformed agent record for host {}: invalid 'name': {}", host_id, agent_data
        )
        return None

    return DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=agent_name,
        provider_name=provider_name,
        certified_data=agent_data,
    )


@pure
def apply_rename_to_agent_data(
    data: Mapping[str, Any],
    new_name: AgentName,
    labels_to_merge: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Return a new agent data dict with the name updated and labels merged.

    Shared by online and offline rename paths so the read-modify rule for
    ``data.json`` is identical regardless of where the data is persisted.
    Existing label keys are overwritten by ``labels_to_merge``.
    """
    updated = dict(data)
    updated["name"] = str(new_name)
    if labels_to_merge:
        current_labels = dict(updated.get("labels") or {})
        updated["labels"] = {**current_labels, **dict(labels_to_merge)}
    return updated


class BaseHost(HostInterface):
    """Base for host implementations (shared between offline and online hosts)."""

    provider_instance: ProviderInstanceInterface = Field(
        frozen=True, description="The provider instance managing this host"
    )
    mngr_ctx: MngrContext = Field(frozen=True, repr=False, description="The mngr context")
    on_updated_host_data: Callable[[HostId, CertifiedHostData], None] | None = Field(
        frozen=True,
        default=None,
        description="Optional callback invoked when certified host data is updated",
    )
    host_dir_override: Path | None = Field(
        frozen=True,
        default=None,
        description=(
            "Per-host host_dir recorded when the host was created. Providers whose "
            "hosts persist their host_dir (e.g. docker's ContainerConfig) pass it here "
            "so discovery and reads target the directory the host was actually created "
            "with, independent of the provider config resolved in the current context. "
            "None falls back to the provider instance's configured host_dir."
        ),
    )

    @property
    def host_dir(self) -> Path:
        """Get the host state directory path (per-host record, else provider instance)."""
        if self.host_dir_override is not None:
            return self.host_dir_override
        return self.provider_instance.host_dir

    def get_provider_name(self) -> ProviderInstanceName:
        """Get the name of the provider instance managing this host."""
        return self.provider_instance.name

    def get_activity_config(self) -> ActivityConfig:
        """Get the activity configuration for this host."""
        certified_data = self.get_certified_data()
        return ActivityConfig(
            idle_timeout_seconds=certified_data.idle_timeout_seconds,
            activity_sources=certified_data.activity_sources,
        )

    def set_activity_config(self, config: ActivityConfig) -> None:
        """Set the activity configuration for this host.

        Saves activity configuration to data.json, which is read by the
        activity_watcher.sh script using jq.
        """
        with log_span(
            "Setting activity config for host {}: idle_timeout={}s, activity_sources={}",
            self.id,
            config.idle_timeout_seconds,
            config.activity_sources,
        ):
            certified_data = self.get_certified_data()
            updated_data = certified_data.model_copy_update(
                to_update(certified_data.field_ref().idle_timeout_seconds, config.idle_timeout_seconds),
                to_update(certified_data.field_ref().activity_sources, config.activity_sources),
            )
            self.set_certified_data(updated_data)

    def get_plugin_data(self, plugin_name: str) -> dict[str, Any]:
        """Get certified plugin data from data.json."""
        certified_data = self.get_certified_data()
        return certified_data.plugin.get(plugin_name, {})

    def get_provider_resources(self) -> HostResources:
        return self.provider_instance.get_host_resources(self)

    def get_snapshots(self) -> list[SnapshotInfo]:
        """Get list of snapshots from the provider."""
        return self.provider_instance.list_snapshots(self)

    def get_image(self) -> str | None:
        """Get the image used for this host."""
        all_data = self.get_certified_data()
        return all_data.image

    def get_published_endpoints(self) -> list[PublishedEndpoint]:
        return list(self.get_certified_data().published_endpoints)

    def get_tags(self) -> dict[str, str]:
        """Get tags from the provider."""
        all_data = self.get_certified_data()
        return {**all_data.user_tags}

    def _validate_and_create_discovered_agent(self, agent_data: dict[str, Any]) -> DiscoveredAgent | None:
        """Validate agent data and create a DiscoveredAgent if valid.

        Returns None if the agent data is malformed (missing or invalid id/name).
        Logs warnings for malformed records.
        """
        return validate_and_create_discovered_agent(agent_data, self.id, self.provider_instance.name)

    def discover_agents(self, timeout_seconds: float | None = None) -> list[DiscoveredAgent]:
        """Return a list of all agent references for this host.

        For offline hosts, get agent information from the provider's persisted data.
        The full agent data.json contents are included as certified_data.
        Malformed agent records are skipped with a log.

        ``timeout_seconds`` is accepted for interface compatibility but ignored:
        offline discovery reads the provider's persisted records, not the host.
        """
        agent_records = self.provider_instance.list_persisted_agent_data_for_host(self.id)

        agent_refs: list[DiscoveredAgent] = []
        for agent_data in agent_records:
            ref = self._validate_and_create_discovered_agent(agent_data)
            if ref is not None:
                agent_refs.append(ref)

        return agent_refs

    def _check_rename_conflict(self, agent_id: AgentId, new_name: AgentName) -> None:
        """Raise DuplicateAgentNameError if another agent on this host uses ``new_name``.

        Uses ``discover_agents()`` so the check is identical for online and
        offline hosts (online overrides discovery to read straight from the
        host filesystem; offline reads from the provider's persisted data).
        """
        for existing in self.discover_agents():
            if existing.agent_name == new_name and existing.agent_id != agent_id:
                raise DuplicateAgentNameError(new_name, existing.agent_id)

    def get_state(self) -> HostState:
        """Get the current state of the host.

        Delegates to derive_offline_host_state() which contains the canonical
        state-derivation logic shared with provider discovery code.
        """
        return derive_offline_host_state(
            certified_data=self.get_certified_data(),
            supports_shutdown_hosts=self.provider_instance.supports_shutdown_hosts,
            supports_snapshots=self.provider_instance.supports_snapshots,
            has_snapshots=len(self.get_snapshots()) > 0,
        )

    def get_failure_reason(self) -> str | None:
        """Get the failure reason if this host failed during creation."""
        return self.get_certified_data().failure_reason

    def get_build_log(self) -> str | None:
        """Get the build log if this host failed during creation."""
        return self.get_certified_data().build_log


def derive_offline_host_state(
    certified_data: CertifiedHostData,
    supports_shutdown_hosts: bool,
    supports_snapshots: bool,
    has_snapshots: bool,
) -> HostState:
    """Determine the lifecycle state of an offline host from its certified data.

    This is the canonical logic for deriving host state without connecting to the
    host. Both OfflineHost.get_state() and provider discovery code should use this
    to avoid duplicating the state-derivation rules.

    has_snapshots should reflect the most authoritative source available to the
    caller: provider.list_snapshots() when accessible (OfflineHost.get_state),
    or certified_data.snapshots when not (discovery code).
    """
    if certified_data.failure_reason is not None:
        return HostState.FAILED

    stop_reason = certified_data.stop_reason

    if supports_shutdown_hosts:
        # Provider supports controlled shutdown, so stop_reason is authoritative.
        # None means the host crashed (no controlled shutdown recorded).
        if stop_reason is None:
            return HostState.CRASHED
        return HostState(stop_reason)

    # Provider does not support shutdown (e.g. Modal). stop_reason may be
    # unset, so fall through to snapshot-based state derivation.
    if not supports_snapshots:
        return HostState.DESTROYED

    if not has_snapshots:
        return HostState.DESTROYED

    # Has snapshots -- use stop_reason if set, otherwise CRASHED.
    if stop_reason is None:
        return HostState.CRASHED
    return HostState(stop_reason)


class OfflineHost(BaseHost):
    """Host implementation that uses json data to enable reading the state of a host that is now offline.

    This is used when we have stored data about a host (e.g., from provider metadata or persisted
    agent data) but cannot currently connect to it. It provides read-only access to the host's
    last-known state.
    """

    certified_host_data: CertifiedHostData = Field(
        frozen=True,
        description="The certified host data loaded from data.json",
    )
    observed_state: HostState | None = Field(
        default=None,
        frozen=True,
        description=(
            "The lifecycle state the provider saw for itself when it built this host, e.g. STOPPED for a "
            "reachable VPS whose container has merely exited. The certified data alone cannot tell that "
            "apart from a crash (no stop reason is recorded either way), so when set it takes precedence "
            "over the derivation from certified data."
        ),
    )

    @property
    def is_local(self) -> bool:
        """Check if this host is local. Offline hosts are never local."""
        return False

    def get_name(self) -> HostName:
        """Return the human-readable name of this host from persisted data."""
        return HostName(self.certified_host_data.host_name)

    def get_stop_time(self) -> datetime:
        """Return the host last stop time based on when the host data was last updated."""
        return self.certified_host_data.updated_at

    def get_seconds_since_stopped(self) -> float:
        """Return the number of seconds since this host was stopped, based on updated_at."""
        return (datetime.now(timezone.utc) - self.certified_host_data.updated_at).total_seconds()

    def get_state(self) -> HostState:
        """The state the provider observed directly when it has one, else the record-derived state."""
        if self.observed_state is not None:
            return self.observed_state
        return super().get_state()

    def get_certified_data(self) -> CertifiedHostData:
        return self.certified_host_data

    def set_certified_data(self, data: CertifiedHostData) -> None:
        """Save certified data to data.json and notify the provider."""
        assert self.on_updated_host_data is not None, "on_updated_host_data callback is not set"
        # Always stamp updated_at with the current time when writing
        stamped_data = data.model_copy_update(
            to_update(data.field_ref().updated_at, datetime.now(timezone.utc)),
        )
        self.on_updated_host_data(self.id, stamped_data)

    def rename_agent(
        self,
        agent_ref: DiscoveredAgent,
        new_name: AgentName,
        labels_to_merge: Mapping[str, str] | None = None,
    ) -> DiscoveredAgent:
        """Rename an agent on this offline host by editing the provider's persisted data.

        Tmux sessions and on-host env files are not touched -- the host is
        offline, so no tmux session exists, and the env file (which contains
        ``MNGR_AGENT_NAME``) is regenerated when the agent is next
        provisioned. ``data.json`` is the source of truth for the agent name.

        Raises :class:`AgentNotFoundOnHostError` if the agent is missing
        from the persisted records.
        """
        with log_span(
            "Renaming offline agent",
            agent_id=str(agent_ref.agent_id),
            old_name=str(agent_ref.agent_name),
            new_name=str(new_name),
        ):
            self._check_rename_conflict(agent_ref.agent_id, new_name)
            target_id_str = str(agent_ref.agent_id)
            for record in self.provider_instance.list_persisted_agent_data_for_host(self.id):
                if record.get("id") != target_id_str:
                    continue
                updated = apply_rename_to_agent_data(record, new_name, labels_to_merge)
                self.provider_instance.persist_agent_data(self.id, updated)
                return DiscoveredAgent(
                    host_id=self.id,
                    agent_id=agent_ref.agent_id,
                    agent_name=new_name,
                    provider_name=self.provider_instance.name,
                    certified_data=updated,
                )
            raise AgentNotFoundOnHostError(agent_ref.agent_id, self.id)


class OfflineHostWithVolume(OfflineHost, HostFileReadInterface, HostFileWriteInterface):
    """An offline host whose persisted storage volume is still readable and writable.

    A plain :class:`OfflineHost` exposes only last-known metadata. When the
    provider also surfaces a persistent volume for the host, the host's files
    survive it being stopped, so we can still *read* them even though no
    SSH/command execution is possible. This class implements
    :class:`~imbue.mngr.interfaces.host.HostFileReadInterface` on top of that
    volume, so callers that only need to read files (session preservation,
    ``mngr file get``/``list``, event/transcript readers, map-reduce output
    pulling) can treat a stopped-but-volume-backed host uniformly with an online
    one.

    The volume is supplied at construction by ``make_readable_offline_host``,
    which only wraps a host when the provider yields a volume for it. It is a
    possibly-unverified *reference*: it is obtained cheaply via
    ``get_volume_reference_for_host``, without a network probe to confirm the
    volume still exists, so constructing a readable offline host is cheap even
    during host discovery. If the volume was since deleted,
    individual reads/writes fail at access time rather than at construction.

    Paths are addressed exactly as on an online host -- absolute paths under
    ``host_dir``. The host volume is rooted at ``host_dir`` (it is the host's
    persisted state directory), so an absolute path is translated to a
    volume-relative one by stripping the ``host_dir`` prefix.
    """

    host_volume: Volume = Field(frozen=True, description="The host's persisted storage volume, rooted at host_dir")

    @classmethod
    def from_offline_host(cls, host: OfflineHost, host_volume: Volume) -> "OfflineHostWithVolume":
        """Build a readable offline host from a plain OfflineHost and its volume."""
        return cls(
            id=host.id,
            certified_host_data=host.certified_host_data,
            observed_state=host.observed_state,
            provider_instance=host.provider_instance,
            mngr_ctx=host.mngr_ctx,
            host_dir_override=host.host_dir_override,
            on_updated_host_data=host.on_updated_host_data,
            host_volume=host_volume,
        )

    def _to_volume_path(self, path: Path) -> str:
        """Translate an absolute path under host_dir to a volume-relative path.

        The path is normalized lexically first (``os.path.normpath`` collapses
        ``.``/``..`` without touching the filesystem), so a caller may address a
        file with relative components -- e.g. ``<events>/../logs/...`` as
        ``mngr_robinhood`` does for the raw transcript -- and we resolve it the
        same way on every volume backend instead of relying on the backend to
        interpret ``..``. A normalized path that still escapes ``host_dir`` then
        surfaces as a clear error here rather than as a backend-specific failure.
        """
        candidate = Path(os.path.normpath(path))
        try:
            relative = candidate.relative_to(self.host_dir)
        except ValueError as e:
            raise MngrError(
                f"{candidate} is outside the host directory {self.host_dir}; "
                "only files under the host directory can be reached while the host is not running."
            ) from e
        text = str(relative)
        return "" if text == "." else text

    def read_file(self, path: Path) -> bytes:
        """Read a file from the host volume."""
        return self.host_volume.read_file(self._to_volume_path(path))

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        """Read a file's bytes from ``start_byte`` to EOF by reading the whole file.

        The volume API has no ranged read, and an offline host's files do not change,
        so callers read them once rather than polling. A nonzero ``max_byte_count`` is
        not honored: every call reads the whole file, so serving it a piece at a time
        would read it once per piece. A zero one asks only for the size, which the
        directory listing carries, so the file is not downloaded for it.
        """
        if max_byte_count == 0:
            return FileTailRead(file_size=self._listed_file_size(path), content=b"")
        content = self.read_file(path)
        return FileTailRead(file_size=len(content), content=content[start_byte:])

    def _listed_file_size(self, path: Path) -> int:
        normalized_path = Path(os.path.normpath(path))
        for entry in self.list_directory(normalized_path.parent):
            if entry.file_type == FileType.FILE and Path(entry.path).name == normalized_path.name:
                return entry.size
        raise FileNotFoundError(f"File not found: {path}")

    def read_text_file(self, path: Path, encoding: str = "utf-8") -> str:
        """Read a file from the host volume and decode it."""
        return self.read_file(path).decode(encoding)

    def write_file(
        self,
        path: Path,
        content: bytes,
        mode: str | None = None,
        is_atomic: bool = True,
        is_durable: bool = False,
    ) -> None:
        """Write bytes to a file on the host volume.

        The volume API has no way to set a file mode and no atomic-rename primitive,
        so ``mode`` is ignored with a warning if given, and every write is
        non-atomic whatever ``is_atomic`` says.
        """
        if mode is not None:
            logger.warning(
                "File mode is not settable when writing to an offline host's volume; ignoring mode={}", mode
            )
        self.host_volume.write_files({self._to_volume_path(path): content})

    def write_text_file(
        self,
        path: Path,
        content: str,
        encoding: str = "utf-8",
        mode: str | None = None,
        is_atomic: bool = True,
    ) -> None:
        """Write string content to a file on the host volume."""
        self.write_file(path, content.encode(encoding), mode=mode, is_atomic=is_atomic)

    def path_exists(self, path: Path) -> bool:
        """Whether a path exists on the host volume."""
        return self.host_volume.path_exists(self._to_volume_path(path))

    def get_file_mtime(self, path: Path) -> datetime | None:
        """Return the modification time of a file via its parent directory listing.

        The volume API has no per-path stat primitive, so this lists ``path``'s
        parent directory and scans for the entry -- O(size of the parent
        directory), and one ``listdir`` round-trip on remote-backed volumes. Fine
        for occasional lookups; avoid calling it in a tight per-file loop.
        """
        target = str(Path(path))
        for entry in self.list_directory(Path(path).parent):
            if entry.path == target:
                return datetime.fromtimestamp(entry.mtime, tz=timezone.utc)
        return None

    def list_directory(self, path: Path, *, recursive: bool = False) -> list[VolumeFile]:
        """List entries under ``path`` on the host volume.

        Returns VolumeFiles with absolute ``path`` values under ``host_dir`` so
        the addressing matches online hosts.

        Existence is checked first because a storage service (e.g. a Modal
        volume) raises its own error type when listing a missing path, where a
        filesystem volume returns nothing; each volume answers ``path_exists``
        in its own terms, so a missing directory is an empty list on all of them.
        The volume root is not probed: it always exists, and an object store
        has no key for it.
        """
        volume_path = self._to_volume_path(path)
        if volume_path and not self.host_volume.path_exists(volume_path):
            return []
        return self._list_volume_dir(volume_path, recursive)

    def _list_volume_dir(self, volume_path: str, recursive: bool) -> list[VolumeFile]:
        try:
            raw_entries = self.host_volume.listdir(volume_path)
        except (MngrError, OSError) as e:
            logger.trace("Failed to list volume directory '{}': {}", volume_path, e)
            return []
        results: list[VolumeFile] = []
        for entry in raw_entries:
            results.append(
                VolumeFile(
                    path=str(self.host_dir / entry.path),
                    file_type=entry.file_type,
                    mtime=entry.mtime,
                    size=entry.size,
                )
            )
            if recursive and entry.file_type == FileType.DIRECTORY:
                results.extend(self._list_volume_dir(entry.path, recursive))
        return results


def try_resolve_readable_host(
    provider: ProviderInstanceInterface,
    host_id: HostId,
) -> HostFileReadInterface | None:
    """Resolve a readable handle for ``host_id``, or ``None`` if none is available.

    Prefers a live online host (so callers can execute commands / tail locally and
    remote reads use SSH). When the host is not online but its persisted volume is
    reachable, returns a volume-backed offline host (a
    :class:`~imbue.mngr.interfaces.host.HostFileReadInterface`) so historical files
    can still be read off the volume. Returns ``None`` when neither is available.

    This is the single source of truth for the online-or-volume-backed-offline
    resolution rule shared by the events reader and ``mngr file`` target resolution;
    each caller adapts the ``None`` case to its own error/skip behavior. ``MngrError``
    from either ``get_host`` or ``to_offline_host`` is treated as "not available"
    (logged at trace), not propagated.
    """
    try:
        candidate: HostInterface | None = provider.get_host(host_id)
    except MngrError as e:
        logger.trace("Host {} is not available via get_host: {}", host_id, e)
        candidate = None

    if isinstance(candidate, OnlineHostInterface):
        return candidate

    if provider.get_volume_for_host(host_id) is None:
        return None

    if isinstance(candidate, HostFileReadInterface):
        return candidate

    try:
        offline = provider.to_offline_host(host_id)
    except MngrError as e:
        logger.trace("Host {} has a volume but no offline handle: {}", host_id, e)
        return None
    if isinstance(offline, HostFileReadInterface):
        return offline
    return None


def make_readable_offline_host(host: OfflineHost) -> OfflineHost:
    """Return a readable form of an offline host.

    Providers call this from their offline-host construction so the returned
    host implements :class:`~imbue.mngr.interfaces.host.HostFileReadInterface`
    and :class:`~imbue.mngr.interfaces.host.HostFileWriteInterface` over the
    host's persisted volume -- but only when the provider actually surfaces a
    volume for the host. The volume *reference* is fetched via
    ``get_volume_reference_for_host``, which skips any network existence probe,
    so this adds no per-host probe to host discovery. When the provider exposes
    no volume, the plain (metadata-only) OfflineHost is returned unchanged.
    """
    host_volume = host.provider_instance.get_volume_reference_for_host(host.id)
    if host_volume is None:
        return host
    return OfflineHostWithVolume.from_offline_host(host, host_volume.volume)
