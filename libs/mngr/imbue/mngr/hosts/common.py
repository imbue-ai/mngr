from __future__ import annotations

import platform
import shlex
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final
from uuid import UUID

from loguru import logger

from imbue.imbue_common.pure import pure
from imbue.mngr.config.agent_alias_registry import normalize_agent_type_name
from imbue.mngr.config.agent_class_registry import get_agent_class
from imbue.mngr.config.agent_class_registry import is_agent_class_registered
from imbue.mngr.config.agent_config_registry import is_known_agent_type
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.hosts.tmux import AGENT_ID_OPTION
from imbue.mngr.hosts.tmux import TMUX_NO_SERVER_STDERR_SUBSTRINGS
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import TmuxPaneListing
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.activity_time import seconds_since
from imbue.mngr.utils.ssh import quote_ssh_option_value_for_shell

LOCAL_CONNECTOR_NAME: Final[str] = "LocalConnector"


@pure
def get_agents_root_dir(host_dir: Path) -> Path:
    """Return the directory under which all agents' state directories live.

    This is the single source of truth for where agent state lives on disk, so
    code that needs to enumerate agents (rather than address a single one) can do
    so without duplicating the path structure.
    """
    return host_dir / "agents"


@pure
def get_agent_state_dir_path(host_dir: Path, agent_id: AgentId) -> Path:
    """Compute the state directory path for an agent given the host directory and agent ID."""
    return get_agents_root_dir(host_dir) / str(agent_id)


def get_ssh_known_hosts_file(host: OuterHostInterface) -> Path | None:
    """Extract the known_hosts file path from a host's SSH configuration.

    Returns None if no known_hosts file is configured, or if it is set to /dev/null
    (which indicates host key checking was explicitly disabled at provisioning time).
    """
    known_hosts = host.connector.host.data.get("ssh_known_hosts_file")
    if known_hosts and known_hosts != "/dev/null":
        return Path(known_hosts)
    return None


@pure
def build_ssh_transport_command(
    key_path: Path,
    port: int,
    known_hosts_file: Path | None,
) -> str:
    """Build an SSH transport command string for use with rsync -e or GIT_SSH_COMMAND.

    Always uses StrictHostKeyChecking=yes, which refuses connections to hosts not
    present in the known_hosts file. When known_hosts_file is provided, that file is
    used via UserKnownHostsFile. When None, the system default (~/.ssh/known_hosts)
    is used without setting UserKnownHostsFile.

    `IdentitiesOnly=yes` + `IdentityAgent=none` pin authentication to the
    explicit `-i` key. Without this, ssh first consults `SSH_AUTH_SOCK` --
    on a macOS user session that's the Apple launchd agent socket which
    forwards to 1Password's biometric prompt. In a BatchMode child like
    `git push` or `rsync` that prompt cannot fire, and ssh blocks
    indefinitely on the agent reply with no error surfaced upstream.
    """
    parts = [
        "ssh",
        "-i",
        shlex.quote(str(key_path)),
        "-p",
        str(port),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
    ]
    if known_hosts_file is not None:
        quoted_known_hosts = quote_ssh_option_value_for_shell(known_hosts_file)
        parts.extend(["-o", f"UserKnownHostsFile={quoted_known_hosts}", "-o", "StrictHostKeyChecking=yes"])
    else:
        parts.extend(["-o", "StrictHostKeyChecking=yes"])
    return " ".join(parts)


def add_safe_directory_on_remote(host: OnlineHostInterface, path: Path) -> None:
    """Add a git safe.directory entry on a remote host.

    On remote hosts (Docker/Modal), file ownership may differ from the SSH user
    (e.g., after rsync from a local machine with a different UID). This tells
    git to trust the given directory regardless of ownership.

    No-op for local hosts, where the current user already owns the directories.
    """
    if host.is_local:
        return
    host.execute_idempotent_command(
        f"git config --global --add safe.directory {shlex.quote(str(path))}",
    )


