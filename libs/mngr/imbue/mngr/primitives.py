import re
from datetime import datetime
from enum import auto
from pathlib import Path
from typing import Any
from typing import Final
from typing import Mapping
from typing import Self
from typing import Sequence

from pydantic import ConfigDict
from pydantic import Field
from pydantic import GetCoreSchemaHandler
from pydantic import ValidationError
from pydantic import model_validator
from pydantic_core import CoreSchema
from pydantic_core import core_schema

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.ids import RandomId
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import PositiveInt

# Hostname at which a container reaches its outer host (the machine running its
# docker daemon). Docker's conventional name for the host: Docker Desktop
# resolves it natively, and on Linux a container created with
# ``--add-host host.docker.internal:host-gateway`` resolves it to the daemon's
# bridge address. Shared by the provider that creates containers with that
# mapping and the plugins that bind outer-host services at the bridge address.
OUTER_HOST_HOSTNAME_IN_CONTAINER: Final[str] = "host.docker.internal"


class DockerBuilder(UpperCaseStrEnum):
    """Image builder backend used by the docker provider.

    DOCKER selects native ``docker build``. DEPOT selects ``depot build --load``,
    which uses depot.dev's remote builders with shared layer cache and bypasses
    Docker Hub anonymous pull rate limits.
    """

    DOCKER = auto()
    DEPOT = auto()


class DockerCpuCount(PositiveInt):
    """Whole CPUs a docker container is capped at (``docker run --cpus``). Must be > 0."""


class InvalidByteSizeError(ValueError):
    pass


class InvalidDockerMemorySizeError(InvalidByteSizeError):
    pass


# The byte-size grammar of go-units ``RAMInBytes``, which both docker
# (``--memory``) and lima (``memory``, ``disk``, ``limactl disk --size``) take: a
# number, an optional unit letter (binary multiples), and an optional ``b`` /
# ``ib`` suffix.
_BYTE_SIZE_RE = re.compile(r"^(?P<number>\d+(?:\.\d+)?) ?(?P<unit>[kKmMgGtTpP])?(?:[iI]?[bB])?$")

_BYTE_SIZE_UNIT_MULTIPLIERS: Final[Mapping[str, int]] = {
    "": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
    "p": 1024**5,
}


class ByteSize(NonEmptyStr):
    """A byte size in go-units spelling (``512m``, ``4g``, ``4GiB``, ``4096``), kept exactly as written."""

    def __new__(cls, value: str) -> Self:
        stripped = value.strip()
        if _BYTE_SIZE_RE.match(stripped) is None:
            raise InvalidByteSizeError(f"{cls.__name__} must be a size such as '512m' or '4GiB': '{value}'")
        return super().__new__(cls, stripped)

    @property
    def size_bytes(self) -> int:
        match = _BYTE_SIZE_RE.match(self)
        assert match is not None
        unit = (match.group("unit") or "").lower()
        return int(float(match.group("number")) * _BYTE_SIZE_UNIT_MULTIPLIERS[unit])

    @property
    def size_gb(self) -> float:
        return self.size_bytes / 1024**3


class DockerMemorySize(ByteSize):
    """A memory size in docker's own spelling (``512m``, ``4g``, ``4GiB``, ``4096``), as ``docker run --memory`` takes it."""

    def __new__(cls, value: str) -> Self:
        try:
            return super().__new__(cls, value)
        except InvalidByteSizeError as e:
            raise InvalidDockerMemorySizeError(str(e)) from e


class AgentNameStyle(UpperCaseStrEnum):
    """Style for auto-generated agent names."""

    COOLNAME = auto()
    ENGLISH = auto()
    FANTASY = auto()
    SCIFI = auto()
    PAINTERS = auto()
    AUTHORS = auto()
    ARTISTS = auto()
    MUSICIANS = auto()
    ANIMALS = auto()
    SCIENTISTS = auto()
    DEMONS = auto()


class HostNameStyle(UpperCaseStrEnum):
    """Style for auto-generated host names."""

    COOLNAME = auto()
    ASTRONOMY = auto()
    PLACES = auto()
    CITIES = auto()
    FANTASY = auto()
    SCIFI = auto()
    PAINTERS = auto()
    AUTHORS = auto()
    ARTISTS = auto()
    MUSICIANS = auto()
    SCIENTISTS = auto()


class LogLevel(UpperCaseStrEnum):
    """Log verbosity level."""

    TRACE = auto()
    DEBUG = auto()
    BUILD = auto()
    INFO = auto()
    WARN = auto()
    ERROR = auto()
    NONE = auto()


class IdleMode(UpperCaseStrEnum):
    """Mode for determining when host is considered idle."""

    IO = auto()
    USER = auto()
    AGENT = auto()
    SSH = auto()
    CREATE = auto()
    BOOT = auto()
    START = auto()
    RUN = auto()
    CUSTOM = auto()
    DISABLED = auto()


