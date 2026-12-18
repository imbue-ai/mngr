import re
import sys
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from typing import Final
from typing import IO

from click import ClickException

from imbue.mngr.colors import ERROR_COLOR
from imbue.mngr.colors import RESET_COLOR
from imbue.mngr.colors import should_use_color
from imbue.mngr.plugin_catalog import get_plugin_install_hint
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import PluginKind
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import SnapshotId

# Process exit code for "the named agent or host does not exist", as opposed to a
# transient or environmental failure. Distinct from the generic error code so
# out-of-process callers can tell the two apart from (exit code, stderr) alone --
# notably mngr_forward, which runs a `mngr event --follow` child per agent and must
# decide whether respawning it could ever succeed. Defined here, beside the classes
# that carry it, because cli/exit_codes.py cannot be imported from this module (it
# imports interfaces.data_types, which imports this module).
EXIT_CODE_TARGET_NOT_FOUND: Final[int] = 8


class MngrError(ClickException):
    """Base exception for all user-facing mngr errors.

    All MngrError subclasses can provide a user_help_text attribute that contains
    additional context to help the user understand and resolve the error.
    This help text is displayed by the CLI when the error is raised.
    """

    user_help_text: str | None = None

    def event_details(self) -> Mapping[str, str | float]:
        """Structured facts the JSONL ``error`` event carries beside the message, so a caller can word the failure itself."""
        return {}

    def format_message(self) -> str:
        if self.user_help_text:
            return str(self) + "  [" + self.user_help_text + "]"
        return str(self)

    def show(self, file: IO[Any] | None = None) -> None:
        """Render the error with a bold-red ``Error:`` prefix on a color-capable terminal.

        Gated on ``should_use_color`` so piped or ``NO_COLOR`` output stays plain,
        mirroring the colored ``ERROR:`` prefix that ``logger.error`` already uses.
        """
        if file is None:
            file = sys.stderr
        message = f"Error: {self.format_message()}"
        if should_use_color(file):
            message = f"{ERROR_COLOR}{message}{RESET_COLOR}"
        # Write straight to the stream (the PREVENT_CLICK_ECHO ratchet forbids the
        # click helper here); this matches how the loguru stderr sink writes.
        file.write(message + "\n")
        file.flush()


class UserInputError(MngrError):
    """Raised when user input is invalid."""

    user_help_text = "Check the command syntax with 'mngr --help' or 'mngr <command> --help'."


class NoMatchingHostsError(UserInputError):
    """Raised when a host identifier matches no host that discovery can see."""

    # Not the inherited "check the command syntax" text: the identifier is
    # usually well-formed and the host is simply gone or not yet discovered,
    # which is what `mngr list` answers. Mirrors AgentNotFoundError's help.
    user_help_text = "Use 'mngr list' to see available hosts and agents."
    exit_code = EXIT_CODE_TARGET_NOT_FOUND


class HostNameNotFoundError(UserInputError):
    """Raised when a host name matches no host that discovery can see."""


class ParseSpecError(MngrError, ValueError):
    """Raised when parsing a specification string fails."""


class MismatchedPreselectionError(MngrError, ValueError):
    """Raised when a picker's preselected mask length does not match its options."""


class InvalidRelativePathError(MngrError, ValueError):
    """Raised when a path that should be relative is actually absolute."""

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"Path must be relative, got absolute path: {path}")


class HostError(MngrError):
    """Base class for host-related errors.

    As a MngrError subclass, host errors are ClickException instances: when they
    reach the CLI they render as a clean ``Error: ...`` message (plus any
    user_help_text) instead of a traceback, and ``except MngrError`` handlers
    treat them as the user-facing errors they are.
    """


class InvalidActivityTypeError(HostError, ValueError):
    """Raised when an invalid activity type is used."""


class HostConnectionError(HostError):
    """Raised when unable to connect to a host."""


class HostOfflineError(HostConnectionError):
    """Raised when unable to connect to a host because it is offline."""


class HostAuthenticationError(HostConnectionError):
    """Raised when unable to connect to a host because authentication failed."""


class HostKeyMismatchError(HostConnectionError):
    """Raised when a host presents an SSH host key other than the one pinned for it."""


class LocalFileDescriptorsExhaustedError(HostConnectionError):
    """Raised when a host connection fails because this process has used up its file descriptors, which retrying does not fix."""


