"""Claude usage data writer and reader for `mngr usage`.

Install a host-stable statusline shim that, when invoked
by Claude Code, appends one ``cost_snapshot`` event (carrying rate_limits +
cost + session_id) to ``$MNGR_AGENT_STATE_DIR/events/claude/usage/events.jsonl``
and chains to any user-defined ``statusLine.command``.

The shim itself lives at ``<host_dir>/commands/claude_statusline.sh`` (one
shared copy per host) so the ``statusLine.command`` entry written into the
agent's highest-precedence settings file stays valid across the entire
lifetime of the host -- it does not point at any one agent's state dir. The
per-agent state still drives the actual event-emit destination
(``$MNGR_AGENT_STATE_DIR``) and the captured "user statusline" sidecar
(``$MNGR_AGENT_STATE_DIR/commands/user_statusline_cmd``); the shim reads both
from the environment at render time. If ``MNGR_AGENT_STATE_DIR`` is unset --
e.g. claude is invoked standalone, outside of an mngr agent -- the shim exits
0 silently.

Discovery is by convention -- ``mngr usage`` enumerates agents via
``list_agents`` and reads each agent's ``events/<source>/usage/events.jsonl``
via the events API (``discover_event_sources`` + ``read_event_content``), the
same mechanism ``mngr event`` uses. This module also provides the matching
``aggregate_usage_source`` reader hookimpl (like the other usage packages): it
claims the ``claude`` source and aggregates it with the process-cumulative
strategy, declining every other source.

Provisioning runs from a single ``on_after_provisioning`` hookimpl on mngr
core, so this plugin doesn't depend on any Claude-specific hookspec. All file
I/O goes through ``host.read_text_file`` / ``host.write_file`` so the
provisioner works for local and remote agents uniformly.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from imbue.mngr import hookimpl
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import install_packaged_script_on_host
from imbue.mngr.hosts.host import read_json_dict_via_host
from imbue.mngr.hosts.host import write_json_dict_via_host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr_claude.plugin import ClaudeCoreAgent
from imbue.mngr_claude_usage import resources as _resources
from imbue.mngr_usage.api import aggregate_process_cumulative
from imbue.mngr_usage.data_types import UsageEvent
from imbue.mngr_usage.data_types import UsageSnapshot

# Source name the Claude writer emits under ($STATE_DIR/events/claude/usage/...);
# the reader strips "/usage", so this hookimpl claims exactly "claude".
_CLAUDE_USAGE_SOURCE_NAME = "claude"

_USAGE_WRITER_SCRIPT = "claude_usage_writer.sh"
_STATUSLINE_SHIM_SCRIPT = "claude_statusline.sh"
_USER_STATUSLINE_CMD_FILE = "user_statusline_cmd"
_DISPLACED_STATUSLINE_FILE = "displaced_statusline.json"

# Host-stable subdirectory of <host_dir> where mngr_claude_usage installs the
# shim and writer scripts. Single copy per host; shared by every claude agent
# on the host. Distinct from the per-agent ``<state_dir>/commands/`` dir where
# the runtime sidecar (``user_statusline_cmd``) lives.
_HOST_COMMANDS_SUBDIR = "commands"


def _host_commands_dir(host_dir: Path) -> Path:
    """Return the host-stable commands dir for the shim and writer scripts."""
    return host_dir / _HOST_COMMANDS_SUBDIR


def _stable_shim_path(host_dir: Path) -> Path:
    """Return the host-stable shim path that the agent's ``statusLine.command`` points at."""
    return _host_commands_dir(host_dir) / _STATUSLINE_SHIM_SCRIPT


def _is_mngr_shim(command: str, host_dir: Path) -> bool:
    """True if ``command`` runs this host's statusline shim."""
    return Path(command.strip()) == _stable_shim_path(host_dir)


def _read_statusline(host: OnlineHostInterface, settings_path: Path) -> dict[str, Any] | None:
    """Return the ``statusLine`` block in ``settings_path``, or None when it has no command."""
    statusline = read_json_dict_via_host(host, settings_path).get("statusLine")
    if not isinstance(statusline, dict):
        return None
    command = statusline.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    return statusline


def _find_user_statusline(host: OnlineHostInterface, settings_paths: Sequence[Path]) -> dict[str, Any] | None:
    """Return the first ``statusLine`` in ``settings_paths`` (highest precedence first) that is not the shim."""
    for settings_path in settings_paths:
        statusline = _read_statusline(host, settings_path)
        if statusline is not None and not _is_mngr_shim(statusline["command"], host.host_dir):
            return statusline
    return None