class TmuxWindowSize(UpperCaseStrEnum):
    """Resize policy for an agent's tmux window (tmux ``window-size`` option).

    The lowercase of each value is exactly the token tmux accepts. ``MANUAL``
    pins the window to its configured size and never auto-resizes to attached
    clients; ``LATEST`` (tmux's own default) sizes to the most recent client;
    ``LARGEST`` / ``SMALLEST`` size to the largest / smallest attached client.
    """

    MANUAL = auto()
    LATEST = auto()
    LARGEST = auto()
    SMALLEST = auto()


class TmuxWidth(PositiveInt):
    """Width, in columns, of an agent's tmux window. Must be > 0."""

    ...


class TmuxHeight(PositiveInt):
    """Height, in rows, of an agent's tmux window. Must be > 0."""

    ...


class ActivitySource(UpperCaseStrEnum):
    """Sources of activity for idle detection.

    Each source is a clock: a file at ``activity/<source>``, host-level or per-agent, whose
    mtime is the activity time and whose contents no reader parses. The host's idle watcher
    stops the host once the newest enabled clock falls behind by ``idle_timeout_seconds``, so a
    clock that stops being refreshed reads as idleness.

    ``AGENT`` is refreshed by the agent's own harness loop, which makes it a view of that
    loop's notion of the agent working rather than a direct observation of it.
    """

    CREATE = auto()
    BOOT = auto()
    START = auto()
    SSH = auto()
    PROCESS = auto()
    AGENT = auto()
    USER = auto()


class BootstrapMode(UpperCaseStrEnum):
    """Bootstrap behavior for missing tools."""

    SILENT = auto()
    WARN = auto()
    FAIL = auto()


class LifecycleHook(UpperCaseStrEnum):
    """Available lifecycle hooks."""

    INITIALIZE = auto()
    ON_CREATE = auto()
    UPDATE_CONTENT = auto()
    POST_CREATE = auto()
    POST_START = auto()
    POST_ATTACH = auto()


class CreatePhase(UpperCaseStrEnum):
    """The skeleton phases of ``mngr create``, in the order they run.

    Each phase is reported as a progress step whose id is the lowercase member
    name (``creating_host``); providers report their own finer steps under the
    phase that contains them, with ids namespaced by backend (``docker.build``).
    Phases that do not apply to a given create (an existing host needs no
    ``CREATING_HOST``) are left out of the announced plan rather than reported
    as instantly complete.
    """

    PREPARING = auto()
    CREATING_HOST = auto()
    SETTING_UP_HOST = auto()
    TRANSFERRING_PROJECT = auto()
    PROVISIONING = auto()
    STARTING_AGENT = auto()

    @property
    def step_id(self) -> "ProgressStepId":
        return ProgressStepId(self.value.lower())


class InvalidProgressStepIdError(ValueError):
    pass


_PROGRESS_STEP_ID_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")


class ProgressStepId(NonEmptyStr):
    """Identifier of one progress step: dotted lowercase words such as ``creating_host`` or ``docker.build``.

    Consumers key learned durations and captions by this id, so it must be
    stable across releases for the same unit of work; the human label that
    accompanies it in every progress event is free to change.
    """

    def __new__(cls, value: str) -> Self:
        if _PROGRESS_STEP_ID_RE.match(value) is None:
            raise InvalidProgressStepIdError(
                f"{cls.__name__} must be dotted lowercase words such as 'docker.build': '{value}'"
            )
        return super().__new__(cls, value)


class OutputFormat(UpperCaseStrEnum):
    """Output format mode."""

    HUMAN = auto()
    JSON = auto()
    JSONL = auto()


class ErrorBehavior(UpperCaseStrEnum):
    """Behavior when encountering errors during operations."""

    ABORT = auto()
    CONTINUE = auto()


class CleanupAction(UpperCaseStrEnum):
    """Action to perform on selected agents during cleanup."""

    DESTROY = auto()
    STOP = auto()


class TransferMode(UpperCaseStrEnum):
    """How to transfer the project into the agent's work directory.

    NONE: Run in-place, no transfer.
    RSYNC: Transfer files via rsync (non-git projects only).
    GIT_MIRROR: Push all local branches and tags via git (git projects, works locally and remotely).
    GIT_WORKTREE: Create a git worktree (git projects, local agents only).
    """

    NONE = auto()
    RSYNC = auto()
    GIT_MIRROR = auto()
    GIT_WORKTREE = auto()


class UncommittedChangesMode(UpperCaseStrEnum):
    """Mode for handling uncommitted changes in the destination during sync operations."""

    STASH = auto()
    CLOBBER = auto()
    MERGE = auto()
    FAIL = auto()


class SyncDirection(UpperCaseStrEnum):
    """Direction for file synchronization in pair mode."""

    FORWARD = auto()
    REVERSE = auto()
    BOTH = auto()


class ConflictMode(UpperCaseStrEnum):
    """Conflict resolution mode for pair mode sync."""

    NEWER = auto()
    SOURCE = auto()
    TARGET = auto()
    ASK = auto()


