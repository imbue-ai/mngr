from __future__ import annotations

import stat
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import auto
from functools import cached_property
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any
from typing import Final
from typing import Literal

from pydantic import Field
from pydantic import GetCoreSchemaHandler
from pydantic import computed_field
from pydantic import model_validator
from pydantic_core import core_schema
from pyinfra.api import Host as PyinfraHost

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import InvalidRelativePathError
from imbue.mngr.errors import ParseSpecError
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SESSION_TITLE_MAX_LENGTH
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import VolumeId

# Canonical mapping from IdleMode to the activity sources it enables.
ACTIVITY_SOURCES_BY_IDLE_MODE: Final[dict[IdleMode, tuple[ActivitySource, ...]]] = {
    IdleMode.IO: (
        ActivitySource.USER,
        ActivitySource.AGENT,
        ActivitySource.SSH,
        ActivitySource.CREATE,
        ActivitySource.START,
        ActivitySource.BOOT,
    ),
    IdleMode.USER: (
        ActivitySource.USER,
        ActivitySource.SSH,
        ActivitySource.CREATE,
        ActivitySource.START,
        ActivitySource.BOOT,
    ),
    IdleMode.AGENT: (
        ActivitySource.AGENT,
        ActivitySource.SSH,
        ActivitySource.CREATE,
        ActivitySource.START,
        ActivitySource.BOOT,
    ),
    IdleMode.SSH: (
        ActivitySource.SSH,
        ActivitySource.CREATE,
        ActivitySource.START,
        ActivitySource.BOOT,
    ),
    IdleMode.CREATE: (ActivitySource.CREATE,),
    IdleMode.BOOT: (ActivitySource.BOOT,),
    IdleMode.START: (ActivitySource.START, ActivitySource.BOOT),
    IdleMode.RUN: (
        ActivitySource.CREATE,
        ActivitySource.START,
        ActivitySource.BOOT,
        ActivitySource.PROCESS,
    ),
    IdleMode.DISABLED: (),
}

# Reverse mapping: frozenset of activity sources -> IdleMode
IDLE_MODE_BY_ACTIVITY_SOURCES: Final[dict[frozenset[ActivitySource], IdleMode]] = {
    frozenset(sources): mode for mode, sources in ACTIVITY_SOURCES_BY_IDLE_MODE.items()
}


def get_activity_sources_for_idle_mode(idle_mode: IdleMode) -> tuple[ActivitySource, ...]:
    """Get the activity sources that should be monitored for a given idle mode."""
    return ACTIVITY_SOURCES_BY_IDLE_MODE[idle_mode]


def get_idle_mode_for_activity_sources(activity_sources: tuple[ActivitySource, ...]) -> IdleMode:
    """Derive the IdleMode from a set of activity sources.

    Returns CUSTOM if the activity sources don't match any known IdleMode preset.
    """
    return IDLE_MODE_BY_ACTIVITY_SOURCES.get(frozenset(activity_sources), IdleMode.CUSTOM)


class PyinfraConnector:
    """Pydantic-serializable wrapper for pyinfra Host objects.

    Stores the actual pyinfra Host instance while providing serialization
    based on the host name and connector class name. Access the underlying
    pyinfra Host via the `host` property for all operations.
    """

    __slots__ = ("_host",)

    def __init__(self, host: "PyinfraHost") -> None:
        self._host = host

    @property
    def host(self) -> "PyinfraHost":
        """The underlying pyinfra Host instance."""
        return self._host

    @property
    def name(self) -> str:
        """The pyinfra host name."""
        return self._host.name

    @property
    def connector_cls_name(self) -> str:
        """The name of the connector class (e.g., 'LocalConnector', 'SSHConnector')."""
        return self._host.connector_cls.__name__

    def __repr__(self) -> str:
        return f"PyinfraConnector(name={self.name!r}, connector={self.connector_cls_name})"

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        """Define how Pydantic should serialize/validate this type."""
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                cls._serialize,
                info_arg=False,
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: core_schema.CoreSchema,
        handler: Any,
    ) -> dict[str, Any]:
        """Define the JSON schema for this type."""
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The pyinfra host name"},
                "connector_cls": {
                    "type": "string",
                    "description": "The connector class name",
                },
            },
            "required": ["name", "connector_cls"],
        }

    @classmethod
    def _validate(cls, value: Any) -> "PyinfraConnector":
        if isinstance(value, cls):
            return value
        # Allow constructing from a pyinfra Host directly
        if isinstance(value, PyinfraHost):
            return cls(value)
        raise ParseSpecError(f"Expected PyinfraConnector or pyinfra Host, got {type(value)}")

    def _serialize(self) -> dict[str, str]:
        return {
            "name": self.name,
            "connector_cls": self.connector_cls_name,
        }


