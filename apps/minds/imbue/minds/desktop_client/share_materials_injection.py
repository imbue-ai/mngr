"""Manage a shared workspace's materials in the agent's secrets directory.

The share-gateway service inside the workspace watches
``data/.secrets/share.env`` (relay coordinates + relay token): the whole share
stack starts when it appears and stops when it is removed. The grants document
lives next to it at ``data/.secrets/share_grants.toml`` and is re-read by the
gateway on every request, so a grants update takes effect immediately without
restarting anything. Beside it, ``data/.secrets/share_identities.json`` holds
what this desktop knew of each account the document grants (the email and
display name the grant was resolved from), written whole with every grants
write: the workspace shell names a granted account that has not arrived yet
from it (the multiplayer spec, section 4.2), since the document carries ids
alone. Only this desktop writes it, and nothing inside the workspace does.

Every writer of the grants file inside the container (this desktop's exec
writes and the gateway's own invite upgrades) holds an exclusive ``flock`` on
``share_grants.toml.lock`` around its read-modify-write, so the two never tear
the document; the later whole-document write still wins. A desktop write made
over the document a read found compares the file with it under that same lock,
and writes only while they match.

An exec is several seconds against a remote workspace, so ``ShareStateReader``
answers reads of one workspace that overlap with one exec, and keeps the state
a read or a write last found, which a later write is made against.

A workspace on a template with the workspace routes serves the share state and
takes the grants over HTTP (``GET /api/workspace/sharing`` and
``PUT /api/workspace/sharing/grants``, see ``workspace_routes``): ``read_share_state``
and ``write_share_files`` use those where the workspace serves them. ``share.env``
itself, and every file of a workspace on an older template, is written via
``mngr exec`` through the shared warm-process ``MngrCaller``, base64-encoded in
transit so arbitrary emails and tokens never need shell quoting.
"""

import base64
import binascii
import json
import shlex
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from enum import auto
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.api_models import SharingGrantList
from imbue.minds.desktop_client.api_models import SharingGrantsDocument
from imbue.minds.desktop_client.data_types import ShareGatewayState
from imbue.minds.desktop_client.host_keyed_ttl_cache import HostKeyedTtlCache
from imbue.minds.desktop_client.identity_records import IdentityRecord
from imbue.minds.desktop_client.mngr_command import extract_exec_failure_detail
from imbue.minds.desktop_client.mngr_command import extract_exec_stdout
from imbue.minds.desktop_client.workspace_routes import BoundWorkspaceRoutes
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import READ_SHARING
from imbue.minds.desktop_client.workspace_routes import REPLACE_GRANTS
from imbue.minds.desktop_client.workspace_routes import ReplaceWorkspaceGrantsRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantList
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantListRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantedIdentity
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrants
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantsRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import call_bound_workspace_route
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs.workspace_command_contract import SHARE_GATEWAY_SERVICE_DIRECTORY
from imbue.mngr_imbue_cloud.wire import WireModel

_SHARE_ENV_FILE: Final[str] = "data/.secrets/share.env"
_SHARE_GRANTS_FILE: Final[str] = "data/.secrets/share_grants.toml"
# The lock every grants-file writer inside the container takes (the gateway's
# invite upgrade uses fcntl.flock on the same path).
_SHARE_GRANTS_LOCK_FILE: Final[str] = "data/.secrets/share_grants.toml.lock"
_SHARE_IDENTITIES_FILE: Final[str] = "data/.secrets/share_identities.json"
# The shell refuses any other version.
SHARE_IDENTITIES_FILE_VERSION: Final[int] = 1

# Where the workspace's share gateway reports how bringing the share stack up
# is going (see the template's share_gateway/retry_state.py): read by the
# readiness poll to explain a share that is not live yet.
_SHARE_GATEWAY_STATUS_FILE: Final[str] = "data/.state/share_gateway/status.json"

SHARE_EXEC_TIMEOUT_SECONDS: Final[float] = 60.0

# How long a read of a workspace's share state waits on the read already in flight: that read's own exec
# timeout, and a margin for the process around it.
_SHARE_STATE_READ_WAIT_SECONDS: Final[float] = SHARE_EXEC_TIMEOUT_SECONDS + 15.0

# What the sharing route answers for a grants file that is there and cannot be read.
_GRANTS_ERROR_UNREADABLE: Final[str] = "UNREADABLE"

# How long one gateway-status read is reused by the readiness poll (which
# fires every ~2 seconds; each read is an exec into the workspace).
_GATEWAY_STATUS_CACHE_TTL_SECONDS: Final[float] = 15.0
# How old an "up" status may be before it is read as unknown: the runner restamps a
# running stack's status every minute, so a stamp this old means nothing is alive to
# write it and the file's "up" is what it said before that, not what is true now.
_UP_STATUS_STALE_AFTER_SECONDS: Final[float] = 5 * 60.0


class ShareInjectionError(RuntimeError):
    """Raised when the share materials could not be written into the agent."""


class ShareStateUnreadError(ShareInjectionError):
    """Raised when a read of the workspace's share state never landed (a failed exec, or output that is not the probe's)."""


class ShareGrantsUnreadableError(ShareInjectionError):
    """Raised when the workspace holds a grants document that cannot be read back."""


class ShareWorkspaceTooNewError(ShareInjectionError):
    """Raised when a workspace's grants are not read, or its share files not written, because the workspace is
    too new for this build to act inside."""


class MachineSharingLockRegistry(MutableModel):
    """Per-machine locks serializing the desktop backend's sharing writes.

    Two concurrent sharing edits for one machine (the share panel open from the
    titlebar and the workspace list, or two windows) would otherwise run their
    full-document replaces fully interleaved; the machine-sharing handlers hold
    this lock so one machine's edits serialize regardless of which panel or
    window they came from.
    """

    _lock_by_host_id: dict[str, threading.Lock] = PrivateAttr(default_factory=dict)
    _registry_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def get_lock(self, host_id: str) -> threading.Lock:
        with self._registry_lock:
            lock = self._lock_by_host_id.get(host_id)
            if lock is None:
                lock = threading.Lock()
                self._lock_by_host_id[host_id] = lock
            return lock


def build_share_env_text(
    workspace_domain: str,
    relay_token: str,
    connector_url: str,
    broker_url: str,
    # The hosted web chrome's origin, allowed to embed the workspace and probe
    # its gateway /_health; empty leaves the chrome locked out (pre-web shape).
    chrome_origin: str,
) -> str:
    """Render share.env in the shape the workspace's share-gateway parses.

    Deliberately carries NO relay endpoint: the gateway fetches its current
    relay set from the connector's assignment endpoint (relay-token auth) and
    re-polls, so fleet changes never require re-injecting materials.
    """
    lines = [
        f"export SHARE_WORKSPACE_DOMAIN={workspace_domain}",
        f"export SHARE_RELAY_TOKEN={relay_token}",
        f"export SHARE_CONNECTOR_URL={connector_url}",
        f"export SHARE_BROKER_URL={broker_url}",
    ]
    if chrome_origin:
        lines.append(f"export SHARE_CHROME_ORIGIN={chrome_origin}")
    return "\n".join(lines) + "\n"