class PluginTier(UpperCaseStrEnum):
    """Whether a plugin works standalone or depends on another plugin.

    INDEPENDENT: works out of the box (may have a signal for binary detection).
    DEPENDENT: requires another plugin's signal to be relevant (e.g.,
               fixme_fairy depends on claude).
    """

    INDEPENDENT = auto()
    DEPENDENT = auto()


class PluginKind(UpperCaseStrEnum):
    """What category of mngr extension a plugin provides.

    Shared by the install-hint helper and (when it lands) the
    ``mngr plugin list --kind`` CLI filter. Member names match the
    project's user-facing vocabulary; convert kebab-case CLI strings
    (``agent-type``, ``provider``) at the CLI boundary.
    """

    AGENT_TYPE = auto()
    PROVIDER = auto()


class HostState(UpperCaseStrEnum):
    """The lifecycle state of a host."""

    BUILDING = auto()
    STARTING = auto()
    # The host is up per the provider's liveness read. This does NOT assert that we connected to the
    # host's inner sshd or otherwise observed it from the inside: a provider that reads liveness
    # out-of-band (docker from the daemon's container status, imbue_cloud from an outer-host
    # `docker exec`) reports RUNNING with no inner-SSH round-trip. A path that *attempts* the inside
    # and cannot get in reports UNKNOWN, not RUNNING (see below).
    RUNNING = auto()
    STOPPING = auto()
    STOPPED = auto()
    PAUSED = auto()
    CRASHED = auto()
    FAILED = auto()
    DESTROYED = auto()
    # Our access credential was rejected, or the host's sshd could not be verified, when connecting:
    # observation of the host is impossible and retrying/restarting through the same path cannot
    # help. Two producers: imbue_cloud's outer SSH rejecting this machine's key (a restart routes
    # through the same rejected key), and the generic provider SSH into the host raising a
    # rejected-credential or unverifiable-host-key error (a restart touches neither our known_hosts
    # nor a rejected key). Consumers should treat it as terminal rather than restart-worthy. Distinct
    # from UNKNOWN (could not observe -- including a host observed up but not readable from the
    # inside -- where a restart may well help).
    UNAUTHENTICATED = auto()
    # The host could not be observed well enough to determine its actual state, so mngr does not claim
    # to know what is wrong. Several conditions collapse here: the provider that owns it could not be
    # accessed (emitted by AgentObserver when its provider errored); the provider was reachable but
    # could not reach this specific host (e.g. imbue_cloud's lease-only fallback when a leased host's
    # outer SSH is unreachable); or the host was observed up but we could not read it from the inside
    # (a running container whose inner sshd/exec did not answer, or an inner-SSH connection error).
    # A restart may or may not help; consumers treat it as non-evidence rather than a positive up/down
    # verdict, list it by default, and never GC off it.
    # Distinct from None on HostDetails.state (which means "not observed / not applicable").
    UNKNOWN = auto()


class AgentLifecycleState(UpperCaseStrEnum):
    """The lifecycle state of an agent."""

    STOPPED = auto()
    RUNNING = auto()
    # No turn is open and the agent has at least one background task record.
    RUNNING_BACKGROUND = auto()
    WAITING = auto()
    REPLACED = auto()
    # this happens when an agent is running but our configuration doesn't have an entry for that agent type (e.g. if it was launched remotely or by someone else)
    # without the config, it can be hard to tell whether the agent is still running or not, because we don't know the process name to expect
    RUNNING_UNKNOWN_AGENT_TYPE = auto()
    DONE = auto()
    # A `mngr create` of the agent holds the host lock and has not started the agent's harness process yet.
    STARTING = auto()
    # The agent's actual state could not be observed: e.g. the host's tmux panes and processes could
    # not be read in time (a host too loaded to answer), or AgentObserver's provider failed discovery
    # for a previously-tracked agent (which stays UNKNOWN until it reappears in a snapshot or is
    # explicitly destroyed). Consumers treat it as no evidence either way: never as stopped, and
    # never as running enough to act on.
    UNKNOWN = auto()


# The states that count as running: the agent's pane is held by a live program, not a shell prompt.
RUNNING_AGENT_LIFECYCLE_STATES: Final[frozenset[AgentLifecycleState]] = frozenset(
    {
        AgentLifecycleState.RUNNING,
        AgentLifecycleState.RUNNING_BACKGROUND,
        AgentLifecycleState.WAITING,
        AgentLifecycleState.REPLACED,
        AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE,
    }
)


class LifecycleProbeReading(FrozenModel):
    """What one read of an agent's state saw: its turn marker, background task records, turn_end line, create record and host lock generation."""

    is_active: bool = Field(
        default=False,
        description="Whether the agent's turn marker is present, which is what having a turn open means",
    )
    raw_background_tasks: str = Field(
        default="",
        description="The collected `<name>\\t<first line>` record lines, one per line, still to be parsed",
    )
    raw_turn_end: str = Field(
        default="",
        description="The first line of the agent's turn_end file, still to be parsed; empty when it has none",
    )
    create_lock_generation: int | None = Field(
        default=None,
        description="The generation of the host lock the agent's create holds; None when no create record exists",
    )
    held_lock_generation: int | None = Field(
        default=None,
        description="The host lock's generation, read after a probe found the lock held; None when it was free or not probed",
    )


