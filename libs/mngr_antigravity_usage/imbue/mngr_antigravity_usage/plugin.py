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
from imbue.mngr_antigravity.antigravity_config import RAW_TRANSCRIPT_SCRIPT_NAME
from imbue.mngr_antigravity.plugin import AntigravityAgent
from imbue.mngr_antigravity_usage import resources as antigravity_usage_resources
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RECORD_BASELINE_FLAG
from imbue.mngr_usage.api import aggregate_session_incremental
from imbue.mngr_usage.data_types import UsageEvent
from imbue.mngr_usage.data_types import UsageSnapshot

# The writer the antigravity supervisor starts from the agent's commands/ dir when it is there.
USAGE_WRITER_SCRIPT_NAME: Final[str] = "antigravity_usage.sh"
USAGE_EMITTER_MODULE_NAME: Final[str] = "antigravity_usage_emit.py"
# The `mngr usage` source that the emitter's EVENTS_PATH belongs to.
ANTIGRAVITY_USAGE_SOURCE_NAME: Final[str] = "antigravity"
_RECORD_BASELINE_TIMEOUT_SECONDS: Final[float] = 30.0


class AntigravityUsageBaselineError(PluginMngrError):
    """Raised when the time an antigravity agent counts usage from could not be recorded."""


def _build_usage_writer_files() -> dict[Path, HarnessFileSpec]:
    """The usage writer and the emitter it runs, as executable scripts in the agent's ``commands/`` dir."""
    return build_command_script_files(
        {
            script_name: importlib.resources.files(antigravity_usage_resources).joinpath(script_name).read_text()
            for script_name in (USAGE_WRITER_SCRIPT_NAME, USAGE_EMITTER_MODULE_NAME)
        }
    )


@hookimpl
def on_after_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """Install the usage writer into an antigravity agent's commands/ dir and record the time it counts usage from."""
    if not isinstance(agent, AntigravityAgent):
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
        raise AntigravityUsageBaselineError(
            f"Could not record the time antigravity agent {agent.name} counts usage from: {result.stderr.strip()}"
        )


@hookimpl
def get_files_for_upgrade(agent: AgentInterface) -> dict[Path, HarnessFileSpec] | None:
    """The usage writer and its emitter for an antigravity agent; None for any other."""
    return _build_usage_writer_files() if isinstance(agent, AntigravityAgent) else None


@hookimpl
def usage_final_pass_scripts(agent: AgentInterface) -> tuple[str, ...] | None:
    """Name the raw-transcript streamer, then the usage writer that reads its stream, for an antigravity agent."""
    if not isinstance(agent, AntigravityAgent):
        return None
    return (RAW_TRANSCRIPT_SCRIPT_NAME, USAGE_WRITER_SCRIPT_NAME)


@hookimpl
def aggregate_usage_source(
    source_name: str,
    agents_events: dict[str, list[UsageEvent]],
    since_seconds: int,
    now: int,
) -> UsageSnapshot | None:
    """Aggregate the antigravity source session-incrementally, since each event holds one model request."""
    if source_name != ANTIGRAVITY_USAGE_SOURCE_NAME:
        return None
    return aggregate_session_incremental(source_name, agents_events, since_seconds=since_seconds, now=now)