class CommandResult(FrozenModel):
    """Result of executing a command on a host."""

    stdout: str = Field(description="Standard output from the command")
    stderr: str = Field(description="Standard error from the command")
    success: bool = Field(description="True if the command succeeded (had an expected exit code)")
    exit_code: int | None = Field(
        default=None,
        description="The command's exit code when the executor observed one (None when not surfaced)",
    )


class TmuxPaneListing(FrozenModel):
    """One pane from a host-wide ``tmux list-panes -a`` listing."""

    session_name: str = Field(description="Name of the session holding the pane")
    session_agent_id: str = Field(description="Agent id stamped on the session, or empty for an unstamped session")
    window_name: str = Field(description="Name of the window holding the pane")
    pane_info: str = Field(description="The pane's lifecycle fields as 'pane_dead|pane_current_command|pane_pid'")


class HostLifecycleSnapshot(FrozenModel):
    """One read of a host's tmux panes and process table, from which every agent's lifecycle on it is determined."""

    panes: tuple[TmuxPaneListing, ...] = Field(description="Every pane on the host's tmux server")
    ps_output: str | None = Field(
        description="Output of 'ps -e -o pid=,ppid=,comm=' on the host, or None when it could not be read"
    )


class CleanupFailureCategory(UpperCaseStrEnum):
    """The cause of a real cleanup failure (a resource that was left behind).

    See ``cli.exit_codes.exit_code_for_failures`` for the explicit severity ranking
    used to pick a process exit code, and ``specs/cleanup-error-aggregation.md``.
    """

    # A cleanup command timed out; the resource's state is unknown / likely incomplete.
    TIMEOUT = auto()
    # Agent PIDs were collected but could not be killed, or could not be enumerated;
    # processes may still be running.
    PROCESSES_REMAIN = auto()
    # A tmux session or the agent's on-host state directory could not be removed though present.
    LOCAL_STATE_REMAINS = auto()
    # An infrastructure resource (container, VM, droplet, volume, disk, SSH key) could not be
    # destroyed though present. May incur ongoing cost.
    HOST_RESOURCE_REMAINS = auto()
    # Cleanup could not even be attempted: host record missing, provider unreachable, host not
    # destroyable / unsupported.
    PROVIDER_INACCESSIBLE = auto()
    # Uncategorized real failure (e.g. a plugin hook raised, an unexpected exception).
    OTHER = auto()


class CleanupFailure(FrozenModel):
    """A single real cleanup failure: a resource that could not be cleaned up.

    Benign "already gone" outcomes are not represented here -- they are not failures.
    """

    category: CleanupFailureCategory = Field(description="The cause of the failure")
    message: str = Field(description="Human-readable description of what could not be cleaned up")
    agent_name: AgentName | None = Field(default=None, description="The agent this failure pertains to, if any")
    host_id: HostId | None = Field(default=None, description="The host this failure pertains to, if any")


class CpuResources(FrozenModel):
    """CPU resource information for a host."""

    count: int = Field(description="Number of CPUs allocated to the host")
    frequency_ghz: float | None = Field(
        default=None,
        description="CPU frequency in GHz (None if not reported by provider)",
    )


class GpuResources(FrozenModel):
    """GPU resource information for a host."""

    count: int = Field(default=0, description="Number of GPUs allocated to the host")
    model: str | None = Field(
        default=None,
        description="GPU model name (e.g., 'NVIDIA A100')",
    )
    memory_gb: float | None = Field(
        default=None,
        description="GPU memory in GB per GPU",
    )