class InvalidBackgroundTaskError(ValueError):
    """Raised when a background task record has no valid name."""


# What a record's file name may be: no leading dot, and only characters that survive the tab-delimited scan.
BACKGROUND_TASK_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")


class BackgroundTaskKind(UpperCaseStrEnum):
    """mngr's category for a background task."""

    # A command the agent started and left running.
    SHELL = auto()
    # Other agents working on this one's behalf: a subagent, a teammate, a cloud session, a workflow.
    SUBAGENT = auto()
    # A watch that wakes the agent once its condition is met.
    MONITOR = auto()
    # A wake the agent scheduled for itself.
    SCHEDULE = auto()
    # Work the writer placed in no other kind.
    OTHER = auto()


class BackgroundTask(FrozenModel):
    """One background task an agent left running after its turn, as read from its record file."""

    name: str = Field(description="Record file name, e.g. `task-b09b409g6`")
    kind: BackgroundTaskKind = Field(default=BackgroundTaskKind.OTHER, description="mngr's category for the task")
    native_type: str = Field(
        default="",
        description=(
            "The harness's own name for the task type, e.g. `shell` or `cloud session`, with control "
            "characters replaced; empty when the record has none"
        ),
    )
    started_at: datetime | None = Field(
        default=None,
        description="Earliest instant the writer knows the task was running; None when the record does not say",
    )
    last_seen_at: datetime | None = Field(
        default=None,
        description="Instant the harness last listed the task as running; None when the record does not say",
    )

    @model_validator(mode="after")
    def _check_is_named(self) -> Self:
        if BACKGROUND_TASK_NAME_PATTERN.match(self.name) is None:
            raise InvalidBackgroundTaskError(
                f"Background task record name {self.name!r} must match {BACKGROUND_TASK_NAME_PATTERN.pattern}"
            )
        return self

    def __str__(self) -> str:
        return self.name


class TurnEndKind(UpperCaseStrEnum):
    """How an agent's turn ended."""

    # The agent handed the turn back itself.
    COMPLETED = auto()
    # The turn ended because something went wrong, e.g. an API error.
    FAILED = auto()
    # The turn was stopped before it finished, by a person, a program, a hook or a harness limit.
    INTERRUPTED = auto()


class TurnEnd(FrozenModel):
    """How and when an agent's last turn ended, as read from its ``turn_end`` file."""

    kind: TurnEndKind = Field(description="How the turn ended")
    native_type: str = Field(
        default="",
        description=(
            "The harness's own word for how the turn ended, e.g. `model_not_found`, with control characters "
            "replaced; empty when the file has none"
        ),
    )
    ended_at: datetime = Field(description="Instant mngr recorded the turn's end")

    def __str__(self) -> str:
        return self.kind.value


class LifecycleProbeResult(FrozenModel):
    """An agent's lifecycle state, main process PID, background tasks and turn end, from a single probe."""

    state: AgentLifecycleState = Field(description="Agent lifecycle state")
    pid: int | None = Field(
        default=None,
        description=(
            "PID of the agent's running main process (e.g. claude) in its host's PID "
            "namespace, populated when the agent is RUNNING, RUNNING_BACKGROUND or WAITING. "
            "Only watchable in-process (e.g. via psutil) when the probed host is the local machine."
        ),
    )
    background_tasks: tuple[BackgroundTask, ...] = Field(
        default=(),
        description=(
            "The agent's background task records, in the order read; non-empty exactly where the state "
            "is RUNNING_BACKGROUND"
        ),
    )
    turn_end: TurnEnd | None = Field(
        default=None,
        description="How and when the agent's last turn ended; None while a turn is open or when nothing recorded it",
    )


class WaitingReason(UpperCaseStrEnum):
    """Why an agent's turn is not progressing, as agent plugins report it in the ``waiting_reason`` field."""

    # Blocked on a tool-approval dialog, waiting for the user to respond.
    PERMISSIONS = auto()
    # The turn is complete; nothing further happens until something wakes the agent.
    END_OF_TURN = auto()


class AgentId(RandomId):
    """Identifier for an agent, unique per host (NOT globally).

    An agent id is the agent's stable logical identity. The same id may exist
    on multiple hosts at once -- e.g. while an agent is being migrated between
    hosts -- so code that aggregates agents across hosts must key on the
    ``(host_id, agent_id)`` pair (see :class:`AgentInstanceKey`), never on the
    bare agent id.
    """

    PREFIX = "agent"


class HostId(RandomId):
    """Unique identifier for a host."""

    PREFIX = "host"


class InvalidAgentInstanceKey(ValueError):
    pass