class PyinfraConnectorUnavailableError(HostError, KeyError):
    """Raised when pyinfra cannot find the connector needed to build a host object.

    pyinfra's package metadata was unreachable when the lookup ran; see
    ``imbue.mngr.hosts.pyinfra_host_builder`` for when lookups happen. Still a
    ``KeyError``, which is what pyinfra raises here, so handlers written against
    pyinfra's error keep catching it.
    """


class CorruptedAgentDataError(HostError):
    """Raised when an agent's data.json is unreadable after retries.

    FIXME: this should result in a new CORRUPTED agent state so the UI can
    surface the problem instead of silently dropping the agent from listings.
    """

    def __init__(self, agent_id: object, data_path: Path, parse_error: Exception) -> None:
        super().__init__("Agent {} has corrupted data at {}: {}".format(agent_id, data_path, parse_error))


class HostRecordUnreadableError(HostError):
    """Raised when a host record exists on a state store but cannot be parsed, after retries.

    Distinct from "no record" (which reads as None): a running host whose record
    is unreadable must not silently vanish from discovery or degrade to stale
    offline data. Only raised when strict host record parsing is enabled
    (``strict_host_record_parsing`` in the mngr config); the default behavior
    logs a warning and treats the record as missing.

    Deliberately NOT a ValueError subclass, so the broad parse-error catches
    around record reads cannot swallow it back into the "missing" path.
    """

    def __init__(self, record_path: str, parse_error: Exception) -> None:
        self.record_path = record_path
        super().__init__(
            f"Host record at {record_path} exists but cannot be parsed (after retries): {parse_error}\n"
            f"The record may be corrupt. Inspect (and repair or delete) the file to recover."
        )


class HostDataSchemaError(HostError):
    """Raised when host data.json has an incompatible schema.

    This typically happens after mngr is upgraded and the data format changed.
    """

    def __init__(self, data_path: str, validation_error: str) -> None:
        self.data_path = data_path
        self.validation_error = validation_error
        data_dir = str(Path(data_path).parent)
        message = (
            f"Host data file has incompatible schema: {data_path}\n"
            f"This usually means mngr was upgraded and the data format changed.\n"
            f"To fix, either delete the file:\n"
            f"  rm {data_path}\n"
            f"Or run:\n"
            f'  claude --add-dir {data_dir} -p "migrate {data_path} to the new schema"'
        )
        super().__init__(message)
        self.user_help_text = f"Validation error details: {validation_error}"


class CommandTimeoutError(HostError):
    """Raised when a command execution times out."""


class CommandStartError(HostError):
    """Raised when a command could not be started at all, as opposed to running and failing."""


class LockNotHeldError(HostError):
    """Raised when attempting to use a lock that is not held."""


class LockLostError(HostError):
    """Raised when a held cooperative host lock was lost and could not be safely recovered.

    A remote cooperative lock is bound to SSH connection liveness. If the
    connection drops mid-critical-section the flock silently releases; on
    reconnect we re-acquire and verify that no other actor acquired the lock in
    the interval. When another actor did intervene (or the lock cannot be
    re-established), we raise this instead of silently continuing unlocked.
    As a MngrError subclass it is already isolated per-host by callers that
    catch MngrError (e.g. the mngr_mapreduce launch loop).
    """


class AgentError(MngrError):
    """Base class for agent-related errors.

    As a MngrError subclass, agent errors are ClickException instances: when they
    reach the CLI they render as a clean ``Error: ...`` message (plus any
    user_help_text) instead of a traceback, and ``except MngrError`` handlers
    treat them as the user-facing errors they are.
    """


class AgentInstallationError(AgentError):
    """Raised when an agent's CLI binary is missing and cannot be installed."""


class NoCommandDefinedError(AgentError, ValueError):
    """Raised when no command is defined for an agent type."""


class InvalidPastePlaceholderPrefixesError(AgentError, TypeError):
    """Raised when a concrete TUI agent type omits PASTE_PLACEHOLDER_PREFIXES, or any TUI agent type sets it to anything but a tuple of non-empty strings."""


class TrajectoryBuildError(AgentError):
    """Raised when a common-transcript stream cannot be assembled into a valid ATIF trajectory."""


class InvalidCommonTranscriptRecordError(AgentError, ValueError):
    """Raised by parse_common_transcript_record when a stream record violates the canonical ATIF-shaped schema.

    Raises from inside the record model validators get rewrapped by pydantic, so the
    parse boundary re-raises this domain error around pydantic's ValidationError.
    """


class InvalidUpgradeInputError(AgentError):
    """Raised when an input file ``mngr upgrade`` reads for an agent cannot be decoded or parsed."""