class HostResources(FrozenModel):
    """Resource allocation for a host.

    These values are reported by the provider and represent what has been
    allocated to the host, not necessarily what is currently in use.
    """

    cpu: CpuResources = Field(description="CPU resources")
    memory_gb: float = Field(description="Allocated memory in GB")
    disk_gb: float | None = Field(
        default=None,
        description="Allocated disk space in GB (None if not reported)",
    )
    gpu: GpuResources | None = Field(
        default=None,
        description="GPU resources (None if no GPU allocated)",
    )


@pure
def discovered_host_size_from_resources(resources: HostResources | None) -> DiscoveredHostSize | None:
    """The size discovery carries for a host whose provider recorded ``resources``; None when it recorded none."""
    if resources is None:
        return None
    return DiscoveredHostSize(cpu_count=resources.cpu.count, memory_gb=resources.memory_gb, disk_gb=resources.disk_gb)


class HostBootInfo(FrozenModel):
    """A host's boot time and its uptime, read together in a single host-side probe."""

    boot_time: datetime | None = Field(default=None, description="When the host was last started (None if unknown)")
    uptime_seconds: float | None = Field(
        default=None, description="Seconds since the host was last started, measured on the host (None if unknown)"
    )


class ActivityConfig(FrozenModel):
    """Configuration for host activity detection and idle timeout."""

    idle_timeout_seconds: int = Field(description="Maximum idle time before stopping")
    activity_sources: tuple[ActivitySource, ...] = Field(
        default=ACTIVITY_SOURCES_BY_IDLE_MODE[IdleMode.IO],
        description="Activity sources that count toward keeping host active",
    )

    @computed_field
    @cached_property
    def idle_mode(self) -> IdleMode:
        """Derived from activity_sources."""
        return get_idle_mode_for_activity_sources(self.activity_sources)


class HostConfig(FrozenModel):
    pass


class SnapshotRecord(FrozenModel):
    """Snapshot metadata so that a host can be resumed"""

    id: str = Field(description="Image ID (in whatever format the provider uses)")
    name: str = Field(description="Human-readable name")
    created_at: str = Field(description="ISO format timestamp")


class CertifiedHostData(FrozenModel):
    """Certified data stored in the host's data.json file."""

    idle_timeout_seconds: int = Field(
        default=3600,
        description="Maximum idle time before stopping",
    )
    activity_sources: tuple[ActivitySource, ...] = Field(
        default=ACTIVITY_SOURCES_BY_IDLE_MODE[IdleMode.IO],
        description="Activity sources that count toward keeping host active",
    )

    created_at: datetime = Field(description="When this host data was first created (always UTC)")
    updated_at: datetime = Field(description="When this host data was last updated (always UTC)")

    @model_validator(mode="before")
    @classmethod
    def _handle_backwards_compatibility(cls, data: Any) -> Any:
        """Handle backward compatibility with old data.json files.

        Strips deprecated idle_mode field, provides defaults for
        created_at/updated_at when missing from old data, and normalizes
        any spelling of the local host's name to 'localhost'.  Older data
        stored the raw pyinfra connector name '@local'; OuterHost's
        get_connector_host_name() strips the '@' to produce 'local'; and
        Host.get_certified_data()'s missing-data.json fallback prefixes
        that connector name to produce 'unknown-host-at-local'. All three
        forms are normalized here.
        """
        if isinstance(data, dict):
            data.pop("idle_mode", None)
            # CLEANUP: remove once no host created by a mngr/vnc-frame build of 2026-10-17 remains;
            # those builds wrote this key into data.json.
            data.pop("is_published_endpoints_repicked_on_start", None)
            now = datetime.now(timezone.utc)
            if "created_at" not in data:
                data["created_at"] = now - timedelta(weeks=1)
            if "updated_at" not in data:
                data["updated_at"] = now - timedelta(days=1)
            # Normalize the local host's many internal spellings to the canonical 'localhost'.
            host_name = data.get("host_name")
            if isinstance(host_name, str) and host_name in ("@local", "local", "unknown-host-at-local"):
                data["host_name"] = "localhost"
        return data

    @computed_field
    @cached_property
    def idle_mode(self) -> IdleMode:
        """Derived from activity_sources."""
        return get_idle_mode_for_activity_sources(self.activity_sources)

    max_host_age: int | None = Field(
        default=None,
        description="Maximum host age in seconds from boot before shutdown (used by providers with hard timeouts)",
    )
    plugin: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Plugin-specific certified data indexed by plugin name",
    )
    image: str | None = Field(
        default=None,
        description="Image reference used to create the host",
    )
    generated_work_dirs: tuple[str, ...] = Field(
        default_factory=tuple,
        description="List of work directories that were generated by mngr for agents on this host",
    )
    generated_source_dirs: tuple[str, ...] = Field(
        default_factory=tuple,
        description=(
            "Source repositories generated by mngr (e.g. git clones created from --source <url>). "
            "Tracked separately from generated_work_dirs because they back one or more worktrees "
            "rather than being an agent's work_dir themselves."
        ),
    )
    host_id: str = Field(description="Unique identifier for the host")
    host_name: str = Field(description="Human-readable name")
    user_tags: dict[str, str] = Field(default_factory=dict, description="User-defined tags")
    snapshots: list[SnapshotRecord] = Field(default_factory=list, description="List of snapshots")
    tmux_session_prefix: str | None = Field(
        default=None,
        description="Prefix for tmux session names on this host (e.g., 'mngr-'). Used by the activity watcher to detect when no agents are running.",
    )
    stop_reason: str | None = Field(
        default=None,
        description="Reason for last shutdown: 'PAUSED' (idle), 'STOPPED' (user requested or all agents exited), or None (crashed)",
    )
    failure_reason: str | None = Field(
        default=None,
        description="Reason for failure if the host failed during creation",
    )
    build_log: str | None = Field(
        default=None,
        description="Build log output if the host failed during creation",
    )
    published_endpoints: tuple[PublishedEndpoint, ...] = Field(
        default=(),
        description=(
            "Where each port the host was created with --publish is reachable from the mngr client that "
            "created it; kept beside the SSH info so a stopped host still reports what it publishes once started"
        ),
    )