class AgentInstanceKey(NonEmptyStr):
    """``<agent_id>@<host_id>``: the coordinate of one concrete agent instance.

    Agent ids are unique per host, not globally, so anything that aggregates
    agents across hosts must key on this pair rather than the bare agent id.
    The string form doubles as a CLI address (``mngr event <agent_id>@<host_id>``
    parses through the normal address grammar), so an instance key is always
    directly actionable.
    """

    def __new__(cls, value: str) -> Self:
        agent_part, separator, host_part = value.partition("@")
        if not separator or not agent_part or not host_part:
            raise InvalidAgentInstanceKey(f"{cls.__name__} must have the form '<agent_id>@<host_id>': '{value}'")
        # Validate both parts eagerly so a constructed key can never fail later
        # on its agent_id / host_id property accesses.
        try:
            AgentId(agent_part)
            HostId(host_part)
        except InvalidRandomIdError as e:
            raise InvalidAgentInstanceKey(
                f"{cls.__name__} must have the form '<agent_id>@<host_id>': '{value}' ({e})"
            ) from e
        return super().__new__(cls, value)

    @classmethod
    def build(cls, agent_id: "AgentId", host_id: "HostId") -> "AgentInstanceKey":
        return cls(f"{agent_id}@{host_id}")

    @property
    def agent_id(self) -> "AgentId":
        return AgentId(self.partition("@")[0])

    @property
    def host_id(self) -> "HostId":
        return HostId(self.partition("@")[2])


class SnapshotId(NonEmptyStr):
    """Unique identifier for a snapshot."""


class VolumeId(RandomId):
    """Unique identifier for a volume."""

    PREFIX = "vol"


class InvalidName(ValueError):
    pass


_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*[a-zA-Z0-9]$|^[a-zA-Z0-9]$")


class SafeName(NonEmptyStr):
    """Base type for human-readable names used in filesystem paths and shell commands.

    Must be alphanumeric with dashes and underscores allowed in the middle, must not start
    or end with a dash. This is enforced because these names appear in
    filesystem paths, tmux session names, and other contexts where special
    characters like ``/`` would break things.
    """

    def __new__(cls, value: str) -> Self:
        value = value.strip()
        if not _SAFE_NAME_RE.match(value):
            raise InvalidName(
                f"{cls.__name__} must be alphanumeric (with dashes and underscores allowed in the middle): '{value}'"
            )
        return super().__new__(cls, value)


class ProviderInstanceName(SafeName):
    """Name of a provider instance."""


LOCAL_PROVIDER_NAME: Final[ProviderInstanceName] = ProviderInstanceName("local")

DEFAULT_BRANCH_PREFIX: Final[str] = "mngr/"


def default_branch_name(agent_name: "AgentName", prefix: str = DEFAULT_BRANCH_PREFIX) -> str:
    """Build the default branch name for an agent."""
    return f"{prefix}{agent_name}"


class ProviderBackendName(SafeName):
    """Name of a provider backend."""


class AgentName(SafeName):
    """Human-readable name for an agent."""


# The hard upper bound on a host name. Chosen as the DNS-label / typical
# hostname-component limit so a host name is always safe to embed in
# provider-side identifiers (Lima instance names, Docker resource names, cloud
# tags). This is deliberately generous: callers that derive a *pretty* short
# slug from arbitrary user text (e.g. minds) apply their own, smaller target on
# top of this. Kept on ``HostName`` rather than the shared ``SafeName`` base so
# longer ``AgentName`` / ``ProviderInstanceName`` values are not invalidated.
MAX_HOST_NAME_LENGTH: Final[int] = 63


class HostName(SafeName):
    """Human-readable name for a host.

    Host names never contain dots: the dot is reserved as the deterministic
    separator in ``HOST.PROVIDER`` host addresses (see ``api/addresses.py``).

    Host names are capped at ``MAX_HOST_NAME_LENGTH`` characters because they
    end up in provider-side identifiers with their own limits.
    """

    def __new__(cls, value: str) -> Self:
        stripped = value.strip()
        if len(stripped) > MAX_HOST_NAME_LENGTH:
            raise InvalidName(f"{cls.__name__} must be at most {MAX_HOST_NAME_LENGTH} characters: '{stripped}'")
        return super().__new__(cls, stripped)


# A "name or id" reference where the parser couldn't disambiguate at parse time;
# downstream code matches by ID first, then falls back to name.
# IDs are listed first so pydantic's union resolution prefers the more specific
# type when validating string inputs that already match an ID prefix.
AgentNameOrId = AgentId | AgentName
HostNameOrId = HostId | HostName


# These FrozenModel shapes are produced by the parsers in
# ``api/addresses.py`` and consumed across the codebase, including by
# ``config/data_types.py``. They live here in ``primitives`` because the
# config layer needs to type its CLI option fields with them, and the import
# layering does not allow ``config`` to depend on ``api``.