class AgentNotFoundError(AgentError):
    """No agent with this ID exists."""

    user_help_text = "Use 'mngr list' to see available agents."

    def __init__(self, agent_identifier: str) -> None:
        self.agent_identifier = agent_identifier
        super().__init__(f"Agent not found: {agent_identifier}")


class AgentNameNotFoundError(UserInputError):
    """Raised when an agent name matches no agent that discovery can see."""


class AgentIdNotFoundError(AgentNotFoundError):
    """No agent matched, and every identifier looked for was an agent *id*.

    The exit code lives here rather than on the base because the base is also
    raised for user-typed names, where a miss is as likely a typo as a gone
    agent. An id is machine-generated, so a miss really does mean the target is
    gone -- which is the only thing an out-of-process caller can act on.
    """

    exit_code = EXIT_CODE_TARGET_NOT_FOUND


class AgentNotFoundOnHostError(AgentError):
    """No agent with this ID exists on the specified host."""

    user_help_text = "Use 'mngr list' to see all agents and their host assignments."

    def __init__(self, agent_id: AgentId, host_id: HostId) -> None:
        self.agent_id = agent_id
        self.host_id = host_id
        super().__init__(f"Agent {agent_id} not found on host {host_id}")


class SendFailureKind(StrEnum):
    """What KIND of thing stopped a send, for a client deciding what to offer the user.

    The reason a send failed is written for a human and varies per harness, which makes it
    useless for choosing between "let them try again" and "only a restart will help". This is
    the machine-readable half: small, closed, and about the agent rather than about any UI.
    mngr does not know what a button is, so it names the situation and stops there.
    """

    # A dialog, shell mode, or anything else holding the TUI's input. Resolvable in place.
    INPUT_BLOCKED = "input_blocked"
    # The harness is not accepting messages yet. Worth trying again shortly.
    NOT_READY = "not_ready"
    # There is nothing to talk to -- the pane is gone. Trying again cannot help.
    AGENT_UNREACHABLE = "agent_unreachable"
    # Whether the agent is running could not be read (e.g. its host is too loaded to answer in time).
    # Trying again helps once the host answers; until then nothing more is known about the agent.
    STATE_UNKNOWN = "state_unknown"
    # The agent was not where the caller located it: that host has no such agent, or the host
    # itself could not be reached. Nothing was typed, so looking the agent up afresh and sending
    # again is safe.
    AGENT_NOT_FOUND = "agent_not_found"
    # The message was typed and Enter sent, but nothing confirmed the agent took it. It may
    # already be in the agent's input or turn, so sending it again can deliver it twice.
    SUBMISSION_UNCONFIRMED = "submission_unconfirmed"
    # The message was typed but the agent never took it: it was left in the agent's input box (after
    # Enter, or with Enter never sent because it had not shown in time), and it was cleared from there.
    # Nothing was delivered, so sending it again delivers it once.
    NOT_SUBMITTED = "not_submitted"
    # Unclassified. The default, so an unlabelled failure keeps whatever the client does today.
    UNKNOWN = "unknown"


class SendMessageError(AgentError):
    """Failed to send a message to an agent."""

    def __init__(
        self,
        agent_name: str,
        reason: str,
        kind: SendFailureKind = SendFailureKind.UNKNOWN,
        blocked_by: str | None = None,
    ) -> None:
        self.agent_name = agent_name
        self.reason = reason
        self.kind = kind
        # The harness's own stable name for what is holding the input, when it can name it: a
        # client words its own notice by it, since ``reason`` is written for this CLI.
        self.blocked_by = blocked_by
        super().__init__(f"Failed to send message to agent {agent_name}: {reason}")


class PastedMessageNotShownError(SendMessageError):
    """The typed message never showed in the agent's input box, so Enter was not sent and nothing was submitted."""


class MessageLockTimeoutError(AgentError):
    """Another send to the agent held its message lock for longer than the caller was willing to wait."""

    def __init__(self, agent_name: str, timeout_seconds: float) -> None:
        self.agent_name = agent_name
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"Agent {agent_name} is busy: another send to it held its message lock for over {timeout_seconds:.1f}s"
        )


class AgentNoLongerIdleError(AgentError):
    """The agent left the idle period an action was decided for (it became active, or finished another turn)."""

    def __init__(self, agent_name: str, expected_idle_since: datetime, current_idle_since: datetime | None) -> None:
        self.agent_name = agent_name
        self.expected_idle_since = expected_idle_since
        self.current_idle_since = current_idle_since
        current_description = "not idle" if current_idle_since is None else f"idle since {current_idle_since}"
        super().__init__(
            f"Agent {agent_name} is no longer idle since {expected_idle_since}; it is now {current_description}"
        )