class SnapshotInfo(FrozenModel):
    """Information about a snapshot."""

    id: SnapshotId = Field(description="Unique identifier for the snapshot")
    name: SnapshotName = Field(description="Human-readable name")
    created_at: datetime = Field(description="When the snapshot was created")
    size_bytes: int | None = Field(
        default=None,
        description="Size in bytes (None if provider doesn't report size)",
    )
    recency_idx: int = Field(
        default=0,
        description="Snapshot recency within host (0 = most recent, incrementing for older snapshots)",
    )


class FileType(UpperCaseStrEnum):
    """Type of a filesystem entry in a directory listing.

    The full set of POSIX entry types. Producers populate this to the fidelity
    their source allows: a host (``OuterHost.list_directory``) classifies the
    real ``stat`` mode and can report any of these values, while a bare
    :class:`~imbue.mngr.interfaces.volume.Volume` typically only distinguishes
    ``FILE`` from ``DIRECTORY`` (e.g. Modal's volume API exposes nothing finer),
    so a volume-backed listing only ever yields those two.
    """

    FILE = auto()
    DIRECTORY = auto()
    SYMLINK = auto()
    PIPE = auto()
    SOCKET = auto()
    BLOCK = auto()
    CHARACTER = auto()
    OTHER = auto()

    @classmethod
    def from_stat_mode(cls, mode: int) -> "FileType":
        """Classify a ``stat``/``lstat`` ``st_mode`` into a :class:`FileType`.

        Matches on the file-type bits (``S_IFMT``) against the seven standard
        POSIX types. Symlinks are reported as ``SYMLINK`` (callers should
        ``lstat`` so a symlink is classified by its own mode rather than its
        target's). ``OTHER`` is reached only for non-standard type bits mngr
        never creates -- e.g. a Solaris door/event-port or a BSD whiteout -- or
        a mode with no recognized type bits.
        """
        match stat.S_IFMT(mode):
            case stat.S_IFDIR:
                return cls.DIRECTORY
            case stat.S_IFLNK:
                return cls.SYMLINK
            case stat.S_IFREG:
                return cls.FILE
            case stat.S_IFIFO:
                return cls.PIPE
            case stat.S_IFSOCK:
                return cls.SOCKET
            case stat.S_IFBLK:
                return cls.BLOCK
            case stat.S_IFCHR:
                return cls.CHARACTER
            case _:
                return cls.OTHER