class HostAddress(FrozenModel):
    """A parsed ``HOST[.PROVIDER]`` string.

    The host component is required. The bare ``.PROVIDER`` form -- which
    appears only in ``mngr create NAME@.PROVIDER`` to mean "create a new host
    on this provider" -- is represented by the flat fields on
    :class:`NewAgentLocation` instead, not by a HostAddress with no host.
    """

    host: HostNameOrId = Field(description="Host name or ID")
    provider: ProviderInstanceName | None = Field(
        default=None, description="Provider instance name (the ``.PROVIDER`` qualifier)"
    )

    def matches_host(
        self,
        host_id: HostId,
        host_name: HostName,
        provider_name: ProviderInstanceName,
    ) -> bool:
        """True if this address, read as a constraint, matches the given concrete host.

        The host component dispatches on its runtime type: a :class:`HostId`
        constraint matches the host's id, a :class:`HostName` constraint its
        name. Provider matching is only enforced when ``self.provider`` is set,
        so a constraint of just ``HOST`` matches every concrete host with that
        name (or id) regardless of provider.
        """
        concrete_host = host_id if isinstance(self.host, HostId) else host_name
        if self.host != concrete_host:
            return False
        if self.provider is not None and self.provider != provider_name:
            return False
        return True

    def __str__(self) -> str:
        if self.provider is not None:
            return f"{self.host}.{self.provider}"
        return str(self.host)


class AgentAddress(FrozenModel):
    """A parsed ``NAME[@HOST[.PROVIDER]]`` string.

    The agent component is required; without it, this is not an agent address.
    Use :class:`HostAddress` for ``@HOST.PROVIDER`` (no agent) or
    :class:`HostLocationAddress` for ``[NAME[@HOST[.PROVIDER]]][:PATH]`` syntax.
    """

    agent: AgentNameOrId = Field(description="Agent name or ID (required)")
    host: HostAddress | None = Field(default=None, description="Optional host disambiguator")

    def __str__(self) -> str:
        if self.host is None:
            return str(self.agent)
        return f"{self.agent}@{self.host}"


# A text-disambiguated agent-or-host argument. The textual rules are:
# - A leading "@" forces host parsing.
# - An identifier with HostId shape (``host-...``) is treated as a host.
# - Otherwise the input is tried as an agent first, then as a host.
# Used by commands whose top-level positional may refer to either kind of
# entity: ``mngr event``, ``mngr transcript``, ``mngr snapshot create``,
# ``mngr snapshot list``, ``mngr wait``. See
# :func:`imbue.mngr.api.address_parsers.parse_agent_or_host_address`.
AgentOrHostAddress = AgentAddress | HostAddress


class NewAgentLocation(FrozenModel):
    """A parsed ``[NAME][@[HOST][.PROVIDER]][:PATH]`` string.

    Used as the positional argument of ``mngr create``. The agent name is
    optional (omitted means "auto-generate"). The host and provider components
    are flat-optional rather than a nested :class:`HostAddress`, because
    ``mngr create`` is the only context in which the bare ``.PROVIDER`` form
    is meaningful -- it means "create a new host on this provider with an
    auto-generated name". When the user types ``HOST.PROVIDER``, both fields
    are set; ``HOST`` alone sets just ``host_name``; ``.PROVIDER`` alone sets
    just ``provider_name``. The trailing ``:PATH`` overrides the agent's
    default work-directory location.

    ``name`` is :class:`AgentName`, not :class:`AgentNameOrId` -- the agent
    doesn't yet exist when ``mngr create`` runs, so referring to it by ID is
    meaningless.
    """

    name: AgentName | None = Field(default=None, description="Optional explicit agent name")
    host_name: HostNameOrId | None = Field(default=None, description="Optional host name or ID")
    provider_name: ProviderInstanceName | None = Field(
        default=None, description="Optional provider instance name (the ``.PROVIDER`` qualifier)"
    )
    path: Path | None = Field(default=None, description="Optional explicit work-directory path inside the host")


class HostLocationAddress(FrozenModel):
    """A location that lives on some host: ``[NAME[@HOST[.PROVIDER]]][:PATH]`` or a bare path.

    Used wherever a CLI command needs to designate "a place on any host" -- the
    source for ``mngr create --from``/``mngr pair``, the source/destination for
    ``mngr rsync``, and the target for ``mngr git push``/``mngr git pull``. The
    host may be local or remote; "hosted" captures both.

    Every component is optional. The four meaningful shapes (in addition to a
    bare path string) are:

    - ``AGENT`` -> agent's host + agent's work_dir
    - ``AGENT:PATH`` -> agent's host + explicit ``PATH``
    - ``@HOST[.PROVIDER]:PATH`` -> explicit host + ``PATH``
    - ``:PATH`` -> local path

    A bare path string starting with ``/``, ``./``, ``~/``, or ``../`` is also
    parsed directly into ``path`` as a convenience.
    """

    agent: AgentNameOrId | None = Field(default=None, description="Optional agent name or ID")
    host: HostAddress | None = Field(default=None, description="Optional host")
    path: Path | None = Field(default=None, description="Optional path")
    has_trailing_path_slash: bool = Field(
        default=False,
        description=(
            "True if the user-typed PATH ended with ``/``. ``Path`` strips trailing slashes, "
            "so this flag is the only way to preserve rsync's contents-vs-child semantics."
        ),
    )


class AgentTypeName(SafeName):
    """Type name for an agent (e.g., claude, codex)."""