def _find_displaced_statusline(
    host: OnlineHostInterface, settings_path: Path, displaced_record_path: Path
) -> dict[str, Any] | None:
    """Return the user's ``statusLine`` block in ``settings_path``, the file the shim goes into.

    Once the shim holds that block's place, it is the block recorded at ``displaced_record_path``.
    """
    statusline = _read_statusline(host, settings_path)
    if statusline is None or not _is_mngr_shim(statusline["command"], host.host_dir):
        return statusline
    return read_json_dict_via_host(host, displaced_record_path) or None


def _install_statusline_shim(
    host: OnlineHostInterface,
    settings_path: Path,
    statusline_command: str,
    user_statusline: Mapping[str, Any] | None,
) -> None:
    """Point ``statusLine.command`` in ``settings_path`` at the shim, keeping the wrapped block's other keys.

    Merges with whatever else is in that file (other plugins or the user may
    have written hooks, MCP servers, etc.).
    """
    settings = read_json_dict_via_host(host, settings_path)
    statusline = {**(user_statusline or {}), "type": "command", "command": statusline_command}
    write_json_dict_via_host(host, settings_path, {**settings, "statusLine": statusline})


def _provision_statusline_shim(host: OnlineHostInterface, state_dir: Path, settings_paths: Sequence[Path]) -> None:
    """Install shim+writer at the host-stable commands dir and point the highest-precedence settings file at the shim.

    ``settings_paths`` are the Claude settings files the agent's claude reads,
    highest precedence first. Records the wrapped ``statusLine``'s command for the
    shim, and the block the shim replaces in the first file for the next run.
    """
    host_commands_dir = _host_commands_dir(host.host_dir)
    shim_path = str(_stable_shim_path(host.host_dir))

    install_packaged_script_on_host(
        host,
        module=_resources,
        filename=_STATUSLINE_SHIM_SCRIPT,
        dest=host_commands_dir / _STATUSLINE_SHIM_SCRIPT,
    )
    install_packaged_script_on_host(
        host,
        module=_resources,
        filename=_USAGE_WRITER_SCRIPT,
        dest=host_commands_dir / _USAGE_WRITER_SCRIPT,
    )

    agent_commands_dir = state_dir / "commands"
    displaced_record_path = agent_commands_dir / _DISPLACED_STATUSLINE_FILE
    displaced_statusline = _find_displaced_statusline(host, settings_paths[0], displaced_record_path)
    user_statusline = (
        displaced_statusline if displaced_statusline is not None else _find_user_statusline(host, settings_paths[1:])
    )
    write_json_dict_via_host(host, displaced_record_path, displaced_statusline or {})
    user_command = str(user_statusline["command"]) if user_statusline is not None else ""
    host.write_file(agent_commands_dir / _USER_STATUSLINE_CMD_FILE, user_command.encode())

    _install_statusline_shim(host, settings_paths[0], shim_path, user_statusline)


@hookimpl
def on_after_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """Provision the usage statusline shim for Claude agents on any host.

    Runs after provisioning because the agent's settings files -- including the
    managed ``--settings`` file written in shared mode -- must already hold their
    final ``statusLine`` blocks.

    Steps:
    1. Install the shim and the writer into ``<host_dir>/commands/`` (host-stable;
       a single copy shared by every claude agent on this host).
    2. Record the ``statusLine.command`` Claude would otherwise render (if any)
       in ``<state_dir>/commands/user_statusline_cmd`` (per-agent sidecar that
       the shim reads at render time via ``$MNGR_AGENT_STATE_DIR``).
    3. Point the agent's highest-precedence settings file's ``statusLine.command``
       at the stable shim.

    All writes go through ``host.write_file`` so the provisioner works for local
    and remote agents the same way. Skips non-Claude agents only; the
    ``isinstance`` check is against ``ClaudeCoreAgent`` (the shared base of every
    Claude agent), so it covers ``claude``, ``headless_claude``, and user-defined
    agent types whose ``parent_type`` chain reaches ``claude`` (e.g.
    config-defined templates like a custom ``coder``).
    """
    if not isinstance(agent, ClaudeCoreAgent):
        return
    _provision_statusline_shim(
        host,
        get_agent_state_dir_path(host.host_dir, agent.id),
        agent.get_settings_file_paths_by_precedence(),
    )


@hookimpl
def aggregate_usage_source(
    source_name: str,
    agents_events: dict[str, list[UsageEvent]],
    since_seconds: int,
    now: int,
) -> UsageSnapshot | None:
    """Aggregate the Claude usage source; decline every other source.

    Claude Code reports cost cumulatively across a process's lifetime (a
    ``/clear`` rotates ``session_id`` without resetting cost), so this is the
    process-cumulative strategy. Returning None for non-Claude sources lets the
    firstresult hook fall through to another plugin (or the dispatcher fallback).
    """
    if source_name != _CLAUDE_USAGE_SOURCE_NAME:
        return None
    return aggregate_process_cumulative(source_name, agents_events, since_seconds=since_seconds, now=now)