class VolumeFile(FrozenModel):
    """An entry from a directory listing (on a volume or a host filesystem).

    Despite the historical name, this is the shared listing-entry type returned
    by every :class:`~imbue.mngr.interfaces.host.HostFileReadInterface`
    ``list_directory`` implementation, not just bare volumes.
    """

    path: str = Field(description="Path of the entry within the volume")
    file_type: FileType = Field(description="The kind of filesystem entry (file, directory, symlink, ...)")
    mtime: int = Field(description="Last modification time as Unix timestamp")
    size: int = Field(description="Size in bytes")
    permissions: str | None = Field(
        default=None,
        description=(
            "Permissions string (e.g. ``-rw-r--r--``) when the source can report it. "
            "Hosts populate this from the entry's stat mode; bare volumes leave it None."
        ),
    )


class FileTailRead(FrozenModel):
    """A file's bytes from an offset to EOF, with the file's size as seen by the same read."""

    file_size: int = Field(description="Size in bytes of the file at read time")
    content: bytes = Field(description="The file's bytes from the requested offset to EOF (empty at/past EOF)")


class VolumeInfo(FrozenModel):
    """Information about a volume."""

    volume_id: VolumeId = Field(description="Unique identifier")
    name: str = Field(description="Human-readable name")
    size_bytes: int = Field(description="Size in bytes")
    created_at: datetime | None = Field(
        default=None, description="Creation timestamp (None if provider doesn't report it)"
    )
    host_id: HostId | None = Field(default=None, description="Associated host, if any")
    tags: dict[str, str] = Field(default_factory=dict, description="Provider tags")


class SizeBytes(NonNegativeInt):
    """Size in bytes. Must be >= 0."""


class WorkDirInfo(FrozenModel):
    """Information about a work directory to be cleaned."""

    path: Path = Field(description="Path to the work directory")
    size_bytes: SizeBytes = Field(default=SizeBytes(0), description="Size in bytes")
    host_id: HostId = Field(description="Host ID this work dir belongs to")
    provider_name: ProviderInstanceName = Field(description="Provider that owns the host")
    is_local: bool = Field(description="Whether this resource is on the local host")
    created_at: datetime = Field(description="When the work directory was created")


class LogFileInfo(FrozenModel):
    """Information about a log file to be cleaned."""

    path: Path = Field(description="Path to the log file")
    size_bytes: SizeBytes = Field(default=SizeBytes(0), description="Size in bytes")
    created_at: datetime = Field(description="When the log file was created")


class BuildCacheInfo(FrozenModel):
    """Information about a build cache entry to be cleaned."""

    path: Path = Field(description="Path to the build cache directory")
    size_bytes: SizeBytes = Field(default=SizeBytes(0), description="Size in bytes")
    created_at: datetime = Field(description="When the cache entry was created")


class ProviderResourceInfo(FrozenModel):
    """An orphaned provider-level cloud resource reclaimed (or reclaimable) during GC.

    Generic across providers: a provider-managed resource not attached to any live
    host that is safe to reclaim -- e.g. an Azure NIC or public IP left behind by a
    VM create that failed after the NIC/IP were provisioned. ``kind`` is a
    provider-defined, display-only label (e.g. ``"network_interface"``).
    """

    provider_name: ProviderInstanceName = Field(description="Provider that owns the resource")
    kind: str = Field(description="Provider-defined resource kind, e.g. 'network_interface' or 'public_ip'")
    name: str = Field(description="Provider resource name or id")