class MessageDeliveredButBlockedError(SendMessageError):
    """The message was delivered/accepted, but a blocking dialog remained afterward and could not be resolved.

    Distinct from a plain SendMessageError (the message was not delivered, or, with SUBMISSION_UNCONFIRMED,
    not confirmed delivered): here the input landed (e.g. a slash command was accepted), but the agent is
    now stuck on an interactive TUI dialog that mngr could not clear. Callers map this to a dedicated exit
    code so "delivered but now blocked" is distinguishable from "message failed to send".
    """


class DuplicateAgentNameError(AgentError):
    """An agent with this name already exists on the host."""

    user_help_text = (
        "Choose a different name. For 'mngr create', you can also use --reuse to reuse the existing agent."
    )

    def __init__(self, agent_name: AgentName, existing_agent_id: AgentId) -> None:
        self.agent_name = agent_name
        self.existing_agent_id = existing_agent_id
        super().__init__(f"An agent named '{agent_name}' already exists on this host (ID: {existing_agent_id})")


class DuplicateAgentIdOnHostError(AgentError):
    """An agent with this id already exists on the target host.

    Agent ids are unique per host (the state dir path and tmux/env matching
    depend on it), though the same id may exist on other hosts -- e.g. while
    an agent is being migrated between hosts.
    """

    user_help_text = (
        "An agent id must be unique on its host. To create a second copy of this agent on "
        "another host, target that host instead; to update the existing agent, re-run create "
        "with the existing agent's name and --reuse."
    )

    def __init__(self, agent_id: AgentId, host_id: HostId) -> None:
        self.agent_id = agent_id
        self.host_id = host_id
        super().__init__(f"An agent with id '{agent_id}' already exists on host {host_id}")


class AgentStateInconsistencyError(AgentError, RuntimeError):
    """Raised when an agent found during discovery is no longer present on the live host."""


class AgentStartError(AgentError):
    """Failed to start an agent's tmux session."""

    def __init__(self, agent_name: str, reason: str) -> None:
        self.agent_name = agent_name
        self.reason = reason
        super().__init__(f"Failed to start agent {agent_name}: {reason}")


class AgentLifecycleUnknownError(AgentError):
    """An agent's lifecycle state could not be read, so a send to it is not attempted."""

    def __init__(self, agent_name: str) -> None:
        self.agent_name = agent_name
        super().__init__(
            f"Could not determine whether agent {agent_name} is running: its host's tmux panes or "
            "processes could not be read (a host too loaded to answer in time reads this way). "
            "Try again once the host answers."
        )


class VolumeListingError(MngrError, OSError):
    """Raised when listing a directory on a provider-backed volume fails.

    Covers every failure other than the directory not existing (which stays
    ``FileNotFoundError``): e.g. a failed exec against the docker state
    container. Inherits ``OSError`` so callers that treat any volume I/O
    failure as "no entries" keep working unchanged.
    """


class SSHPrivateKeyError(MngrError):
    """Base class for failures to load an SSH private key file."""


class SSHPrivateKeyEncryptedError(SSHPrivateKeyError):
    """Raised when an SSH private key file is protected by a passphrase, which mngr cannot supply."""

    def __init__(self, private_key_path: Path) -> None:
        self.private_key_path = private_key_path
        super().__init__(f"SSH private key at {private_key_path} is protected by a passphrase")
        self.user_help_text = (
            "mngr has no passphrase to unlock it with. Point mngr at a key with no passphrase, "
            f"or remove the passphrase from this one: ssh-keygen -p -N '' -f {private_key_path}"
        )


class SSHPrivateKeyUnparseableError(SSHPrivateKeyError):
    """Raised when an SSH private key file cannot be read, or is not a key mngr can use."""

    def __init__(self, private_key_path: Path, reason: str) -> None:
        self.private_key_path = private_key_path
        super().__init__(f"Could not parse SSH private key at {private_key_path}: {reason}")


class ProviderError(MngrError):
    """Base class for all provider-related errors."""

    provider_name: ProviderInstanceName

    def __init__(self, provider_name: ProviderInstanceName, message: str) -> None:
        self.provider_name = provider_name
        super().__init__(message)


# Marker sentence every generic ``ProviderUnavailableError`` message ends with.
# Private: out-of-process callers go through ``parse_provider_unavailable_reason``
# below rather than matching this themselves, so the message shape is known in
# exactly one place. Subclasses that bypass the generic shape -- ``ModalAuthError``
# preserves its own verbatim message -- do NOT carry this marker.
_PROVIDER_UNAVAILABLE_MESSAGE: Final[str] = "Any agents managed by this provider could not be reached."