def _toml_string_array(values: list[str]) -> str:
    """Render a list of plain strings as a TOML array (json-style quoting is valid TOML here)."""
    quoted = ", ".join('"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values)
    return f"[{quoted}]"


def render_grants_toml(workspace_grants: dict[str, list[str]], service_grants: dict[str, dict[str, list[str]]]) -> str:
    """Render the grants document the workspace gateway evaluates.

    ``workspace_grants`` is ``{"users": [...], "emails": [...], "email_domains": [...]}``;
    ``service_grants`` maps service name to the same shape. Values are emitted
    as TOML string arrays (json-style quoting is valid TOML for plain strings).
    ``users`` holds grantee user ids (matched first by the gateway); ``emails``
    entries are invites the gateway upgrades to user ids on first visit.
    """
    lines = ["[workspace]", *_grant_list_lines(workspace_grants)]
    for service_name in sorted(service_grants):
        lines.append("")
        lines.append(f"[services.{_quote_toml_key(service_name)}]")
        lines.extend(_grant_list_lines(service_grants[service_name]))
    return "\n".join(lines) + "\n"


def _grant_list_lines(grants: dict[str, list[str]]) -> list[str]:
    return [
        f"users = {_toml_string_array(grants.get('users', []))}",
        f"emails = {_toml_string_array(grants.get('emails', []))}",
        f"email_domains = {_toml_string_array(grants.get('email_domains', []))}",
    ]


def _quote_toml_key(key: str) -> str:
    if key.replace("-", "").replace("_", "").isalnum():
        return key
    return '"' + key.replace("\\", "\\\\").replace('"', '\\"') + '"'


def atomic_write_clause(relative_path: str, content: str, tmp_var: str) -> str:
    """One shell clause atomically writing ``content`` (base64 in transit) to ``relative_path``.

    Shared with the workspace profile writer (``workspace_profile_writer.py``), which
    materializes the profile snapshot through the same exec shape.

    The tmp name comes from mktemp, never a fixed `<path>.tmp`: two
    concurrent writers sharing one tmp path interleave their bytes and the
    loser's mv publishes a corrupted file. With a unique tmp per write the
    final mv stays atomic for readers and the last writer wins whole.
    """
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    directory, _, filename = relative_path.rpartition("/")
    return (
        f'mkdir -p {directory} && {tmp_var}="$(mktemp {directory}/.{filename}.XXXXXX)" '
        f"&& printf '%s' {encoded} | base64 -d > \"${tmp_var}\" "
        f'&& mv "${tmp_var}" {relative_path}'
    )


@pure
def render_share_identities_json(identities: Mapping[str, IdentityRecord]) -> str:
    """The identities sidecar as the workspace shell reads it: each granted account's email and display name by id."""
    document = {
        "version": SHARE_IDENTITIES_FILE_VERSION,
        "identities": {
            user_id: {"email": record.email, "display_name": record.display_name}
            for user_id, record in identities.items()
        },
    }
    # sort_keys orders the ids too, so an unchanged set renders byte-identically.
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _locked_grants_write_clause(grants_toml_text: str) -> str:
    """The grants write, run under the grants-file lock so it never interleaves with the gateway's upgrade.

    ``flock`` runs the write in a child shell that holds the lock for exactly
    the duration of the atomic replace; the lock file itself is created on
    first use (``mkdir -p`` covers a first share).
    """
    write_clause = atomic_write_clause(_SHARE_GRANTS_FILE, grants_toml_text, "tmp_grants")
    directory = _SHARE_GRANTS_LOCK_FILE.rpartition("/")[0]
    return f"mkdir -p {directory} && flock {_SHARE_GRANTS_LOCK_FILE} sh -c {shlex.quote(write_clause)}"


def provision_share_files_in_agent(
    agent_address: str,
    # None means "share.env only" (a stale-domain repair): the grants document
    # the workspace already holds is left exactly as it is.
    grants_toml_text: str | None,
    # What this desktop knows of the accounts the document grants (see
    # ``render_share_identities_json``); it rides a grants write only.
    identities_json_text: str | None,
    # None means "grants only" (the grants-only update path); the running
    # gateway re-reads grants per request, so share.env is untouched and the
    # tunnel never restarts.
    share_env_text: str | None,
    mngr_caller: MngrCaller,
) -> None:
    """Write a share's files into the agent in ONE exec round trip.

    Ordering inside the script matters: the identities land before the grants
    document, which lands BEFORE share.env, because the share-gateway brings
    the whole stack up the moment share.env appears -- the grants must already
    be in place by then -- and the shell re-reads the roster when the grants
    change, by which time the names it falls back to should be there. The
    grants write runs under the grants-file lock (see the module docstring).
    """
    if identities_json_text is not None and grants_toml_text is None:
        raise ShareInjectionError(
            f"Refusing to write share identities into agent {agent_address} without the grants they belong to"
        )
    clauses: list[str] = []
    if identities_json_text is not None:
        clauses.append(atomic_write_clause(_SHARE_IDENTITIES_FILE, identities_json_text, "tmp_identities"))
    if grants_toml_text is not None:
        clauses.append(_locked_grants_write_clause(grants_toml_text))
    if share_env_text is not None:
        clauses.append(atomic_write_clause(_SHARE_ENV_FILE, share_env_text, "tmp_env"))
    if not clauses:
        raise ShareInjectionError(f"Nothing to write into agent {agent_address}: no grants and no share.env given")
    with get_profiler().span(
        "sharing.write_share_files",
        agent_address=agent_address,
        has_grants=grants_toml_text is not None,
        has_share_env=share_env_text is not None,
    ):
        result = mngr_caller.call(
            ["exec", agent_address, " && ".join(clauses)],
            timeout=SHARE_EXEC_TIMEOUT_SECONDS,
        )
    if result.returncode != 0:
        raise ShareInjectionError(f"Failed to write share files into agent {agent_address}: {result.stderr.strip()}")


# Marker lines the state probe prints (parsed out of the exec JSON envelope so
# an SSH-level failure stays distinguishable from a negative answer).
_PROBE_GATEWAY_PREFIX: Final[str] = "MNGR_SHARE_GATEWAY="
_PROBE_SHARE_ENV_PREFIX: Final[str] = "MNGR_SHARE_ENV="
_PROBE_GRANTS_B64_PREFIX: Final[str] = "MNGR_SHARE_GRANTS_B64="
_PROBE_ABSENT_VALUE: Final[str] = "ABSENT"
_PROBE_UNREADABLE_VALUE: Final[str] = "UNREADABLE"

# One script answering everything the publish flow needs to know about the
# workspace, so the whole read costs a single exec round trip. The grants read
# is checked (a failed redirect/read fails the command substitution) so a
# document that exists but could not be read reports UNREADABLE and raises,
# rather than looking absent and being replaced. `echo | tr` rather than
# `base64 -w0`: the workspace is a Debian container today, but the pipe form
# works on any base64 (echo is safe here -- base64 output never starts with a
# dash and carries no escapes).
_PROBE_SHARE_STATE_SCRIPT: Final[str] = (
    f"if test -d {SHARE_GATEWAY_SERVICE_DIRECTORY}; then echo {_PROBE_GATEWAY_PREFIX}1; "
    f"else echo {_PROBE_GATEWAY_PREFIX}0; fi; "
    f"if test -f {_SHARE_ENV_FILE}; then echo {_PROBE_SHARE_ENV_PREFIX}1; "
    f"else echo {_PROBE_SHARE_ENV_PREFIX}0; fi; "
    f"if test -f {_SHARE_GRANTS_FILE}; then "
    f'if grants_b64="$(base64 < {_SHARE_GRANTS_FILE})"; then '
    f'echo "{_PROBE_GRANTS_B64_PREFIX}$(echo "$grants_b64" | tr -d \'\\n\')"; '
    f"else echo {_PROBE_GRANTS_B64_PREFIX}{_PROBE_UNREADABLE_VALUE}; fi; "
    f"else echo {_PROBE_GRANTS_B64_PREFIX}{_PROBE_ABSENT_VALUE}; fi"
)


class ShareAgentProbe(FrozenModel):
    """One-exec snapshot of the share-related state inside a workspace."""

    has_gateway: bool = Field(
        description=(
            "Whether the template ships the share-gateway service. Workspaces from a "
            "pre-share-gateway template (minds-v0.3.11 and older) have nothing watching "
            "share.env, so a workspace published from one can never come up. "
            "CLEANUP: this signal (and its caller's refusal) can be removed once no supported "
            "workspaces predate the share gateway -- i.e. after the first post-v0.3.11 release "
            "is deployed and the remaining old workspaces have run update-self."
        )
    )
    has_share_env: bool = Field(
        description=(
            "Whether share.env is present (the share stack's on-switch). Distinguishes a "
            "published workspace from one whose earlier publish failed between the "
            "connector-side create and the injection."
        )
    )
    grants_toml_text: str | None = Field(
        description="The current grants document's content, or None when no document exists."
    )


def read_share_state_from_agent(agent_address: str, mngr_caller: MngrCaller) -> ShareAgentProbe:
    """Read the workspace's share state (gateway, share.env, grants) in one exec.

    A read that never landed (``--no-start``: a stopped workspace, or one that
    did not answer; or output that is not the probe's) raises
    :class:`ShareStateUnreadError` rather than reporting everything absent, so
    a workspace that was never asked is not mistaken for one too old to share,
    nor an unreadable policy for an empty one. A document that exists but could
    not be read (the script's UNREADABLE marker), or whose payload cannot be
    decoded, raises :class:`ShareGrantsUnreadableError` for the same reason.
    """
    started_at = time.monotonic()
    with get_profiler().span("sharing.probe_share_state", agent_address=agent_address):
        result = mngr_caller.call(
            ["exec", agent_address, _PROBE_SHARE_STATE_SCRIPT, "--no-start", "--format", "json"],
            timeout=SHARE_EXEC_TIMEOUT_SECONDS,
        )
    logger.debug(
        "Read the share state of {} from the workspace in {:.1f}s: returncode={} timed_out={}",
        agent_address,
        time.monotonic() - started_at,
        result.returncode,
        result.is_timed_out,
    )
    return _share_state_from_probe_output(agent_address, _share_script_stdout(agent_address, result))


def _share_script_stdout(agent_address: str, result: MngrCallResult) -> str:
    """What a share script printed inside the workspace; raises :class:`ShareStateUnreadError` when the exec did not land."""
    if result.returncode != 0:
        raise ShareStateUnreadError(
            f"Could not read the share state of agent {agent_address}: {result.stderr.strip() or 'exec failed'}"
        )
    stdout = extract_exec_stdout(result.stdout)
    if stdout is None:
        raise ShareStateUnreadError(
            f"Could not read the share state of agent {agent_address}: unrecognized exec output"
        )
    return stdout


@pure
def _marker_values(stdout: str, prefixes: Sequence[str]) -> dict[str, str]:
    """The value after each marker prefix that starts a line of ``stdout``; the last line wins."""
    value_by_prefix: dict[str, str] = {}
    for line in stdout.splitlines():
        for prefix in prefixes:
            if line.startswith(prefix):
                value_by_prefix[prefix] = line[len(prefix) :].strip()
    return value_by_prefix


def _share_state_from_probe_output(agent_address: str, stdout: str) -> ShareAgentProbe:
    """The share state the probe's marker lines report; raises as :func:`read_share_state_from_agent` does."""
    value_by_prefix = _marker_values(
        stdout, (_PROBE_GATEWAY_PREFIX, _PROBE_SHARE_ENV_PREFIX, _PROBE_GRANTS_B64_PREFIX)
    )
    if _PROBE_GATEWAY_PREFIX not in value_by_prefix or _PROBE_SHARE_ENV_PREFIX not in value_by_prefix:
        raise ShareStateUnreadError(
            f"Could not read the share state of agent {agent_address}: the probe's markers are missing from its output"
        )
    grants_value = value_by_prefix.get(_PROBE_GRANTS_B64_PREFIX, _PROBE_ABSENT_VALUE)
    if grants_value == _PROBE_UNREADABLE_VALUE:
        raise ShareGrantsUnreadableError(
            f"The share grants document in agent {agent_address} exists but could not be read"
        )
    if grants_value == _PROBE_ABSENT_VALUE or not grants_value:
        # An empty value is an empty (whitespace-free) document: the checked
        # read means a failed one reports UNREADABLE above, and an empty file
        # grants nobody -- same as absent (read_share_grants_from_agent agrees).
        grants_toml_text = None
    else:
        try:
            grants_toml_text = base64.b64decode(grants_value).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ShareGrantsUnreadableError(
                f"Could not decode the share grants read from agent {agent_address}: {exc}"
            ) from exc
    return ShareAgentProbe(
        has_gateway=value_by_prefix.get(_PROBE_GATEWAY_PREFIX) == "1",
        has_share_env=value_by_prefix.get(_PROBE_SHARE_ENV_PREFIX) == "1",
        grants_toml_text=grants_toml_text,
    )


class ShareGrantsWrite(FrozenModel):
    """A grants document to store in a workspace, with what this desktop knows of the accounts it grants."""

    document: SharingGrantsDocument = Field(description="The whole grants document, already normalized")
    identities: dict[str, IdentityRecord] = Field(description="The granted accounts' identities, by user id")


@pure
def _grant_list_to_plain(entry: SharingGrantList | WorkspaceGrantList) -> dict[str, list[str]]:
    return {"users": list(entry.users), "emails": list(entry.emails), "email_domains": list(entry.email_domains)}


@pure
def render_grants_document_toml(grants: SharingGrantsDocument | WorkspaceGrants) -> str:
    """The document in the TOML the workspace gateway reads."""
    return render_grants_toml(
        _grant_list_to_plain(grants.workspace),
        {name: _grant_list_to_plain(entry) for name, entry in grants.services.items()},
    )


class KnownShareState(FrozenModel):
    """The share state this app last read from a workspace, or left it in, and when."""

    state: ShareAgentProbe = Field(description="The workspace's share state")
    known_at: float = Field(description="When it was read or written, by the reader's clock")


class _ShareStateReadInFlight(MutableModel):
    """One exec reading a workspace's share state, whose outcome every read of the workspace arriving meanwhile shares."""

    write_epoch: int = Field(frozen=True, description="The workspace's write epoch when the exec started")
    waiting_read_count: int = Field(default=0, description="How many reads are waiting on this one's outcome")
    _is_finished: threading.Event = PrivateAttr(default_factory=threading.Event)
    _state: ShareAgentProbe | None = PrivateAttr(default=None)
    _error: ShareInjectionError | None = PrivateAttr(default=None)

    def finish(self, state: ShareAgentProbe | None, error: ShareInjectionError | None) -> None:
        self._state = state
        self._error = error
        self._is_finished.set()

    def wait_for_outcome(self, agent_address: str) -> ShareAgentProbe:
        """The state the exec read; raises what it raised, or :class:`ShareStateUnreadError` when it never answered."""
        if not self._is_finished.wait(timeout=_SHARE_STATE_READ_WAIT_SECONDS):
            raise ShareStateUnreadError(
                f"Could not read the share state of agent {agent_address}: the read in flight never answered"
            )
        if self._error is not None:
            raise type(self._error)(str(self._error)) from self._error
        if self._state is None:
            raise ShareStateUnreadError(
                f"Could not read the share state of agent {agent_address}: the read in flight failed"
            )
        return self._state


class _ReadOutcome(MutableModel):
    """What one exec of the probe came to, filled in as it ends."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    state: ShareAgentProbe | None = Field(default=None, description="The state it read; None when it read none")
    error: ShareInjectionError | None = Field(default=None, description="Why it read none, when it said why")


class ShareStateReader(MutableModel):
    """Reads workspaces' share state one exec at a time per workspace, and keeps the state each was last known in.

    A read that arrives while another of the same workspace is in flight waits for that one's answer, unless a
    write to the workspace has started since that read did. What a read finds and what a write leaves
    (``write_share_files_then_read_share_state``) is kept, so a later write can be made against it instead of
    reading the workspace again first.
    """

    clock: Callable[[], float] = Field(
        default=time.monotonic, frozen=True, description="The clock a known state is aged by, in seconds"
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _read_in_flight_by_agent_address: dict[str, _ShareStateReadInFlight] = PrivateAttr(default_factory=dict)
    _write_epoch_by_agent_address: dict[str, int] = PrivateAttr(default_factory=dict)
    _known_state_by_agent_address: dict[str, KnownShareState] = PrivateAttr(default_factory=dict)

    def read(self, agent_address: str, mngr_caller: MngrCaller) -> ShareAgentProbe:
        """The workspace's share state, from the probe or from the read already in flight.

        Raises as :func:`read_share_state_from_agent` does.
        """
        in_flight, is_joining = self._join_or_start_read(agent_address)
        if is_joining:
            with get_profiler().span("sharing.wait_for_share_state_read", agent_address=agent_address):
                return in_flight.wait_for_outcome(agent_address)
        with self._answering(agent_address, in_flight) as outcome:
            state = read_share_state_from_agent(agent_address, mngr_caller)
            outcome.state = state
        return state

    def _join_or_start_read(self, agent_address: str) -> tuple[_ShareStateReadInFlight, bool]:
        """The read to wait on (and True), or a new one this caller runs (and False)."""
        with self._lock:
            write_epoch = self._write_epoch_by_agent_address.get(agent_address, 0)
            in_flight = self._read_in_flight_by_agent_address.get(agent_address)
            if in_flight is not None and in_flight.write_epoch == write_epoch:
                in_flight.waiting_read_count += 1
                return in_flight, True
            started = _ShareStateReadInFlight(write_epoch=write_epoch)
            self._read_in_flight_by_agent_address[agent_address] = started
            return started, False

    @contextmanager
    def _answering(
        self, agent_address: str, in_flight: _ShareStateReadInFlight
    ) -> Generator[_ReadOutcome, None, None]:
        """Hand the reads waiting on ``in_flight`` whatever it read, however the read ends."""
        outcome = _ReadOutcome()
        try:
            yield outcome
        except ShareInjectionError as exc:
            outcome.error = exc
            raise
        finally:
            self._finish_read(agent_address, in_flight, outcome)

    def _finish_read(self, agent_address: str, in_flight: _ShareStateReadInFlight, outcome: _ReadOutcome) -> None:
        with self._lock:
            if self._read_in_flight_by_agent_address.get(agent_address) is in_flight:
                del self._read_in_flight_by_agent_address[agent_address]
            # A read that a write overtook says nothing of what the workspace holds now.
            if in_flight.write_epoch == self._write_epoch_by_agent_address.get(agent_address, 0):
                if outcome.state is not None:
                    self._known_state_by_agent_address[agent_address] = KnownShareState(
                        state=outcome.state, known_at=self.clock()
                    )
                else:
                    self._known_state_by_agent_address.pop(agent_address, None)
        in_flight.finish(outcome.state, outcome.error)

    def count_reads_waiting(self, agent_address: str) -> int:
        """How many reads of the workspace are waiting on the one in flight."""
        with self._lock:
            in_flight = self._read_in_flight_by_agent_address.get(agent_address)
            return in_flight.waiting_read_count if in_flight is not None else 0

    @contextmanager
    def writing(self, agent_address: str) -> Generator[None, None, None]:
        """Mark a write to the workspace's share files, which no read in flight from before it may answer for.

        What was known of the workspace is dropped as the write starts; a write that reads the state back keeps
        what it read (:meth:`remember`).
        """
        with self._lock:
            self._advance_write_epoch(agent_address)
            self._known_state_by_agent_address.pop(agent_address, None)
        try:
            yield
        finally:
            with self._lock:
                self._advance_write_epoch(agent_address)

    def _advance_write_epoch(self, agent_address: str) -> None:
        """Move the workspace's write epoch on; the caller holds the lock."""
        self._write_epoch_by_agent_address[agent_address] = (
            self._write_epoch_by_agent_address.get(agent_address, 0) + 1
        )

    def remember(self, agent_address: str, state: ShareAgentProbe) -> None:
        with self._lock:
            self._known_state_by_agent_address[agent_address] = KnownShareState(state=state, known_at=self.clock())

    def known_state(self, agent_address: str) -> KnownShareState | None:
        with self._lock:
            return self._known_state_by_agent_address.get(agent_address)


class AnyGrantsDocument(FrozenModel):
    """A grants write that replaces whatever document the workspace holds."""


class GrantsDocumentRead(FrozenModel):
    """A grants write that lands only while the workspace still holds the document a read found."""

    grants_toml_text: str | None = Field(description="The document as the read found it; None when it found none")


class GuardedGrantsWrite(FrozenModel):
    """A grants document to store, and which document already in the workspace it may replace."""

    grants_write: ShareGrantsWrite = Field(description="The document to store, with the identities beside it")
    replaced_document: AnyGrantsDocument | GrantsDocumentRead = Field(
        description="Which document already in the workspace the write may replace"
    )


class ShareFileWriteOutcome(UpperCaseStrEnum):
    """What a write that reads the share state back in the same exec did to one share file."""

    WRITTEN = auto()
    # The grants document was no longer the one the write was made over, so it was left as it was.
    CHANGED = auto()
    FAILED = auto()
    # Nothing was asked of the file, or the workspace has no share gateway to write it for.
    UNTOUCHED = auto()


class ShareFilesWrittenAndRead(FrozenModel):
    """A write to a workspace's share files, and the share state read back in the same exec."""

    grants_outcome: ShareFileWriteOutcome = Field(description="What the write did to the grants document")
    share_env_outcome: ShareFileWriteOutcome = Field(description="What the write did to share.env")
    state: ShareAgentProbe = Field(description="The share state read back after the write")
    failure_detail: str = Field(description="What the workspace said of a failed write; '' when none failed")


_GRANTS_WRITE_PREFIX: Final[str] = "MNGR_SHARE_GRANTS_WRITE="
_SHARE_ENV_WRITE_PREFIX: Final[str] = "MNGR_SHARE_ENV_WRITE="
_SHARE_CLEARED_PREFIX: Final[str] = "MNGR_SHARE_CLEARED="

# Sets ``current`` to the grants document base64-encoded on one line (empty for an empty file), ABSENT when
# there is none, or UNREADABLE when it is there and cannot be read: the probe's own reading of the file.
_CURRENT_GRANTS_CLAUSE: Final[str] = (
    f"if test -f {_SHARE_GRANTS_FILE}; then "
    f'if grants_b64="$(base64 < {_SHARE_GRANTS_FILE})"; then '
    f'current="$(echo "$grants_b64" | tr -d \'\\n\')"; '
    f"else current={_PROBE_UNREADABLE_VALUE}; fi; "
    f"else current={_PROBE_ABSENT_VALUE}; fi"
)


@pure
def _grants_document_test(replaced_document: AnyGrantsDocument | GrantsDocumentRead) -> str:
    """The shell test that passes while the workspace holds a document the write may replace."""
    match replaced_document:
        case AnyGrantsDocument():
            return "true"
        case GrantsDocumentRead():
            return _grants_document_read_test(replaced_document.grants_toml_text)
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _grants_document_read_test(grants_toml_text: str | None) -> str:
    """The shell test that passes while the workspace holds exactly the document a read found (None: no document,
    which an empty file counts as)."""
    if grants_toml_text is None:
        return f'[ "$current" = {_PROBE_ABSENT_VALUE} ] || [ -z "$current" ]'
    encoded = base64.b64encode(grants_toml_text.encode("utf-8")).decode("ascii")
    return f'[ "$current" = "{encoded}" ]'


@pure
def _guarded_grants_write_step(guarded_write: GuardedGrantsWrite) -> str:
    """Shell setting ``grants_outcome`` to what the write did: WRITTEN, CHANGED, or FAILED.

    The comparison and the write run together under the grants-file lock, so the gateway's invite upgrade
    cannot land between them; the identities land before the document they belong to.
    """
    write = guarded_write.grants_write
    store = (
        f"{atomic_write_clause(_SHARE_IDENTITIES_FILE, render_share_identities_json(write.identities), 'tmp_identities')}"
        f" && {atomic_write_clause(_SHARE_GRANTS_FILE, render_grants_document_toml(write.document), 'tmp_grants')}"
    )
    under_lock = (
        f"{_CURRENT_GRANTS_CLAUSE}; "
        f"if {_grants_document_test(guarded_write.replaced_document)}; then "
        f"if {store}; then echo {ShareFileWriteOutcome.WRITTEN}; else echo {ShareFileWriteOutcome.FAILED}; fi; "
        f"else echo {ShareFileWriteOutcome.CHANGED}; fi"
    )
    lock_directory = _SHARE_GRANTS_LOCK_FILE.rpartition("/")[0]
    return (
        f'grants_outcome="$(mkdir -p {lock_directory} && flock {_SHARE_GRANTS_LOCK_FILE} sh -c '
        f'{shlex.quote(under_lock)} || echo {ShareFileWriteOutcome.FAILED})"'
    )


@pure
def _write_then_probe_script(guarded_write: GuardedGrantsWrite | None, share_env_text: str | None) -> str:
    """One script writing the grants and then share.env, where the workspace has the share gateway, then probing.

    Each write reports its outcome on a marker line ahead of the probe's own. share.env lands only once the
    grants have (the gateway brings the whole stack up the moment it appears), but beside a document the
    guarded write left alone.
    """
    grants_step = (
        _guarded_grants_write_step(guarded_write)
        if guarded_write is not None
        else f"grants_outcome={ShareFileWriteOutcome.UNTOUCHED}"
    )
    share_env_step = (
        f'if [ "$grants_outcome" != {ShareFileWriteOutcome.FAILED} ] && '
        f"{atomic_write_clause(_SHARE_ENV_FILE, share_env_text, 'tmp_env')}; "
        f"then echo {_SHARE_ENV_WRITE_PREFIX}{ShareFileWriteOutcome.WRITTEN}; "
        f"else echo {_SHARE_ENV_WRITE_PREFIX}{ShareFileWriteOutcome.FAILED}; fi; "
        if share_env_text is not None
        else ""
    )
    return (
        f"if test -d {SHARE_GATEWAY_SERVICE_DIRECTORY}; then {grants_step}; "
        f'echo "{_GRANTS_WRITE_PREFIX}$grants_outcome"; {share_env_step}fi; '
        f"{_PROBE_SHARE_STATE_SCRIPT}"
    )


def _write_outcome(value_by_prefix: Mapping[str, str], prefix: str) -> ShareFileWriteOutcome:
    """The outcome a marker line reports; UNTOUCHED when the script printed none."""
    value = value_by_prefix.get(prefix)
    if value is None:
        return ShareFileWriteOutcome.UNTOUCHED
    try:
        return ShareFileWriteOutcome(value)
    except ValueError:
        logger.warning("Read an unrecognized share file write outcome {!r} as a failed write", value)
        return ShareFileWriteOutcome.FAILED


def write_share_files_then_read_share_state(
    agent_address: str,
    # None leaves the grants document the workspace holds as it is.
    guarded_write: GuardedGrantsWrite | None,
    # None leaves share.env as it is.
    share_env_text: str | None,
    mngr_caller: MngrCaller,
    share_state_reader: ShareStateReader,
) -> ShareFilesWrittenAndRead:
    """Write a share's files into a workspace on a template from before the workspace routes, and read its share
    state back, in one exec.

    The exec never starts a stopped workspace. Raises as :func:`read_share_state_from_agent` does when the exec
    did not land or the state read back cannot be read; a write that ran and failed is reported in the outcome,
    with what the workspace said of it. What was read back is kept by ``share_state_reader``.
    """
    if guarded_write is None and share_env_text is None:
        raise ShareInjectionError(f"Nothing to write into agent {agent_address}: no grants and no share.env given")
    script = _write_then_probe_script(guarded_write, share_env_text)
    with share_state_reader.writing(agent_address):
        with get_profiler().span(
            "sharing.write_share_files",
            agent_address=agent_address,
            has_grants=guarded_write is not None,
            has_share_env=share_env_text is not None,
            is_read_back=True,
        ):
            result = mngr_caller.call(
                ["exec", agent_address, script, "--no-start", "--format", "json"],
                timeout=SHARE_EXEC_TIMEOUT_SECONDS,
            )
        stdout = _share_script_stdout(agent_address, result)
        value_by_prefix = _marker_values(stdout, (_GRANTS_WRITE_PREFIX, _SHARE_ENV_WRITE_PREFIX))
        state = _share_state_from_probe_output(agent_address, stdout)
        share_state_reader.remember(agent_address, state)
    grants_outcome = _write_outcome(value_by_prefix, _GRANTS_WRITE_PREFIX)
    share_env_outcome = _write_outcome(value_by_prefix, _SHARE_ENV_WRITE_PREFIX)
    is_failed = ShareFileWriteOutcome.FAILED in (grants_outcome, share_env_outcome)
    return ShareFilesWrittenAndRead(
        grants_outcome=grants_outcome,
        share_env_outcome=share_env_outcome,
        state=state,
        failure_detail=(extract_exec_failure_detail(result.stdout) or "the write failed") if is_failed else "",
    )


def clear_share_publication_then_read_share_state(
    agent_address: str, mngr_caller: MngrCaller, share_state_reader: ShareStateReader
) -> ShareAgentProbe:
    """Remove share.env and the gateway's status file, keeping the grants document, and read the share state the
    removal left, in one exec that never starts a stopped workspace.

    Raises as :func:`read_share_state_from_agent` does when the state cannot be read back; a removal that ran
    and failed is logged, and the state read back says what is still there.
    """
    script = (
        f"if rm -f {_SHARE_ENV_FILE} {_SHARE_GATEWAY_STATUS_FILE}; "
        f"then echo {_SHARE_CLEARED_PREFIX}1; else echo {_SHARE_CLEARED_PREFIX}0; fi; "
        f"{_PROBE_SHARE_STATE_SCRIPT}"
    )
    with share_state_reader.writing(agent_address):
        with get_profiler().span("sharing.clear_share_publication", agent_address=agent_address):
            result = mngr_caller.call(
                ["exec", agent_address, script, "--no-start", "--format", "json"],
                timeout=SHARE_EXEC_TIMEOUT_SECONDS,
            )
        stdout = _share_script_stdout(agent_address, result)
        if _marker_values(stdout, (_SHARE_CLEARED_PREFIX,)).get(_SHARE_CLEARED_PREFIX) != "1":
            logger.warning(
                "Failed to clear share files from agent {}: {}",
                agent_address,
                extract_exec_failure_detail(result.stdout) or "rm failed",
            )
        state = _share_state_from_probe_output(agent_address, stdout)
        share_state_reader.remember(agent_address, state)
    return state


def is_share_state_kept_by_command(routes: BoundWorkspaceRoutes | None) -> bool:
    """Whether the workspace's share state is read and written by ``mngr exec``: its status names no sharing route.

    False for a workspace whose status could not be asked, so a read through its route reports it unreached.
    """
    if routes is None:
        return True
    status = routes.client.read_status(routes.agent_id)
    match status.reach:
        case WorkspaceRouteReach.NOT_SERVED:
            return True
        case WorkspaceRouteReach.SERVED:
            return not status.is_serving(WorkspaceOperation.SHARING_READ)
        case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED | WorkspaceRouteReach.NEWER_WORKSPACE:
            return False
        case _ as unreachable:
            assert_never(unreachable)


def read_share_state(
    agent_address: str,
    mngr_caller: MngrCaller,
    routes: BoundWorkspaceRoutes | None,
    share_state_reader: ShareStateReader,
) -> ShareAgentProbe:
    """The workspace's share state, from its sharing route where it serves one, else from the one-exec probe.

    Raises as :func:`read_share_state_from_agent` does: :class:`ShareStateUnreadError` for a read that never
    landed (the workspace was not reached, or its route failed), and :class:`ShareGrantsUnreadableError` for a
    grants document that is there and cannot be read. A workspace that serves the route has the share gateway.
    """
    call = call_bound_workspace_route(routes, READ_SHARING, None, SHARE_EXEC_TIMEOUT_SECONDS)
    match call.reach:
        case WorkspaceRouteReach.NOT_SERVED:
            # CLEANUP: drop the probe (and ``read_share_state_from_agent``) once SECURITY_FLOOR_VERSION reaches
            # the first template release that serves the workspace routes.
            return share_state_reader.read(agent_address, mngr_caller)
        case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED:
            raise ShareStateUnreadError(
                f"Could not read the share state of agent {agent_address}: {call.failure_detail}"
            )
        case WorkspaceRouteReach.NEWER_WORKSPACE:
            raise ShareStateUnreadError(NEWER_WORKSPACE_SENTENCE)
        case WorkspaceRouteReach.SERVED:
            state = call.answer
            if state is None:
                refusal = call.refusal.detail if call.refusal is not None else ""
                raise ShareStateUnreadError(f"Could not read the share state of agent {agent_address}: {refusal}")
            if state.grants_error == _GRANTS_ERROR_UNREADABLE:
                raise ShareGrantsUnreadableError(
                    f"The share grants document in agent {agent_address} exists but could not be read"
                )
            grants_toml_text = render_grants_document_toml(state.grants) if state.grants is not None else None
            return ShareAgentProbe(has_gateway=True, has_share_env=state.is_shared, grants_toml_text=grants_toml_text)
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _grant_list_request(entry: SharingGrantList) -> WorkspaceGrantListRequest:
    return WorkspaceGrantListRequest(users=entry.users, emails=entry.emails, email_domains=entry.email_domains)


def _is_grants_written_through_route(
    agent_address: str, grants_write: ShareGrantsWrite, routes: BoundWorkspaceRoutes | None
) -> bool:
    """Store the grants through the workspace's grants route; False when it serves none and the command is to run.

    Raises :class:`ShareInjectionError` when the route was not reached, failed, or refused the document.
    """
    request = ReplaceWorkspaceGrantsRequest(
        grants=WorkspaceGrantsRequest(
            workspace=_grant_list_request(grants_write.document.workspace),
            services={name: _grant_list_request(entry) for name, entry in grants_write.document.services.items()},
        ),
        identities={
            user_id: WorkspaceGrantedIdentity(email=record.email, display_name=record.display_name)
            for user_id, record in grants_write.identities.items()
        },
    )
    call = call_bound_workspace_route(routes, REPLACE_GRANTS, request, SHARE_EXEC_TIMEOUT_SECONDS)
    match call.reach:
        case WorkspaceRouteReach.NOT_SERVED:
            return False
        case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED:
            raise ShareInjectionError(f"Failed to write share files into agent {agent_address}: {call.failure_detail}")
        case WorkspaceRouteReach.NEWER_WORKSPACE:
            raise ShareWorkspaceTooNewError(NEWER_WORKSPACE_SENTENCE)
        case WorkspaceRouteReach.SERVED:
            if call.answer is None:
                refusal = call.refusal.detail if call.refusal is not None else ""
                raise ShareInjectionError(f"Agent {agent_address} refused the grants document: {refusal}")
            return True
        case _ as unreachable:
            assert_never(unreachable)


def write_share_files(
    agent_address: str,
    # None means "share.env only" (a stale-domain repair): the grants document the workspace already holds
    # is left exactly as it is.
    grants_write: ShareGrantsWrite | None,
    # None means "grants only"; the running gateway re-reads grants per request, so share.env is untouched
    # and the tunnel never restarts.
    share_env_text: str | None,
    mngr_caller: MngrCaller,
    routes: BoundWorkspaceRoutes | None,
    share_state_reader: ShareStateReader,
) -> None:
    """Write a share's files into the workspace: the grants through its route where it serves one, and
    whatever is left (share.env always, and the grants of an older template) in one exec.

    The grants land before share.env either way: the gateway brings the whole stack up the moment share.env
    appears. Raises :class:`ShareInjectionError` when a write did not land.
    """
    # Asked here as well as by the grants route: a write of share.env alone calls no route.
    if routes is not None and is_workspace_too_new(routes.client, routes.agent_id):
        raise ShareWorkspaceTooNewError(NEWER_WORKSPACE_SENTENCE)
    with share_state_reader.writing(agent_address):
        is_grants_written = grants_write is not None and _is_grants_written_through_route(
            agent_address, grants_write, routes
        )
        # CLEANUP: write only share.env through the exec once SECURITY_FLOOR_VERSION reaches the first template
        # release that serves the workspace routes.
        is_grants_left_to_the_exec = grants_write is not None and not is_grants_written
        if not is_grants_left_to_the_exec and share_env_text is None:
            return
        provision_share_files_in_agent(
            agent_address,
            render_grants_document_toml(grants_write.document)
            if grants_write is not None and is_grants_left_to_the_exec
            else None,
            render_share_identities_json(grants_write.identities)
            if grants_write is not None and is_grants_left_to_the_exec
            else None,
            share_env_text,
            mngr_caller,
        )


def read_share_grants_text(
    agent_address: str, mngr_caller: MngrCaller, routes: BoundWorkspaceRoutes | None, timeout_seconds: float
) -> str | None:
    """The workspace's grants document as TOML text, from its sharing route or the command; None when absent.

    Raises :class:`ShareInjectionError` when the read never landed, as :func:`read_share_grants_from_agent` does.
    """
    call = call_bound_workspace_route(routes, READ_SHARING, None, timeout_seconds)
    match call.reach:
        case WorkspaceRouteReach.NOT_SERVED:
            # CLEANUP: drop this command (and ``read_share_grants_from_agent``) once SECURITY_FLOOR_VERSION
            # reaches the first template release that serves the workspace routes.
            return read_share_grants_from_agent(agent_address, mngr_caller, timeout_seconds)
        case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED:
            raise ShareInjectionError(f"Could not read share grants from agent {agent_address}: {call.failure_detail}")
        case WorkspaceRouteReach.NEWER_WORKSPACE:
            raise ShareWorkspaceTooNewError(NEWER_WORKSPACE_SENTENCE)
        case WorkspaceRouteReach.SERVED:
            state = call.answer
            if state is None or state.grants_error == _GRANTS_ERROR_UNREADABLE:
                raise ShareInjectionError(f"Could not read share grants from agent {agent_address}")
            return render_grants_document_toml(state.grants) if state.grants is not None else None
        case _ as unreachable:
            assert_never(unreachable)


def clear_share_publication_from_agent(agent_address: str, mngr_caller: MngrCaller) -> bool:
    """Remove share.env and the gateway's status file, keeping the grants document; returns whether it succeeded."""
    return _remove_share_files_from_agent(agent_address, (_SHARE_ENV_FILE, _SHARE_GATEWAY_STATUS_FILE), mngr_caller)


def clear_share_materials_from_agent(agent_address: str, mngr_caller: MngrCaller) -> bool:
    """Remove share.env, the gateway's status file, the grants document, and the identities beside it; returns
    whether it succeeded.

    For unlinking a workspace from the account that made its grants: nobody is
    left who can answer for them.
    """
    return _remove_share_files_from_agent(
        agent_address,
        (_SHARE_ENV_FILE, _SHARE_GATEWAY_STATUS_FILE, _SHARE_GRANTS_FILE, _SHARE_IDENTITIES_FILE),
        mngr_caller,
    )


def _remove_share_files_from_agent(agent_address: str, relative_paths: Sequence[str], mngr_caller: MngrCaller) -> bool:
    """Delete share files inside the workspace, best effort; returns whether the exec succeeded.

    The share-gateway tears the stack down when share.env disappears and
    removes its own status file on its next tick; removing it here too keeps a
    re-publish that lands inside that tick from reading the old publication's
    verdict. A failure leaves stale materials (the connector-side relay token
    is already deleted, so the tunnel's next reconnect is rejected anyway),
    which is logged but not fatal. ``--no-start``: clearing files from a
    stopped container must not cold-boot anything.
    """
    result = mngr_caller.call(
        ["exec", agent_address, f"rm -f {' '.join(relative_paths)}", "--no-start"],
        timeout=SHARE_EXEC_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        logger.warning("Failed to clear share files from agent {}: {}", agent_address, result.stderr.strip())
        return False
    return True


def read_share_grants_from_agent(agent_address: str, mngr_caller: MngrCaller, timeout_seconds: float) -> str | None:
    """Read the grants document back from the agent; None when absent.

    The exec rides ``--format json`` and the document is unwrapped from the
    result envelope: in its default (human) format ``mngr exec`` appends its
    own ``Command succeeded on agent <name>`` status line to stdout, which is
    indistinguishable from file content and turned every raw read of a
    perfectly valid document into a "malformed grants" failure.

    A failed exec, or an unreadable envelope, raises
    :class:`ShareInjectionError` rather than returning None: "no document
    exists" and "the read never landed" must stay distinguishable, or a caller
    could mistake an unreadable policy for an empty one (the ``|| true`` folds
    the absent-file case into rc 0 with empty stdout).
    """
    with get_profiler().span("sharing.read_grants", agent_address=agent_address):
        result = mngr_caller.call(
            ["exec", agent_address, f"cat {_SHARE_GRANTS_FILE} 2>/dev/null || true", "--no-start", "--format", "json"],
            timeout=timeout_seconds,
        )
    if result.returncode != 0:
        raise ShareInjectionError(
            f"Could not read share grants from agent {agent_address}: {result.stderr.strip() or 'exec failed'}"
        )
    grants_text = extract_exec_stdout(result.stdout)
    if grants_text is None:
        raise ShareInjectionError(f"Could not read share grants from agent {agent_address}: unrecognized exec output")
    return grants_text if grants_text.strip() else None


class ShareGatewayStatus(WireModel):
    """The share gateway's own account of bringing the stack up, from its status file.

    A WireModel because the document also carries a field the poll does not
    need (``workspace_domain``). ``updated_at`` is read: a running stack restamps
    it every minute, which is how an "up" left behind by a dead runner is told
    apart from a live one (``is_share_gateway_status_stale``).
    """

    state: ShareGatewayState = Field(description="Up, retrying, or halted (permanent refusal; needs a re-share)")
    failed_attempt_count: NonNegativeInt = Field(
        default=NonNegativeInt(0), description="Consecutive failed bring-up attempts so far"
    )
    last_error: str = Field(default="", description="The most recent failure's message; '' when up")
    is_support_needed: bool = Field(
        default=False,
        description=(
            "Whether the failure is one only Imbue can clear (a relay presenting a certificate other than its "
            "pinned one, or the connector refusing a CSR whose key the share is not bound to); False from older "
            "gateways"
        ),
    )
    next_retry_at: str | None = Field(
        default=None, description="ISO timestamp of the next attempt; None when up or halted"
    )
    updated_at: datetime | None = Field(
        default=None,
        description="When the document was last written; a running stack restamps it every minute, so an old 'up' is stale",
    )


@pure
def is_share_gateway_status_stale(status: ShareGatewayStatus, now: datetime) -> bool:
    """Whether an "up" status is too old to be believed (see ``_UP_STATUS_STALE_AFTER_SECONDS``).

    Only "up" goes stale: a retrying or halted stack writes its status on each
    attempt and nothing else can take its place, while an "up" written by a
    runner that has since died with its container is exactly the misleading
    case. A status with no stamp is never stale. A gateway from before the
    heartbeat stamps its "up" once, at bring-up, so that "up" is disbelieved
    five minutes later too; this costs nothing, since the readiness poll asks
    the gateway only while the share is not live, where a once-written "up"
    explained nothing. A stamp that is not a timestamp makes the whole document
    malformed, which ``parse_share_gateway_status`` reports.
    """
    if status.state is not ShareGatewayState.UP or status.updated_at is None:
        return False
    updated_at = (
        status.updated_at if status.updated_at.tzinfo is not None else status.updated_at.replace(tzinfo=timezone.utc)
    )
    return (now - updated_at).total_seconds() > _UP_STATUS_STALE_AFTER_SECONDS


def parse_share_gateway_status(status_json_text: str) -> ShareGatewayStatus | None:
    """Parse the gateway's status document; None when it is malformed (logged) or empty."""
    if not status_json_text.strip():
        return None
    try:
        return ShareGatewayStatus.model_validate_json(status_json_text)
    except ValidationError as exc:
        logger.warning("Malformed share gateway status document: {}", exc)
        return None


def read_share_gateway_status_from_agent(agent_address: str, mngr_caller: MngrCaller) -> ShareGatewayStatus | None:
    """Read the gateway's status file from the agent; None when absent, unreadable, or malformed.

    Best-effort by design: the status only explains a share that is not live
    yet, so a failed read (a stopped container, an older template with no
    status file) degrades to "no explanation", never to an error.
    """
    with get_profiler().span("sharing.read_gateway_status", agent_address=agent_address):
        result = mngr_caller.call(
            [
                "exec",
                agent_address,
                f"cat {_SHARE_GATEWAY_STATUS_FILE} 2>/dev/null || true",
                "--no-start",
                "--format",
                "json",
            ],
            timeout=SHARE_EXEC_TIMEOUT_SECONDS,
        )
    if result.returncode != 0:
        logger.debug("Share gateway status read failed for agent {}: {}", agent_address, result.stderr.strip())
        return None
    status_text = extract_exec_stdout(result.stdout)
    if status_text is None:
        return None
    status = parse_share_gateway_status(status_text)
    if status is not None and is_share_gateway_status_stale(status, datetime.now(timezone.utc)):
        logger.debug(
            "Ignoring the share gateway status of agent {}: it says up but was last stamped at {}",
            agent_address,
            status.updated_at.isoformat() if status.updated_at is not None else None,
        )
        return None
    return status


class ShareGatewayStatusCache(HostKeyedTtlCache[ShareGatewayStatus | None]):
    """Short-TTL cache of gateway-status reads for the readiness poll, keyed by host id.

    A cached None is a hit meaning "the workspace reported nothing".
    """

    ttl_seconds: float = Field(
        default=_GATEWAY_STATUS_CACHE_TTL_SECONDS, frozen=True, description="How long one read may be reused"
    )