class HostDetails(FrozenModel):
    """Full host information collected by connecting to the host.

    Note for anyone adding fields: `dict[...]`-typed fields here are treated
    as *schemaless* by the CEL filter / sort code path (missing keys evaluate
    to a clean False rather than warning per agent), via the auto-derived
    `_AGENT_SCHEMALESS_PATHS` in `imbue.mngr.api.list`. If you add a dict
    field whose keys are actually schemaful and typos should still warn,
    that's a new case that needs an explicit opt-out -- flag it.
    """

    id: HostId = Field(description="Host ID")
    name: str = Field(description="Host name")
    provider_name: ProviderInstanceName = Field(description="Provider that owns the host")

    # Extended fields (all optional)
    state: HostState | None = Field(default=None, description="Current host state (RUNNING, STOPPED, etc.)")
    image: str | None = Field(default=None, description="Host image (Docker image name, Modal image ID, etc.)")
    tags: dict[str, str] = Field(default_factory=dict, description="Metadata tags for the host")
    boot_time: datetime | None = Field(default=None, description="When the host was last started")
    uptime_seconds: float | None = Field(default=None, description="How long the host has been running")
    resource: HostResources | None = Field(default=None, description="Resource limits for the host")
    ssh: SSHInfo | None = Field(default=None, description="SSH access details (remote hosts only)")
    published_endpoints: list[PublishedEndpoint] = Field(
        default_factory=list,
        description="Where each port the host was created with --publish is reachable from this client",
    )
    snapshots: list[SnapshotInfo] = Field(default_factory=list, description="List of available snapshots")
    is_locked: bool | None = Field(
        default=None,
        description="Whether the host is currently locked for an operation",
    )
    locked_time: datetime | None = Field(default=None, description="When the host was locked")
    plugin: dict[str, Any] = Field(default_factory=dict, description="Plugin-defined fields")
    ssh_activity_time: datetime | None = Field(
        default=None,
        description="Last SSH activity time (from host-level activity/ssh file mtime)",
    )
    failure_reason: str | None = Field(
        default=None,
        description="Reason for failure if the host failed during creation",
    )

    @cached_property
    def address(self) -> HostAddress:
        return HostAddress(host=HostName(self.name), provider=self.provider_name)


class AgentDetails(FrozenModel):
    """Full agent information collected by connecting to the host.

    This combines certified and reported data from the agent with host information.

    Note for anyone adding fields: `dict[...]`-typed fields here (and on the
    nested `HostDetails`) are treated as *schemaless* by the CEL filter / sort
    code path -- missing keys evaluate to a clean False rather than warning
    per agent. The set is auto-derived from this type via
    `_AGENT_SCHEMALESS_PATHS` in `imbue.mngr.api.list`, so adding a new dict
    field opts it into tolerance automatically. If you add a dict field whose
    keys are actually schemaful and typos should still warn, that's a new
    case that needs an explicit opt-out -- flag it.
    """

    resource_type: Literal["agent"] = "agent"
    id: AgentId = Field(description="Agent ID")
    name: AgentName = Field(description="Agent name")
    type: str = Field(description="Agent type (claude, codex, etc.)")
    command: CommandString = Field(description="Command used to start the agent")
    work_dir: Path = Field(description="Working directory")
    initial_branch: str | None = Field(
        description=(
            "Git branch mngr placed this agent's work_dir on at creation, whether it created the "
            "branch or checked out one that already existed. Read back from the work_dir after "
            "checkout, so it is None when the work_dir ended up on no branch at all (--branch "
            "accepts any checkout target, and a commit or tag detaches). Recorded at create time "
            "and not re-read, so an agent that checks out a different branch itself is not "
            "reflected here; None for transfer modes that involve no git (none, rsync)."
        )
    )
    create_time: datetime = Field(description="Creation timestamp")
    start_on_boot: bool = Field(description="Whether agent starts on host boot")

    state: AgentLifecycleState = Field(
        description="Agent lifecycle state (STOPPED/RUNNING/RUNNING_BACKGROUND/WAITING/REPLACED/RUNNING_UNKNOWN_AGENT_TYPE/DONE/UNKNOWN)"
    )
    pid: int | None = Field(
        default=None,
        description=(
            "PID of the agent's main process (e.g. claude) in its host's PID namespace, "
            "populated when the agent is running; None for stopped agents. Only watchable "
            "in-process (e.g. via psutil) when the host is the local machine (its provider "
            "is 'local')."
        ),
    )
    background_tasks: tuple[BackgroundTask, ...] = Field(
        default=(),
        description=(
            "The background tasks the agent left running after its turn, each with its name, kind, "
            "native_type, started_at and last_seen_at. Non-empty exactly where the state is RUNNING_BACKGROUND"
        ),
    )
    turn_end: TurnEnd | None = Field(
        default=None,
        description=(
            "How and when the agent's last turn ended: its kind (COMPLETED, FAILED or INTERRUPTED), native_type "
            "(the harness's own word, e.g. an API error name) and ended_at. None while a turn is open, when the "
            "agent's harness records no turn end, for an agent created before mngr recorded it, and for an agent "
            "whose host is offline"
        ),
    )
    url: str | None = Field(default=None, description="Agent URL (reported)")
    session_title: str | None = Field(
        default=None,
        description=(
            "The title the agent's harness shows for its session, as the harness reported it, cut to its first "
            f"{SESSION_TITLE_MAX_LENGTH} characters and with control characters replaced: a title the harness "
            "generated, or a name the user gave the session inside the harness. None "
            "until the harness reports one, for an agent created before mngr recorded it, and for an agent whose host "
            "is offline"
        ),
    )
    start_time: datetime | None = Field(default=None, description="Last start time (reported)")
    runtime_seconds: float | None = Field(default=None, description="Runtime in seconds")
    user_activity_time: datetime | None = Field(default=None, description="Last user activity (reported)")
    agent_activity_time: datetime | None = Field(default=None, description="Last agent activity (reported)")
    idle_seconds: float | None = Field(default=None, description="Idle time in seconds")
    idle_mode: str | None = Field(default=None, description="Idle detection mode")
    idle_timeout_seconds: int | None = Field(default=None, description="Idle timeout in seconds")
    activity_sources: tuple[str, ...] | None = Field(
        default=None, description="Activity sources used for idle detection"
    )

    labels: dict[str, str] = Field(default_factory=dict, description="Agent labels (key-value pairs)")

    host: HostDetails = Field(description="Host information")

    plugin: dict[str, Any] = Field(default_factory=dict, description="Plugin-specific fields")

    # CLEANUP: drop this validator, its tests and the spec sentence about it once no workspace updates in place from minds-v0.10.1 to v0.10.4, which wrote `leases`.
    @model_validator(mode="before")
    @classmethod
    def _drop_retired_leases_key(cls, data: Any) -> Any:
        if isinstance(data, dict) and "leases" in data:
            return {key: value for key, value in data.items() if key != "leases"}
        return data

    @cached_property
    def address(self) -> AgentAddress:
        return AgentAddress(agent=self.id, host=self.host.address)