# Extracts the provider name and the ``{reason}`` half of the generic message
# built below. Lives next to the format string it mirrors so the two cannot
# drift; ``.+?`` is non-greedy so a reason containing its own sentence breaks
# still ends at the marker. A provider instance name cannot contain a quote, so
# the quoted name is captured up to the next one.
_PROVIDER_UNAVAILABLE_REASON_REGEX: Final[re.Pattern[str]] = re.compile(
    r"Provider '(?P<provider>[^']*)' is not available: (?P<reason>.+?)\.\s+"
    + re.escape(_PROVIDER_UNAVAILABLE_MESSAGE),
    re.DOTALL,
)


def parse_provider_unavailable_reason(text: str, provider_name: str | None) -> str | None:
    """Return ``provider_name``'s own failure reason if ``text`` carries its ``ProviderUnavailableError``.

    ``text`` is whatever an out-of-process caller captured (typically an mngr
    subprocess's stderr, which wraps the message in ``Error: ...`` and may append
    the help text), so the marker is searched for rather than matched against the
    whole string. Returns None when the text is not a provider-unavailable
    failure -- including the subclasses that preserve their own message shape.

    ``provider_name`` is the provider the caller is asking about, and only a
    message naming that provider answers: a command aborts on whichever provider
    it queried first turned out to be unavailable, which need not be the one the
    caller cares about, and reporting some other backend's outage as theirs is
    worse than reporting nothing. Pass None to take whichever provider the text
    names, for a caller with no provider to compare against.
    """
    for match in _PROVIDER_UNAVAILABLE_REASON_REGEX.finditer(text):
        if provider_name is None or match.group("provider") == provider_name:
            return match.group("reason").strip()
    return None


class ProviderUnavailableError(ProviderError):
    """Provider backend is not reachable (e.g. Docker daemon not running).

    Commands that query multiple providers catch this and continue with
    the providers that *are* available, so a single offline backend does
    not block the entire operation.

    Carries structured fields so callers can render a consistent one-line
    summary (``short_reason`` + ``short_remediation``) without re-parsing the
    full message, while ``user_help_text`` keeps the verbose guidance.
    """

    # A concise phrase describing why the provider is unavailable (e.g. "AWS
    # credentials not configured"). Distinct from the verbose ``user_help_text``.
    short_reason: str
    # A concise next step the user can take (e.g. "run `aws configure`"), or None.
    short_remediation: str | None

    def __init__(
        self,
        provider_name: ProviderInstanceName,
        reason: str,
        user_help_text: str | None = None,
        short_remediation: str | None = None,
        # An explicit concise, single-line reason for the rendered summary. Defaults to
        # ``reason``; pass it when ``reason`` is long or multi-line (e.g. a cloud SDK
        # message) so the one-line-per-provider listing stays glanceable.
        short_reason: str | None = None,
    ) -> None:
        self.short_reason = short_reason or reason
        self.short_remediation = short_remediation
        super().__init__(
            provider_name,
            f"Provider '{provider_name}' is not available: {reason}. {_PROVIDER_UNAVAILABLE_MESSAGE}",
        )
        # Providers whose "unavailable" cause is not a local daemon (e.g. a cloud
        # provider failing on credentials/subscription) pass curated guidance so
        # the user is not told to start a daemon for an auth problem.
        self.user_help_text = user_help_text or (
            f"Ensure the provider backend is running (e.g. start its daemon), or disable the provider:\n"
            f"  mngr config set --scope user providers.{provider_name}.is_enabled false"
        )

    def event_details(self) -> Mapping[str, str | float]:
        details: dict[str, str | float] = {"short_reason": self.short_reason}
        if self.short_remediation:
            details["short_remediation"] = self.short_remediation
        return details


class ProviderEmptyError(ProviderError):
    """Provider was reached and definitively reports that nothing has been
    created yet (e.g. the Modal per-user environment does not exist).

    Distinct from ``ProviderUnavailableError``: there, the backend's state is
    *unknown* (we couldn't reach it, agents may still exist), so silently
    skipping risks hiding real data. Here, the backend's state is *known to
    be empty*, so read paths (``mngr list`` / ``mngr gc`` / discovery) can
    always safely skip this provider -- the resulting listing is correct
    (zero of zero), not misleading.
    """

    def __init__(self, provider_name: ProviderInstanceName, reason: str) -> None:
        super().__init__(provider_name, f"Provider '{provider_name}' has no state yet: {reason}")