@pure
def is_macos() -> bool:
    """Check if the current system is macOS (Darwin)."""
    return platform.system() == "Darwin"


def symlink_on_host(
    host: OnlineHostInterface,
    source: Path,
    dest: Path,
    *,
    ensure_source_parent: bool = False,
    timeout_seconds: float = 10.0,
) -> None:
    """Create ``dest`` as a symlink to ``source`` on the host, idempotently, in one round-trip.

    Always creates the symlink (``ln -sfn``), even if ``source`` does not exist yet -- a
    dangling symlink that becomes live when ``source`` is later created (e.g. a tool that
    writes the token/cache *through* it). ``dest``'s parent dir (and, when
    ``ensure_source_parent`` is True, ``source``'s parent dir) is created so the link --
    and any write-through -- resolves.

    Mirrors the symlink credential pattern used across plugins (e.g. agy's oauth token and
    playwright cache, and ``mngr_claude``'s credentials), so the shell-building and quoting
    live in one place. See also ``copy_on_host`` for the full-isolation copy variant.
    """
    quoted_source = shlex.quote(str(source))
    quoted_dest = shlex.quote(str(dest))
    mkdir_targets = shlex.quote(str(dest.parent))
    if ensure_source_parent:
        mkdir_targets += f" {shlex.quote(str(source.parent))}"
    host.execute_idempotent_command(
        f"mkdir -p {mkdir_targets} && ln -sfn {quoted_source} {quoted_dest}",
        timeout_seconds=timeout_seconds,
    )


def copy_on_host(
    host: OnlineHostInterface,
    source: Path,
    dest: Path,
    *,
    copy_file_mode: str = "600",
    timeout_seconds: float = 10.0,
) -> bool:
    """Copy ``source`` to ``dest`` on the host, idempotently, in one round-trip.

    Copies ``source`` to ``dest`` (and ``chmod``s it to ``copy_file_mode``) only if
    ``source`` exists; ``dest``'s parent is created first. Returns True if it copied,
    False if it skipped because ``source`` was absent.

    The full-isolation counterpart to ``symlink_on_host``: a copy is independent of the
    source (no write-through, no propagation of later changes).
    """
    quoted_source = shlex.quote(str(source))
    quoted_dest = shlex.quote(str(dest))
    quoted_dest_parent = shlex.quote(str(dest.parent))
    copied_marker = "__MNGR_COPIED__"
    result = host.execute_idempotent_command(
        f"if [ -e {quoted_source} ]; then mkdir -p {quoted_dest_parent} && rm -f {quoted_dest} "
        f"&& cp {quoted_source} {quoted_dest} && chmod {copy_file_mode} {quoted_dest} && echo {copied_marker}; fi",
        timeout_seconds=timeout_seconds,
    )
    return copied_marker in result.stdout


# Activity sources that are host-level (vs agent-level)
HOST_LEVEL_ACTIVITY_SOURCES: Final[frozenset[ActivitySource]] = frozenset(
    {
        ActivitySource.BOOT,
        ActivitySource.USER,
        ActivitySource.SSH,
    }
)


# Common shell names for lifecycle state detection
SHELL_COMMANDS: Final[frozenset[str]] = frozenset({"bash", "sh", "zsh", "fish", "dash", "ksh", "tcsh", "csh"})


@pure
def _resolve_effective_agent_type(agent_type: str, config: MngrConfig) -> str:
    """Resolve through parent_type so custom types inherit their parent's identity.

    For example, a custom type "my-claude" with parent_type "claude" resolves
    to "claude". Types without a parent_type resolve to themselves.
    """
    type_config = config.agent_types.get(AgentTypeName(agent_type))
    if type_config is not None and type_config.parent_type is not None:
        return str(type_config.parent_type)
    return agent_type