class RelativePath(PurePosixPath):
    """A path that must be relative (not absolute).

    Inherits from PurePosixPath to provide full path manipulation capabilities.
    Uses POSIX path semantics since agent paths are always on remote Linux hosts.
    """

    def __new__(cls, *args: str | Path) -> "RelativePath":
        path_str = str(PurePosixPath(*args))
        if path_str.startswith("/"):
            raise InvalidRelativePathError(path_str)
        return super().__new__(cls, *args)

    @classmethod
    def _validate(cls, value: Any) -> "RelativePath":
        """Validate and convert input to RelativePath."""
        if isinstance(value, cls):
            return value
        if isinstance(value, (str, Path, PurePosixPath)):
            return cls(value)
        raise ParseSpecError(f"Expected str, Path, or RelativePath, got {type(value)}")

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.to_string_ser_schema(),
        )


class FileTransferSpec(FrozenModel):
    """Specification for a file transfer during agent provisioning.

    Used by plugins to declare files that should be copied from the local machine
    to the agent work_dir before other provisioning steps run.

    Note: Currently only supports individual files, not directories.
    """

    local_path: Path = Field(description="Path to the file on the local machine")
    agent_path: RelativePath = Field(
        description="Destination path on the agent host. Must be a relative path (relative to work_dir)"
    )
    is_required: bool = Field(
        description="If True, provisioning fails if local file doesn't exist. If False, skipped if missing."
    )


class HarnessFileSpec(FrozenModel):
    """A file a harness's mngr integration writes into an agent: its text and its mode."""

    content: str = Field(description="The file's text")
    mode: str = Field(description="The file's permission bits as an octal string, such as 0755")