class UserId(NonEmptyStr):
    """Unique user identifier for namespacing provider resources."""


class PluginName(NonEmptyStr):
    """Name of a plugin."""


class ImageReference(NonEmptyStr):
    """Reference to a container or VM image."""


class CommandString(NonEmptyStr):
    """Command string to be executed."""


class OutputStyleName(NonEmptyStr):
    """Display name of an output style, matched against a style file's `name:` frontmatter.

    A human-readable label (e.g. "Engineering Subordinate"), not a filename or slug --
    spaces are expected, so this is a NonEmptyStr rather than a SafeName.
    """


class SystemPromptText(NonEmptyStr):
    """Free-form text appended to an agent's system prompt."""


class UpgradeSkipDetail(NonEmptyStr):
    """Why ``mngr upgrade`` left an agent as it was, in one clause such as ``it is mid-turn (--force interrupts it)``."""


class SnapshotName(str):
    """Human-readable name for a snapshot."""

    def __new__(cls, value: str) -> Self:
        return super().__new__(cls, value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls,
            core_schema.str_schema(),
            serialization=core_schema.to_string_ser_schema(),
        )


class CertifiedDataError(Exception):
    """Raised when certified_data contains an unexpected type for a field."""


class SSHInfo(FrozenModel):
    """SSH connection information for a remote host."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    user: str = Field(description="SSH username")
    host: str = Field(description="SSH hostname")
    port: int = Field(description="SSH port")
    key_path: Path = Field(description="Path to SSH private key")
    known_hosts_path: Path | None = Field(
        default=None,
        description=(
            "Path to the known_hosts file pinning this host's SSH host key, when the provider "
            "configured strict host-key checking. Consumers should prefer this over deriving the "
            "file's location from key_path."
        ),
    )
    command: str = Field(description="Full SSH command to connect")


class PortProtocol(UpperCaseStrEnum):
    """The transport protocol of a published port."""

    TCP = auto()
    UDP = auto()


class InvalidPublishedPortError(ValueError):
    """Raised when a published-port declaration is malformed, duplicated, or names the sshd port."""


MIN_PORT_NUMBER: Final[int] = 1
MAX_PORT_NUMBER: Final[int] = 65535
_PUBLISHED_PORT_DECLARATION_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(\d{1,5})(?:/(tcp|udp))?$", re.IGNORECASE)


class PublishedPortDeclaration(FrozenModel):
    """A guest-side port a host's workload listens on, declared at create as ``<port>`` or ``<port>/<protocol>``.

    The provider chooses the host-side address and port (see ``PublishedEndpoint``); nothing inside the
    host needs to know them. See ``specs/published-ports/spec.md``.
    """

    guest_port: int = Field(
        ge=MIN_PORT_NUMBER, le=MAX_PORT_NUMBER, description="The port the workload binds inside the host"
    )
    protocol: PortProtocol = Field(description="The transport protocol; a bare ``<port>`` declaration means TCP")

    @classmethod
    def from_string(cls, value: str) -> "PublishedPortDeclaration":
        """Parse ``<port>`` or ``<port>/<protocol>``; raises InvalidPublishedPortError otherwise."""
        match = _PUBLISHED_PORT_DECLARATION_PATTERN.match(value.strip())
        if match is None:
            raise InvalidPublishedPortError(
                f"Invalid published port {value!r}: expected <port> or <port>/<protocol> with protocol tcp or udp"
            )
        protocol_text = match.group(2)
        protocol = PortProtocol.TCP if protocol_text is None else PortProtocol(protocol_text.upper())
        try:
            return cls(guest_port=int(match.group(1)), protocol=protocol)
        except ValidationError as e:
            raise InvalidPublishedPortError(
                f"Invalid published port {value!r}: port must be between {MIN_PORT_NUMBER} and {MAX_PORT_NUMBER}"
            ) from e

    def __str__(self) -> str:
        return f"{self.guest_port}/{self.protocol.value.lower()}"


def parse_published_port_declarations(values: Sequence[str]) -> tuple[PublishedPortDeclaration, ...]:
    """Parse every declaration, refusing a duplicate (port, protocol) pair; raises InvalidPublishedPortError."""
    declarations: list[PublishedPortDeclaration] = []
    for value in values:
        declaration = PublishedPortDeclaration.from_string(value)
        if declaration in declarations:
            raise InvalidPublishedPortError(f"Published port {declaration} is declared more than once")
        declarations.append(declaration)
    return tuple(declarations)


class PublishedEndpoint(FrozenModel):
    """Where one declared guest port is reachable from outside the host, as this mngr client reaches it."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    guest_port: int = Field(ge=MIN_PORT_NUMBER, le=MAX_PORT_NUMBER, description="The declared port inside the host")
    protocol: PortProtocol = Field(description="The declared transport protocol")
    host: str = Field(description="An IP address or hostname reachable by this mngr client")
    host_port: int = Field(ge=MIN_PORT_NUMBER, le=MAX_PORT_NUMBER, description="The host-side port the provider chose")