class ProviderDiscoveryError(ProviderError):
    """Wraps an exception raised inside a single provider's discovery so
    callers can attribute the failure to the offending provider instance.

    The wrapped exception is preserved in ``__cause__``; ``provider_name``
    carries the ``ProviderInstanceName`` of the failing instance so error
    handlers (e.g. minds' providers panel surfacing per-provider error
    badges) don't have to pattern-match the message string.
    """

    def __init__(self, provider_name: ProviderInstanceName, cause: BaseException) -> None:
        self.cause = cause
        super().__init__(provider_name, f"Discovery failed for provider '{provider_name}': {cause}")


class ProviderInstanceNotFoundError(ProviderError):
    """No provider instance with this name exists."""

    user_help_text = "Check your mngr configuration for available providers.\nRun 'mngr plugin list' to see the registered provider backends."

    def __init__(self, provider_name: ProviderInstanceName) -> None:
        super().__init__(provider_name, f"Provider {provider_name} not found")


class ProviderNotAuthorizedError(ProviderUnavailableError):
    """Provider instance is not authenticated/authorized (missing or invalid credentials).

    A specialization of ``ProviderUnavailableError``: the backend may be reachable
    in principle, but without valid credentials its state is unknown, so read paths
    (``mngr list`` / ``mngr gc`` / discovery) treat it identically to any other
    unavailable provider. The dedicated type lets callers and tests recognize the
    "not authenticated" case specifically.
    """

    def __init__(
        self,
        provider_name: ProviderInstanceName,
        reason: str = "not authenticated",
        short_remediation: str | None = None,
        user_help_text: str | None = None,
        short_reason: str | None = None,
    ) -> None:
        default_help = (
            f"To disable this provider, run:\n"
            f"  mngr config set --scope user providers.{provider_name}.is_enabled false\n"
            f"Or disable the provider backend entirely by removing it from enabled_backends in your config."
        )
        super().__init__(
            provider_name,
            reason,
            user_help_text=user_help_text or default_help,
            short_remediation=short_remediation,
            short_reason=short_reason,
        )


class ProviderCredentialSourceMissingError(ProviderNotAuthorizedError):
    """The provider instance names a credential source that is not set up on this machine.

    A specialization of ``ProviderNotAuthorizedError`` for a provider block that
    carries no secret of its own but points at a locally installed login (an
    AWS named profile, an Azure CLI login, a Modal profile) that this machine
    does not have. Unlike pasted keys, that condition ends through an action
    outside mngr (``aws configure``, ``az login``, ``modal token new``) that
    restarts nothing, so discovery keeps re-checking the provider rather than
    writing it off, and ``short_remediation`` names the command that resolves it.
    """


# The discovery error type names that mean a provider's credentials were missing or
# refused (as opposed to the provider being unreachable or broken). Consumers that
# read discovery snapshots match ``DiscoveryError.type_name`` against this set.
PROVIDER_AUTHORIZATION_ERROR_TYPE_NAMES: Final[frozenset[str]] = frozenset(
    {ProviderNotAuthorizedError.__name__, ProviderCredentialSourceMissingError.__name__}
)


class HostNotFoundError(ProviderError):
    """No host with this ID or name exists."""

    user_help_text = "Use 'mngr list' to see available hosts and agents."

    def __init__(self, provider_name: ProviderInstanceName, host: HostId | HostName) -> None:
        self.host = host
        super().__init__(provider_name, f"Host not found: {host}")


class HostCreationError(ProviderError):
    """Failed to create a host."""


class ImageNotFoundError(HostCreationError):
    """The specified image does not exist or is invalid."""

    def __init__(self, provider_name: ProviderInstanceName, image: ImageReference) -> None:
        self.image = image
        super().__init__(provider_name, f"Image not found: {image}")


class ResourceAllocationError(HostCreationError):
    """Failed to allocate resources for the host."""


class PublishedPortUnsupportedError(HostCreationError):
    """A provider cannot honour a published-port declaration; raised before any resource is created."""

    def __init__(self, provider_name: ProviderInstanceName, declaration: str, reason: str) -> None:
        self.declaration = declaration
        self.reason = reason
        super().__init__(provider_name, f"Provider '{provider_name}' cannot publish port {declaration}: {reason}")


