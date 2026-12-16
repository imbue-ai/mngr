import importlib.resources
import shlex
from pathlib import Path
from typing import Final

from imbue.mngr import hookimpl
from imbue.mngr.agents.upgrade import build_command_script_files
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.hosts.file_upload import upload_harness_files
from imbue.mngr.hosts.host import get_agent_state_dir_path
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr_grok.plugin import GrokAgent
from imbue.mngr_grok_usage import resources as grok_usage_resources
from imbue.mngr_grok_usage.resources.grok_usage_writer import RECORD_BASELINE_FLAG
from imbue.mngr_usage.api import aggregate_session_cumulative
from imbue.mngr_usage.data_types import UsageEvent
from imbue.mngr_usage.data_types import UsageSnapshot

# The writer the grok supervisor starts from the agent's commands/ dir when it is there.
USAGE_WRITER_SCRIPT_NAME: Final[str] = "grok_usage.sh"
USAGE_WRITER_MODULE_NAME: Final[str] = "grok_usage_writer.py"
# The writer emits to events/grok/usage/, which `mngr usage` reads as the source "grok".
GROK_USAGE_SOURCE_NAME: Final[str] = "grok"
_RECORD_BASELINE_TIMEOUT_SECONDS: Final[float] = 30.0


class GrokUsageBaselineError(PluginMngrError):
    """Raised when the token totals a grok agent starts with could not be recorded."""


def _build_usage_writer_files() -> dict[Path, HarnessFileSpec]:
    """The usage writer and the module it runs, as executable scripts in the agent's ``commands/`` dir."""
    return build_command_script_files(
        {
            script_name: importlib.resources.files(grok_usage_resources).joinpath(script_name).read_text()
            for script_name in (USAGE_WRITER_SCRIPT_NAME, USAGE_WRITER_MODULE_NAME)
        }
    )


@hookimpl
def on_after_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """Install the usage writer into a grok agent's commands/ dir and record the session totals the agent starts with."""
    if not isinstance(agent, GrokAgent):
        return
    state_dir = get_agent_state_dir_path(host.host_dir, agent.id)
    upload_harness_files(host, state_dir, _build_usage_writer_files())
    writer_path = state_dir / "commands" / USAGE_WRITER_SCRIPT_NAME
    result = host.execute_idempotent_command(
        f"bash {shlex.quote(str(writer_path))} {RECORD_BASELINE_FLAG}",
        env={"MNGR_AGENT_STATE_DIR": str(state_dir)},
        timeout_seconds=_RECORD_BASELINE_TIMEOUT_SECONDS,
    )
    if not result.success:
        raise GrokUsageBaselineError(
            f"Could not record the grok session totals agent {agent.name} starts with: {result.stderr.strip()}"
        )


@hookimpl
def get_files_for_upgrade(agent: AgentInterface) -> dict[Path, HarnessFileSpec] | None:
    """The usage writer and its module for a grok agent; None for any other."""
    return _build_usage_writer_files() if isinstance(agent, GrokAgent) else None


@hookimpl
def usage_final_pass_scripts(agent: AgentInterface) -> tuple[str, ...] | None:
    """Name the usage writer for a grok agent."""
    if not isinstance(agent, GrokAgent):
        return None
    return (USAGE_WRITER_SCRIPT_NAME,)


@hookimpl
def aggregate_usage_source(
    source_name: str,
    agents_events: dict[str, list[UsageEvent]],
    since_seconds: int,
    now: int,
) -> UsageSnapshot | None:
    """Aggregate the grok source session-cumulatively, since each event holds its session's whole reading."""
    if source_name != GROK_USAGE_SOURCE_NAME:
        return None
    return aggregate_session_cumulative(source_name, agents_events, since_seconds=since_seconds, now=now)