class DiscoveredHostSize(FrozenModel):
    """The size a provider has recorded for a host, as discovery carries it without connecting to the host."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    cpu_count: int | None = Field(default=None, description="CPUs allocated to the host, None when unknown")
    memory_gb: float | None = Field(default=None, description="Allocated memory in GB, None when unknown")
    disk_gb: float | None = Field(default=None, description="Allocated disk in GB, None when unknown or uncapped")


class DiscoveredHost(FrozenModel):
    """Lightweight host data collected during discovery (without connecting to the host)."""

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    host_id: HostId = Field(description="Unique identifier for the host")
    host_name: HostName = Field(description="Human-readable name of the host")
    provider_name: ProviderInstanceName = Field(description="Name of the provider instance that owns the host")
    host_state: "HostState | None" = Field(
        default=None, description="Host lifecycle state, if known at discovery time"
    )
    size: DiscoveredHostSize | None = Field(
        default=None,
        description=(
            "The size the provider recorded for the host (see HostResources), when the provider's discovery "
            "could read it without connecting to the host; None when the provider does not report one here"
        ),
    )


def read_checked_out_branch(agent_data: Mapping[str, Any]) -> str | None:
    """The branch an agent's work_dir is on, read from its raw persisted record.

    Every provider that builds ``AgentDetails`` by hand from ``data.json`` needs
    this, and so does the agent class, so the fallback lives in one place rather
    than being restated at each call site.

    Falls back to ``created_branch_name`` for records written before
    ``checked_out_branch_name`` existed: for those, a created branch is the only
    branch we ever knew. It stays None for an agent that attached to a
    pre-existing branch back then, which is simply unknowable in hindsight.
    """
    checked_out = agent_data.get("checked_out_branch_name")
    if checked_out:
        return str(checked_out)
    created = agent_data.get("created_branch_name")
    return str(created) if created else None


class DiscoveredAgent(FrozenModel):
    """Lightweight agent data collected during discovery (without connecting to the host).

    This class provides access to agent data that can be retrieved without requiring
    the host to be online. The certified_data field contains the raw data.json contents,
    and property methods provide convenient typed access to common fields.
    """

    # Parsed from persisted discovery event streams that newer program versions
    # also write, so unknown (future, additive) fields are ignored rather than
    # rejected -- see EventEnvelope for the full rationale.
    model_config = ConfigDict(extra="ignore")

    host_id: HostId
    agent_id: AgentId
    agent_name: AgentName
    provider_name: ProviderInstanceName
    certified_data: Mapping[str, Any] = Field(default_factory=dict)

    @property
    def instance_key(self) -> AgentInstanceKey:
        """The ``(host, agent)`` coordinate identifying this concrete instance."""
        return AgentInstanceKey.build(self.agent_id, self.host_id)

    @property
    def agent_type(self) -> "AgentTypeName | None":
        """Return the agent type, or None if not available."""
        type_value = self.certified_data.get("type")
        if type_value is not None:
            return AgentTypeName(type_value)
        return None

    @property
    def work_dir(self) -> Path | None:
        """Return the agent's working directory, or None if not available."""
        work_dir_value = self.certified_data.get("work_dir")
        if work_dir_value is not None:
            return Path(work_dir_value)
        return None

    @property
    def command(self) -> "CommandString | None":
        """Return the command used to start this agent, or None if not available."""
        command_value = self.certified_data.get("command")
        if command_value is not None:
            return CommandString(command_value)
        return None

    @property
    def create_time(self) -> datetime | None:
        """Return the agent creation time, or None if not available."""
        create_time_value = self.certified_data.get("create_time")
        if create_time_value is not None:
            if isinstance(create_time_value, datetime):
                return create_time_value
            # Handle ISO format string
            return datetime.fromisoformat(create_time_value)
        return None

    @property
    def start_on_boot(self) -> bool:
        """Return whether this agent should start automatically on host boot."""
        return bool(self.certified_data.get("start_on_boot", False))

    @property
    def created_branch_name(self) -> str | None:
        """Return the git branch name that was created for this agent, or None if not set."""
        match self.certified_data.get("created_branch_name"):
            case str(value):
                return value
            case None:
                return None
            case unexpected:
                raise CertifiedDataError(f"Expected str or None for created_branch_name, got {type(unexpected)}")

    @property
    def checked_out_branch_name(self) -> str | None:
        """Return the git branch this agent's work_dir is on, or None if not set.

        Set whether the branch was created for the agent or already existed, unlike
        ``created_branch_name``. Records written before this field existed -- and
        records that stored it empty -- fall back to that one, matching what
        :func:`read_checked_out_branch` does for the same data.
        """
        match self.certified_data.get("checked_out_branch_name"):
            case str(value) if value:
                return value
            case str() | None:
                return self.created_branch_name
            case unexpected:
                raise CertifiedDataError(f"Expected str or None for checked_out_branch_name, got {type(unexpected)}")

    @property
    def labels(self) -> dict[str, str]:
        """Return the labels attached to this agent."""
        return dict(self.certified_data.get("labels", {}))