def _find_registered_agent_class(agent_type: str, config: MngrConfig) -> type[AgentInterface] | None:
    """The agent class registered for the type (a custom type resolves through its parent_type), or None."""
    effective_type = normalize_agent_type_name(
        _resolve_effective_agent_type(normalize_agent_type_name(agent_type), config)
    )
    if not is_agent_class_registered(effective_type):
        return None
    agent_class = get_agent_class(effective_type)
    return agent_class if issubclass(agent_class, AgentInterface) else None


def resolve_expected_process_name(
    agent_type: str,
    command: CommandString,
    config: MngrConfig,
) -> str:
    """Resolve the expected process name for lifecycle state detection, knowing only the agent's type.

    The registered agent class's ``fixed_process_name`` (custom types resolve through their
    parent_type), the same name a loaded agent of that class reports; otherwise the command's
    first word. Not marked @pure because it reads the global agent class registry.
    """
    agent_class = _find_registered_agent_class(agent_type, config)
    if agent_class is not None and agent_class.fixed_process_name is not None:
        return agent_class.fixed_process_name

    return get_command_basename(command)


def resolve_alternate_process_name_prefixes(agent_type: str, config: MngrConfig) -> tuple[str, ...]:
    """The registered agent class's ``alternate_process_name_prefixes``, knowing only the agent's type.

    Not marked @pure because it reads the global agent class registry.
    """
    agent_class = _find_registered_agent_class(agent_type, config)
    return agent_class.alternate_process_name_prefixes if agent_class is not None else ()


@pure
def get_command_basename(command: str) -> str:
    """The bare name of a command's first word, past any leading subshell syntax (e.g. ``( script.sh ... ) &``)."""
    stripped = command.lstrip("( ")
    return stripped.split()[0].split("/")[-1] if stripped else ""


def check_agent_type_known(
    agent_type: str,
    config: MngrConfig,
) -> bool:
    """Check whether an agent type is recognized via any registry or user config.

    Resolves through parent_type in config so that custom types inheriting
    from a known type (e.g., my-claude -> claude) are also considered known.

    Not marked @pure because it reads from the global agent registries.
    """
    effective_type = _resolve_effective_agent_type(agent_type, config)
    return is_known_agent_type(effective_type, config)


def get_seconds_since_last_activity(host: OnlineHostInterface) -> float | None:
    """Return seconds since the most recent host-level activity across all sources.

    Aggregates every host-level ActivitySource file in the host's activity
    directory (BOOT, SSH, USER) and returns the elapsed time since the most
    recent one, or None if nothing has been recorded.

    Only host-level sources are checked (not agent-level ones like AGENT or
    START) because each check on a remote host is a separate SSH round-trip,
    and agent-level sources are never written at the host-level activity
    path so checking them would waste SSH calls without ever finding data.
    """
    activity_times = [host.get_reported_activity_time(source) for source in HOST_LEVEL_ACTIVITY_SOURCES]
    latest_activity = max((t for t in activity_times if t is not None), default=None)
    return seconds_since(latest_activity)


@pure
def timestamp_to_datetime(timestamp: int | None) -> datetime | None:
    """Convert a Unix timestamp to a UTC datetime, or None if the timestamp is None."""
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (ValueError, OSError, OverflowError) as e:
        logger.trace("Failed to convert timestamp {} to datetime: {}", timestamp, e)
        return None