class HostLifecycleOptions(FrozenModel):
    """Lifecycle and idle detection options for the host.

    These options control when a host is considered idle and should be shut down.
    All fields are optional; when None, provider defaults are used.
    """

    idle_timeout_seconds: int | None = Field(
        default=None,
        description="Shutdown after idle for N seconds (None for provider default)",
    )
    idle_mode: IdleMode | None = Field(
        default=None,
        description="When to consider host idle (None for provider default)",
    )
    activity_sources: tuple[ActivitySource, ...] | None = Field(
        default=None,
        description="Activity sources for idle detection (None for provider default)",
    )

    def to_activity_config(
        self,
        default_idle_timeout_seconds: int,
        default_idle_mode: IdleMode,
        default_activity_sources: tuple[ActivitySource, ...],
    ) -> ActivityConfig:
        """Convert to ActivityConfig, using provided defaults for None values.

        When activity_sources is not explicitly provided, it is derived from the
        resolved idle_mode using ACTIVITY_SOURCES_BY_IDLE_MODE. This ensures
        that specifying --idle-mode boot results in only BOOT activity being monitored,
        without needing to also explicitly specify --activity-sources boot.
        """
        resolved_idle_mode = self.idle_mode if self.idle_mode is not None else default_idle_mode

        if self.activity_sources is not None:
            resolved_activity_sources = self.activity_sources
        else:
            resolved_activity_sources = ACTIVITY_SOURCES_BY_IDLE_MODE[resolved_idle_mode]

        return ActivityConfig(
            idle_timeout_seconds=self.idle_timeout_seconds
            if self.idle_timeout_seconds is not None
            else default_idle_timeout_seconds,
            activity_sources=resolved_activity_sources,
        )


class HostAgentsRead(FrozenModel):
    """What one live (or offline-fallback) read of a host answers: its agents and how to reach it."""

    agents: tuple[DiscoveredAgent, ...] = Field(description="The host's agents")
    ssh_info: SSHInfo | None = Field(description="The host's SSH endpoint, or None when it has none to offer")
    published_endpoints: tuple[PublishedEndpoint, ...] = Field(
        default=(), description="Where the host's published ports are reachable; empty when it has none"
    )


class BoundedHostRead(FrozenModel):
    """One host's read in a per-host-bounded discovery poll."""

    host: DiscoveredHost = Field(description="The host as this read found it")
    agents: tuple[DiscoveredAgent, ...] = Field(description="The host's agents")
    ssh_info: SSHInfo | None = Field(description="The host's SSH endpoint, or None when it has none to offer")
    published_endpoints: tuple[PublishedEndpoint, ...] = Field(
        default=(), description="Where the host's published ports are reachable; empty when it has none"
    )


class BoundedProviderDiscoveryResult(FrozenModel):
    """Result of a per-host-bounded provider discovery poll.

    ``hosts`` and ``agents`` are the items that were read within their per-host
    sub-provider timeout. ``unknown_host_ids`` / ``unknown_agent_ids`` mark items
    whose individual read exceeded that timeout: they are omitted from ``hosts`` /
    ``agents`` and surfaced as explicitly unknown (distinct from being destroyed,
    which is an absence, and from a fully-errored provider). Consumers retain an
    unknown item's previously-known state rather than dropping it.
    """

    hosts: tuple[DiscoveredHost, ...] = Field(description="Hosts read within the per-host timeout")
    agents: tuple[DiscoveredAgent, ...] = Field(description="Agents read within the per-host timeout")
    # Per-host SSH info the streaming discovery poller re-emits as ``HOST_SSH_INFO`` events.
    # A remote provider that knows a host's SSH endpoint at discovery time populates this so
    # consumers that tunnel to the host (e.g. the minds system_interface forward) get the
    # endpoint from the streaming path, not only from an occasional full ``mngr list``. Empty
    # for providers that surface no SSH info (local hosts, or providers that don't populate it).
    host_ssh_infos: tuple[tuple[HostId, SSHInfo], ...] = Field(
        default=(), description="Per-host SSH info to emit as HOST_SSH_INFO events"
    )
    host_published_endpoints: tuple[tuple[HostId, tuple[PublishedEndpoint, ...]], ...] = Field(
        default=(),
        description="Per-host published endpoints, emitted beside the host's SSH info in its HOST_SSH_INFO event",
    )
    unknown_host_ids: tuple[HostId, ...] = Field(
        default=(), description="Hosts whose read exceeded the per-host timeout (state explicitly unknown)"
    )
    unknown_agent_ids: tuple[AgentId, ...] = Field(
        default=(), description="Agents whose read exceeded the per-agent timeout (state explicitly unknown)"
    )
