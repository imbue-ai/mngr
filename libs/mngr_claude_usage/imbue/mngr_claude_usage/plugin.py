"""Claude usage data writer and reader for `mngr usage`.

Install a host-stable statusline shim that, when invoked
by Claude Code, appends one ``cost_snapshot`` event (carrying rate_limits +
cost + session_id) to ``$MNGR_AGENT_STATE_DIR/events/claude/usage/events.jsonl``
and chains to any user-defined ``statusLine.command``.

The shim itself lives at ``<host_dir>/commands/claude_statusline.sh`` (one
shared copy per host) so the ``statusLine.command`` entry written into the
agent's settings stays valid across the entire lifetime of the host -- it does
not point at any one agent's state dir. The per-agent state still drives the
actual event-emit destination (``$MNGR_AGENT_STATE_DIR``) and the captured
"user statusline" sidecar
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
from typing import Final

from loguru import logger

from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr import hookimpl
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import install_packaged_script_on_host
from imbue.mngr.hosts.host import read_json_dict_via_host
from imbue.mngr.hosts.host import write_json_dict_via_host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr_claude.claude_config import ClaudeSettingsQueryError
from imbue.mngr_claude.claude_config import ClaudeSettingsSource
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.plugin import ClaudeAgent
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

# Claude's name for the settings source read from ``.claude/settings.local.json``.
_LOCAL_SETTINGS_SOURCE: Final[str] = "localSettings"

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


def _is_mngr_shim(command: Any, host_dir: Path) -> bool:
    """True if ``command`` runs this host's statusline shim."""
    return isinstance(command, str) and Path(command.strip()) == _stable_shim_path(host_dir)


@pure
def _find_user_statusline(sources: Sequence[ClaudeSettingsSource], host_dir: Path) -> dict[str, Any] | None:
    """Return the ``statusLine`` claude renders from ``sources`` (lowest precedence first) without the shim's own blocks.

    None when that leaves no command to run.
    """
    statusline: dict[str, Any] = {}
    for source in sources:
        block = source.settings.get("statusLine")
        if isinstance(block, Mapping) and not _is_mngr_shim(block.get("command"), host_dir):
            statusline.update(block)
    command = statusline.get("command")
    return statusline if isinstance(command, str) and command.strip() else None


@pure
def _is_local_statusline_set(sources: Sequence[ClaudeSettingsSource], host_dir: Path) -> bool:
    """Whether claude's ``.claude/settings.local.json`` source carries a ``statusLine`` other than the shim."""
    return any(
        source.source == _LOCAL_SETTINGS_SOURCE and _find_user_statusline((source,), host_dir) is not None
        for source in sources
    )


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


def _provision_statusline_shim(
    host: OnlineHostInterface, state_dir: Path, settings_path: Path, user_statusline: Mapping[str, Any] | None
) -> None:
    """Install shim+writer at the host-stable commands dir and point ``settings_path`` at the shim.

    ``user_statusline`` is the ``statusLine`` claude would otherwise render; its command is recorded for the shim.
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

    user_command = str(user_statusline["command"]) if user_statusline is not None else ""
    host.write_file(state_dir / "commands" / _USER_STATUSLINE_CMD_FILE, user_command.encode())

    _install_statusline_shim(host, settings_path, shim_path, user_statusline)


@hookimpl
def on_after_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """Provision the usage statusline shim for interactive Claude agents on any host.

    Runs after provisioning because the agent's settings files must already hold
    their final ``statusLine`` blocks. Headless agents render no status line, so
    they get no shim.
    """
    if not isinstance(agent, ClaudeAgent):
        return
    try:
        with log_span("Asking claude for the settings sources of agent {}", agent.name):
            sources = agent.read_settings_sources(host)
    except ClaudeSettingsQueryError as e:
        raise PluginMngrError(
            f"mngr usage could not learn agent {agent.name}'s statusLine from claude ({e}). Update Claude Code, "
            "or turn the usage recorder off with `mngr plugin disable claude_usage`."
        ) from e
    if sources is None:
        logger.warning(
            "mngr usage will not record agent {}: its host has no claude to ask for its statusLine", agent.name
        )
        return
    state_dir = get_agent_state_dir_path(host.host_dir, agent.id)
    if agent.is_managed_settings_file_loaded():
        settings_path = get_managed_settings_path(state_dir)
    elif _is_local_statusline_set(sources, host.host_dir):
        logger.warning(
            "mngr usage will not record agent {}: its launch passes its own --settings, and "
            ".claude/settings.local.json already sets a statusLine, which mngr leaves in place",
            agent.name,
        )
        return
    else:
        settings_path = agent.work_dir / ".claude" / "settings.local.json"
    _provision_statusline_shim(host, state_dir, settings_path, _find_user_statusline(sources, host.host_dir))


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