class HostNameConflictError(ProviderError):
    """A host with this name already exists."""

    user_help_text = "Choose a different host name, or destroy the existing host first with 'mngr destroy'."

    def __init__(
        self,
        provider_name: ProviderInstanceName,
        name: HostName,
        # Id of the existing host that holds the name, when the provider knows it.
        conflicting_host_id: HostId | None = None,
        # Display state of the existing host (e.g. "BUILDING", "STOPPED").
        conflicting_host_state: str | None = None,
        # Extra guidance appended to the message (e.g. how to clear an abandoned create).
        remediation: str | None = None,
    ) -> None:
        self.name = name
        self.conflicting_host_id = conflicting_host_id
        self.conflicting_host_state = conflicting_host_state
        message = f"Host name already exists: {name}"
        if conflicting_host_id is not None:
            state_suffix = f", state: {conflicting_host_state}" if conflicting_host_state is not None else ""
            message += f" (existing host: {conflicting_host_id}{state_suffix})"
        if remediation is not None:
            message += f". {remediation}"
        super().__init__(provider_name, message)


class HostNotRunningError(ProviderError):
    """Host is not in RUNNING state."""

    user_help_text = "Start the host first with 'mngr start <host>'."

    def __init__(self, provider_name: ProviderInstanceName, host_id: HostId, state: HostState) -> None:
        self.host_id = host_id
        self.state = state
        super().__init__(provider_name, f"Host {host_id} is not running (state: {state})")


class HostNotStoppedError(ProviderError):
    """Host is not in STOPPED state."""

    user_help_text = "Stop the host first with 'mngr stop <host>'."

    def __init__(self, provider_name: ProviderInstanceName, host_id: HostId, state: HostState) -> None:
        self.host_id = host_id
        self.state = state
        super().__init__(provider_name, f"Host {host_id} is not stopped (state: {state})")


class SnapshotError(ProviderError):
    """Base class for snapshot-related errors."""


class SnapshotNotFoundError(SnapshotError):
    """No snapshot with this ID exists."""

    user_help_text = "Use 'mngr snapshot list <host>' to see available snapshots."

    def __init__(self, provider_name: ProviderInstanceName, snapshot_id: SnapshotId) -> None:
        self.snapshot_id = snapshot_id
        super().__init__(provider_name, f"Snapshot not found: {snapshot_id}")


class SnapshotsNotSupportedError(SnapshotError):
    """Provider does not support snapshots."""

    user_help_text = (
        "Snapshots are only available for cloud providers like Modal. The local provider does not support snapshots."
    )

    def __init__(self, provider_name: ProviderInstanceName) -> None:
        super().__init__(provider_name, f"Provider {provider_name} does not support snapshots")


class LocalHostNotStoppableError(ProviderError):
    """Raised when attempting to stop the local host."""

    def __init__(self, provider_name: ProviderInstanceName) -> None:
        super().__init__(provider_name, "Cannot stop the local host - it is your local computer")


class LocalHostNotDestroyableError(ProviderError):
    """Raised when attempting to destroy the local host."""

    def __init__(self, provider_name: ProviderInstanceName) -> None:
        super().__init__(provider_name, "Cannot destroy the local host - it is your local computer")


# Marker substring embedded in HostShutdownNotSupportedError's message. Exported as
# an importable constant so out-of-process callers -- notably minds, which runs mngr
# as a subprocess and only sees (exit_code, stderr), not the exception object -- can
# match on this one shared source of truth instead of duplicating the literal.
HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE: Final[str] = "does not support stopping hosts"


class HostShutdownNotSupportedError(ProviderError):
    """Provider does not support stopping hosts."""

    user_help_text = "Stop the agent without --stop-host, or use a provider that supports stopping hosts."

    def __init__(self, provider_name: ProviderInstanceName) -> None:
        super().__init__(provider_name, f"Provider {provider_name} {HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE}")


class PluginSpecifierError(MngrError, ValueError):
    """Raised when a plugin specifier is invalid or cannot be resolved."""


class PluginMngrError(MngrError):
    """Raised when a plugin encounters an error during provisioning.

    Plugins should raise this error in the on_before_agent_provisioning hook
    when preconditions are not met (e.g., missing environment variables,
    missing required files).
    """


_DEFAULT_MODAL_PROVIDER_NAME: Final[ProviderInstanceName] = ProviderInstanceName("modal")