@pure
def _parse_ps_output(ps_output: str) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Parse ps output into children-by-ppid and comm-by-pid mappings.

    A comm is the column's first word, or the whole column when that word begins a path
    (e.g. ``/Applications/Some App/tool``).
    """
    children_by_ppid: dict[str, list[str]] = {}
    comm_by_pid: dict[str, str] = {}

    for line in ps_output.strip().split("\n"):
        line_parts = line.split(None, 2)
        if len(line_parts) == 3:
            pid, ppid, comm_column = line_parts
            # gVisor lists a process that exits mid-read with pid 0; taken as real, it would
            # hang the tree's root (pid 0's children) under that process's parent.
            if pid == "0":
                continue
            first_word = comm_column.split()[0]
            comm_by_pid[pid] = comm_column.strip() if "/" in first_word else first_word
            if ppid not in children_by_ppid:
                children_by_ppid[ppid] = []
            children_by_ppid[ppid].append(pid)

    return children_by_ppid, comm_by_pid


@pure
def _collect_descendant_pids(root_pid: str, children_by_ppid: dict[str, list[str]]) -> list[str]:
    """Collect the pids of all descendant processes via BFS, visiting each process once.

    ps reads each process separately, so its parent links can form a cycle.
    """
    descendant_pids: list[str] = []
    visited_pids = {root_pid}
    queue = list(children_by_ppid.get(root_pid, []))
    while queue:
        pid = queue.pop(0)
        if pid in visited_pids:
            continue
        visited_pids.add(pid)
        descendant_pids.append(pid)
        queue.extend(children_by_ppid.get(pid, []))
    return descendant_pids


@pure
def _collect_descendant_names(
    root_pid: str,
    children_by_ppid: dict[str, list[str]],
    comm_by_pid: dict[str, str],
) -> list[str]:
    """Collect the comm names of all descendant processes, in BFS order."""
    return [comm_by_pid[pid] for pid in _collect_descendant_pids(root_pid, children_by_ppid)]


@pure
def get_descendant_pids(root_pid: str, ps_output: str) -> list[str]:
    """Get the pids of all descendant processes from ``ps -e -o pid=,ppid=,comm=`` output."""
    children_by_ppid, _comm_by_pid = _parse_ps_output(ps_output)
    return _collect_descendant_pids(root_pid, children_by_ppid)


@pure
def get_descendant_process_names(root_pid: str, ps_output: str) -> list[str]:
    """Get names of all descendant processes from ps output."""
    children_by_ppid, comm_by_pid = _parse_ps_output(ps_output)
    return _collect_descendant_names(root_pid, children_by_ppid, comm_by_pid)


@pure
def _is_process_named(comm: str, process_name: str, alternate_name_prefixes: Sequence[str]) -> bool:
    """Whether a comm, or the file its path names (``/usr/local/bin/claude``), is the name or starts with a prefix."""
    name = comm.rsplit("/", 1)[-1]
    return name == process_name or name.startswith(tuple(alternate_name_prefixes))


@pure
def _find_process_pid_by_name(
    root_pid: str,
    process_name: str,
    alternate_name_prefixes: Sequence[str],
    children_by_ppid: dict[str, list[str]],
    comm_by_pid: dict[str, str],
) -> str | None:
    """PID of root_pid or its first descendant (BFS) whose comm _is_process_named.

    The root is included so an agent whose expected process is the pane's own top
    process (started directly, not under a shell) is still found, in addition to the
    common case where it runs as a descendant of the pane's shell.
    """
    visited_pids: set[str] = set()
    queue = [root_pid]
    while queue:
        pid = queue.pop(0)
        if pid in visited_pids:
            continue
        visited_pids.add(pid)
        if pid in comm_by_pid and _is_process_named(comm_by_pid[pid], process_name, alternate_name_prefixes):
            return pid
        queue.extend(children_by_ppid.get(pid, []))
    return None


# Separates a tmux pane line's session name, session agent id, and window name from its lifecycle fields.
_TMUX_PANE_FIELD_SEPARATOR: Final[str] = "::MNGR::"

TMUX_PANE_LISTING_FORMAT: Final[str] = _TMUX_PANE_FIELD_SEPARATOR.join(
    (
        "#{session_name}",
        f"#{{{AGENT_ID_OPTION}}}",
        "#{window_name}",
        "#{pane_dead}|#{pane_current_command}|#{pane_pid}",
    )
)

# Lists every pane. A host without tmux or with no tmux server lists no panes; any other tmux
# failure fails the command.
TMUX_PANES_SNAPSHOT_COMMAND: Final[str] = (
    "tmux_status=0; tmux_stderr=; "
    "if command -v tmux >/dev/null 2>&1; then "
    "{ tmux_stderr=$(tmux list-panes -a -F "
    f"{shlex.quote(TMUX_PANE_LISTING_FORMAT)} 2>&1 >&3); tmux_status=$?; }} 3>&1; "
    "fi; "
    'case "$tmux_status:$tmux_stderr" in '
    f"0:*|{'|'.join(f'*{shlex.quote(substring)}*' for substring in TMUX_NO_SERVER_STDERR_SUBSTRINGS)}) ;; "
    '*) echo "tmux list-panes failed: $tmux_stderr" >&2; exit 1 ;; '
    "esac"
)

# Lists the process table. A host without ps (minimal images do not ship procps) lists no processes;
# a ps that is there but fails fails the command.
PROCESS_TABLE_SNAPSHOT_COMMAND: Final[str] = "if command -v ps >/dev/null 2>&1; then ps -e -o pid=,ppid=,comm=; fi"

# Binaries an agent's helper processes run as.
_AGENT_HELPER_BINARY_NAMES: Final[tuple[str, ...]] = ("ttyd", "bash", "sh")

# MAXCOMLEN: macOS ``ps`` pads ``ucomm``, which may contain spaces, to this width.
_MACOS_PS_UCOMM_COLUMN_WIDTH: Final[int] = 16


@pure
def build_orphaned_agent_helper_pids_command(agent_id: AgentId) -> str:
    """Shell command (macOS ``ps``) printing the pids of agent_id's helpers that this user runs under pid 1.

    A helper runs one of _AGENT_HELPER_BINARY_NAMES with arguments naming the agent's ``commands/`` dir. A failing
    ``ps`` or ``awk`` writes to stderr.
    """
    is_helper_binary = " || ".join(f'binary == "{name}"' for name in _AGENT_HELPER_BINARY_NAMES)
    selection = (
        "$2 == 1 && $3 == uid && match($0, /^ *[0-9]+ +[0-9]+ +[0-9]+ /) { "
        f"binary = substr($0, RLENGTH + 1, {_MACOS_PS_UCOMM_COLUMN_WIDTH}); "
        'sub(/ +$/, "", binary); '
        f"if (({is_helper_binary}) && index($0, commands_dir)) print $1 "
        "}"
    )
    return (
        '{ LC_ALL=C ps -ww -axo pid=,ppid=,uid=,ucomm=,command= || echo "ps exited with status $?" >&2; } | '
        f'LC_ALL=C awk -v uid="$(id -u)" -v commands_dir={shlex.quote(f"/agents/{agent_id}/commands/")} '
        f'{shlex.quote(selection)} || echo "awk exited with status $?" >&2'
    )


@pure
def build_agent_id_carrier_pids_command(agent_id: AgentId, scan_id: UUID) -> str:
    """Shell command (Linux ``/proc``) printing the pids of the processes whose environment names agent_id.

    The processes that run the scan are left out. They inherit the environment of the mngr that started them,
    which carries the agent's id when mngr was itself started from the agent's environment, so the scan would
    otherwise find its own shells and its own ``grep``. ``scan_id`` is how it knows them: the command assigns it,
    so it is in the arguments of every shell that was handed the command, and no other process has it. The
    ``grep`` has exited by the time its matches are read, and a match whose process is gone is passed over.
    """
    # AgentId is `agent-<32 hex chars>` (see RandomId), so the value is regex-safe and does not need escaping
    # for grep BRE.
    quoted_id = shlex.quote(str(agent_id))
    # SELF leaves out the scan shell itself when the command reached it some other way than in its arguments.
    #
    # The grep pattern is anchored with `^` so it matches only env vars *named* MNGR_AGENT_ID. Under `grep -z`,
    # `^` matches the start of each NUL-separated record (i.e. the start of each KEY=VALUE pair), so a
    # hypothetical env var like `OTHER_MNGR_AGENT_ID=...` cannot trigger a false match. We use BRE (drop -F)
    # because -F has no anchors.
    #
    # ONE grep invocation over every environ file, not one grep per process: the per-process form forks
    # ~15-20ms of grep per pid (measured under gVisor), which multiplies to seconds per agent on a busy host
    # and past the 10s cleanup bound under a parallel multi-agent destroy -- at which point the scan was
    # skipped and orphans were never killed. `grep -l` prints the matching /proc/<pid>/environ paths (stopping
    # each file at its first match) in 0.05-0.1s; the tiny shell loop over MATCHES ONLY converts paths to pids
    # and drops the ones that are not the agent's. Unreadable environ files are silenced by 2>/dev/null.
    return (
        f"AGENT_ID={quoted_id}; "
        # Hex needs no quoting, so the arguments hold exactly the text the scan looks for in them.
        f"SCAN_ID={scan_id.hex}; "
        "SELF=$$; "
        'for f in $(grep -lza "^MNGR_AGENT_ID=$AGENT_ID" /proc/[0-9]*/environ 2>/dev/null); do '
        "  pid=${f#/proc/}; pid=${pid%/environ}; "
        '  [ "$pid" = "$SELF" ] && continue; '
        '  [ -d "/proc/$pid" ] || continue; '
        # The arguments are NUL-separated, and a shell warns about a NUL in a command substitution.
        '  case "$(tr -d "\\0" 2>/dev/null < "/proc/$pid/cmdline")" in *"SCAN_ID=$SCAN_ID"*) continue ;; esac; '
        # The shared tmux server must survive a single agent's stop even when its environ carries the marker.
        # Matches are few, so a read per matched pid stays off the hot path the single-grep design protects.
        '  case "$(cat "/proc/$pid/comm" 2>/dev/null)" in "tmux: server") continue ;; esac; '
        '  echo "$pid"; '
        "done"
    )


# How often the kill of a set of processes looks whether any of them is still there.
_TERMINATE_POLL_INTERVAL_SECONDS: Final[float] = 0.1


@pure
def build_terminate_pids_command(pids: Sequence[str], grace_seconds: float) -> str:
    """Shell command sending SIGTERM to every pid, then SIGKILL to whichever is left once the grace has passed.

    The command looks for a process that is left right after the SIGTERMs and then once per
    ``_TERMINATE_POLL_INTERVAL_SECONDS``, and the grace ends at the first look that finds none: pids that are
    already gone cost no wait, and processes that exit at the SIGTERM cost about one interval. All are signalled
    at once, so one that ignores SIGTERM cannot keep the others from their SIGKILL. A SIGKILL is only sent to a
    process that is still there.
    """
    pid_list = " ".join(pids)
    poll_count = max(1, round(grace_seconds / _TERMINATE_POLL_INTERVAL_SECONDS))
    return (
        f"for p in {pid_list}; do kill -TERM $p; done; "
        f"i=0; while [ $i -lt {poll_count} ]; do "
        f"left=0; for p in {pid_list}; do kill -0 $p 2>/dev/null && left=1; done; "
        "[ $left -eq 0 ] && break; "
        f"sleep {_TERMINATE_POLL_INTERVAL_SECONDS}; i=$((i + 1)); "
        "done; "
        f"for p in {pid_list}; do kill -0 $p 2>/dev/null && kill -KILL $p; done; true"
    )


@pure
def parse_tmux_pane_listings(block: str) -> tuple[TmuxPaneListing, ...]:
    """Each well-formed line of a ``tmux list-panes -a -F TMUX_PANE_LISTING_FORMAT`` listing."""
    panes: list[TmuxPaneListing] = []
    for line in block.splitlines():
        fields = line.split(_TMUX_PANE_FIELD_SEPARATOR)
        if len(fields) == 4:
            session_name, session_agent_id, window_name, pane_info = fields
            panes.append(
                TmuxPaneListing(
                    session_name=session_name,
                    session_agent_id=session_agent_id,
                    window_name=window_name,
                    pane_info=pane_info.strip(),
                )
            )
    return tuple(panes)


@pure
def find_agent_session_name(
    panes: Sequence[TmuxPaneListing],
    # The agent's id (an agent state directory's name, for callers that have no parsed AgentId).
    agent_id: str,
    session_name_for_agent_name: str | None,
) -> str | None:
    """The session holding the agent: the one stamped with its id, else the one named after it, else None.

    A rename moves the session before it rewrites data.json, so the name the agent was loaded with
    can already be gone while the agent runs on; the id stamp survives the rename.
    """
    # CLEANUP: drop the name fallback once no running session predates the AGENT_ID_OPTION stamp,
    # i.e. once every host has restarted its agents on an mngr that sets it.
    for pane in panes:
        if pane.session_agent_id == agent_id:
            return pane.session_name
    if session_name_for_agent_name is not None and any(
        pane.session_name == session_name_for_agent_name for pane in panes
    ):
        return session_name_for_agent_name
    return None


@pure
def find_first_pane_info(panes: Sequence[TmuxPaneListing], session_name: str, window_name: str) -> str | None:
    """The first listed pane's lifecycle fields in the session's window, as targeting that window would report."""
    for pane in panes:
        if pane.session_name == session_name and pane.window_name == window_name:
            return pane.pane_info
    return None


@pure
def determine_lifecycle_probe_result(
    tmux_info: str | None,
    is_active: bool,
    is_blocked_on_dialog: bool,
    expected_process_name: str,
    # None when the process table could not be read.
    ps_output: str | None,
    is_agent_type_known: bool = True,
    # Prefixes of other names the agent's process is listed under.
    alternate_process_name_prefixes: Sequence[str] = (),
) -> LifecycleProbeResult:
    """Determine agent lifecycle state and main process PID from tmux info and ps output.

    Works from pre-collected data and makes no host calls. The PID is that of the
    running process named ``expected_process_name``, or whose name starts with one of
    ``alternate_process_name_prefixes``, when the agent is RUNNING or WAITING (else None),
    drawn from the same already-parsed ps tree -- no extra probe.

    With no process table, a pane whose foreground tmux reports as the expected
    process reads RUNNING or WAITING without a PID, and any other live pane reads
    UNKNOWN; a missing session or a dead pane needs no process table to settle.

    When is_agent_type_known is False, the expected_process_name cannot be
    trusted (because we don't know what binary the agent type runs). In that
    case, states that would otherwise be REPLACED are reported as
    RUNNING_UNKNOWN_AGENT_TYPE instead.

    This settles the state from the turn marker and the process table alone, so it never reports RUNNING_BACKGROUND.
    """
    if not tmux_info:
        return LifecycleProbeResult(state=AgentLifecycleState.STOPPED)

    parts = tmux_info.split("|")
    if len(parts) != 3:
        return LifecycleProbeResult(state=AgentLifecycleState.STOPPED)

    pane_dead, current_command, pane_pid = parts

    if pane_dead == "1":
        return LifecycleProbeResult(state=AgentLifecycleState.DONE)

    # An agent holding on a dialog is inside a turn -- its `active` marker is still set -- but
    # is making no progress, so its lifecycle is WAITING.
    is_working = is_active and not is_blocked_on_dialog
    running_state = AgentLifecycleState.RUNNING if is_working else AgentLifecycleState.WAITING

    is_agent_in_foreground = _is_process_named(current_command, expected_process_name, alternate_process_name_prefixes)

    # Without the process table, only tmux's own report of the pane's foreground can settle a live pane.
    if ps_output is None:
        if is_agent_in_foreground:
            return LifecycleProbeResult(state=running_state)
        return LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)

    # Parse the ps output once for all subsequent checks. We use ps as the
    # authoritative source for process names because tmux's pane_current_command
    # can disagree with ps -- some programs modify their process title (e.g.,
    # Claude Code sets it to its version string like "2.1.73"), which tmux
    # picks up while ps -o comm= still reports the executable, by name or by path.
    children_by_ppid, comm_by_pid = _parse_ps_output(ps_output)
    pid_str = _find_process_pid_by_name(
        pane_pid, expected_process_name, alternate_process_name_prefixes, children_by_ppid, comm_by_pid
    )
    pid = int(pid_str) if pid_str is not None else None
    running_result = LifecycleProbeResult(state=running_state, pid=pid)

    # Check tmux's report first (fast path for well-behaved processes)
    if is_agent_in_foreground:
        return running_result

    # Check descendant processes via ps (authoritative for modified titles)
    descendant_names = _collect_descendant_names(pane_pid, children_by_ppid, comm_by_pid)

    if any(
        _is_process_named(comm, expected_process_name, alternate_process_name_prefixes) for comm in descendant_names
    ):
        return running_result

    # When the agent type is unknown, we cannot distinguish between
    # "replaced by a different program" and "running the correct program
    # under a name we don't recognize". Use a distinct state for this.
    replaced_state = (
        AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE if not is_agent_type_known else AgentLifecycleState.REPLACED
    )

    # For a KNOWN type the agent's process was checked above and is definitively
    # absent, so a shell in the pane's foreground means the pane has dropped back to
    # a prompt: the agent exited -> DONE. This must precede the descendant scan
    # below, because mngr's own in-pane helpers (the transcript streamers and
    # background-task script, each running a `sleep` loop) linger as *background*
    # descendants after the agent process is killed and must not read as a
    # replacement. For an UNKNOWN type this shortcut does not apply: a background
    # descendant might be the agent itself under a name we don't recognize.
    if is_agent_type_known and current_command in SHELL_COMMANDS:
        return LifecycleProbeResult(state=AgentLifecycleState.DONE)

    # Something non-shell is running under the pane while the foreground is not a
    # bare prompt. For a KNOWN type that is another program occupying the window
    # (-> REPLACED); for an UNKNOWN type it may be the agent running under a name we
    # don't recognize (-> RUNNING_UNKNOWN_AGENT_TYPE).
    non_shell_processes = [p for p in descendant_names if p not in SHELL_COMMANDS]
    if non_shell_processes:
        return LifecycleProbeResult(state=replaced_state)

    # Only shells (or nothing) left under the pane. Determine DONE vs REPLACED by
    # checking whether the pane's foreground is a shell (agent exited to a prompt ->
    # DONE) or another program (-> REPLACED). Use ps's pane comm as an authoritative
    # cross-check, since tmux may report a stale modified title (e.g. Claude Code's
    # version string).
    pane_comm = comm_by_pid.get(pane_pid)
    if current_command in SHELL_COMMANDS or (pane_comm is not None and pane_comm in SHELL_COMMANDS):
        return LifecycleProbeResult(state=AgentLifecycleState.DONE)

    return LifecycleProbeResult(state=replaced_state)


@pure
def classify_waiting_reason(is_active: bool, is_blocked_on_permission: bool) -> WaitingReason | None:
    """Classify why an agent's turn is not progressing from two marker signals, or None.

    Shared by agent plugins so that every ``waiting_reason`` field generator reaches the
    same verdict from the same two signals. Callers differ only in how they derive
    ``is_active`` -- e.g. from the live process plus an ``active`` marker, or from a
    single cheap ``active`` marker read.

    - not active -> END_OF_TURN (the turn is complete)
    - active and blocked on a permission dialog -> PERMISSIONS
    - active and not blocked -> None (actively running)

    An agent whose turn ended with a background task recorded reports END_OF_TURN and RUNNING_BACKGROUND together.

    PERMISSIONS is gated on ``is_active``: a permission dialog is only meaningful
    during a live turn, so a *stranded* permission marker (one that outlived its
    turn) reports END_OF_TURN rather than PERMISSIONS. Correctness therefore does
    not depend on a cleanup hook having removed the marker.
    """
    if not is_active:
        return WaitingReason.END_OF_TURN
    if is_blocked_on_permission:
        return WaitingReason.PERMISSIONS
    return None