class ModalAuthError(ProviderNotAuthorizedError):
    """Modal authentication failed due to missing or invalid token.

    A ``ProviderNotAuthorizedError`` (hence ``ProviderUnavailableError``) so read
    paths (``mngr list`` / ``gc`` / discovery) categorize it as a provider-
    inaccessible / unauthenticated failure consistently with the other cloud
    providers, while preserving the Modal-specific message and remediation.
    """

    def __init__(self, provider_name: ProviderInstanceName = _DEFAULT_MODAL_PROVIDER_NAME) -> None:
        message = (
            "Modal authentication failed. Token missing or invalid. "
            "You can disable the modal plugin by running "
            "'mngr config set --scope user plugins.modal.enabled false', "
            "or by passing --disable-plugin modal to individual commands. "
            "To configure modal credentials, see https://modal.com/docs/reference/modal.config"
        )
        # Initialize the ProviderError base directly so the Modal-specific message and
        # guidance are preserved verbatim (the ProviderUnavailableError base would
        # otherwise rewrite the message into the generic "is not available" shape).
        ProviderError.__init__(self, provider_name, message)
        self.short_reason = "Modal token missing or invalid"
        self.short_remediation = "run `uvx modal token set`"
        # The message already carries full remediation, so no separate help text.
        self.user_help_text = None


class ConfigError(MngrError):
    """Base class for config errors."""


class ConfigNotFoundError(ConfigError):
    """Config file not found."""


class ConfigParseError(ConfigError):
    """Failed to parse config file."""


class ConfigKeyNotFoundError(ConfigError, KeyError):
    """Configuration key not found."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"Key not found: {key}")


class ConfigStructureError(ConfigError, TypeError):
    """Invalid configuration structure."""


class InvalidKeyPathError(ConfigError, ValueError):
    """Raised when a config key path is empty or otherwise malformed."""


class ProviderTimeoutConfigError(ConfigError, ValueError):
    """Raised when a provider's discovery timeout fields are mis-ordered.

    The per-host and per-agent discovery timeouts must be below the provider
    error timeout, otherwise a single slow host could never surface as UNKNOWN
    before its whole provider is declared errored.
    """


class UnknownAgentTypeError(ConfigError):
    """Unknown agent type."""

    def __init__(self, agent_type: str) -> None:
        self.agent_type = agent_type
        super().__init__(f"Unknown agent type '{agent_type}'.")
        self.user_help_text = get_plugin_install_hint(agent_type)


class UnknownBackendError(ConfigError):
    """Unknown provider backend."""

    def __init__(self, backend_name: str, registered: list[str]) -> None:
        self.backend_name = backend_name
        self.registered = list(registered)
        registered_str = ", ".join(self.registered) or "(none)"
        message = f"Unknown provider backend: {backend_name}. Registered backends: {registered_str}"
        super().__init__(message)
        self.user_help_text = get_plugin_install_hint(backend_name, kind=PluginKind.PROVIDER)


class NestedTmuxError(MngrError):
    """Cannot attach to tmux session from inside another tmux session."""

    def __init__(self, session_name: str) -> None:
        self.session_name = session_name
        super().__init__(
            f"You're already in a tmux session. You can attach to the agent with:\n  tmux attach -t ={session_name}"
        )
        self.user_help_text = (
            "To allow mngr to attach automatically inside tmux, run:\n"
            "  mngr config set --scope user is_nested_tmux_allowed true"
        )


class BinaryNotInstalledError(MngrError):
    """Raised when a required system binary is not installed."""

    def __init__(self, binary: str, purpose: str, install_hint: str) -> None:
        self.user_help_text = install_hint
        super().__init__(f"{binary} is required for {purpose} but was not found on PATH")


class MalformedJsonlLineError(MngrError, ValueError):
    """Raised when a JSONL line is structurally invalid (e.g. not a JSON object, missing required envelope fields).

    The right fix is to track down whichever process is producing the bad line and stop it
    from doing so -- silently skipping corrupt input would just hide the underlying problem.
    Callers that need to tolerate end-of-file partial writes should use
    ``MalformedJsonLineWarner`` (which buffers a malformed line until the next non-empty
    line proves it wasn't a partial write).
    """


class JsonlFileShrankDuringScanError(MngrError):
    """Raised when a JSONL file being scanned backward was truncated or replaced between two of the scan's reads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(f"{path} shrank while it was being scanned")


class EventsFollowReaderDiedError(MngrError):
    """Raised when the reader tailing one event source of a follow dies, so the follow stops rather than go deaf."""

    def __init__(self, source_path: str, reader_error: BaseException) -> None:
        self.source_path = source_path
        source_description = f"source '{source_path}'" if source_path else "the root source"
        super().__init__(
            f"Stopped following events: the reader for {source_description} died "
            f"({type(reader_error).__name__}: {reader_error})"
        )
