"""``mngr usage`` shows the quota windows agy gives an antigravity agent's statusLine in the ``[antigravity]`` section."""

import json
import shutil
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Final

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.config.consts import ROOT_CONFIG_FILENAME
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr_antigravity.resources.testing import run_statusline
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import record_baseline
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import run_pass
from imbue.mngr_usage.cli import usage

_UNSTARTED_WINDOW: Final[dict[str, object]] = {
    "remaining_fraction": 1,
    "reset_time": "1970-01-01T00:00:00Z",
    "reset_in_seconds": 0,
}


def _as_agy_time(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.tmux
@pytest.mark.skipif(shutil.which("jq") is None, reason="statusline.sh records the quota windows with jq")
def test_mngr_usage_shows_the_gemini_windows_agy_reports_in_the_antigravity_section(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    local_host: Host,
    temp_host_dir: Path,
    temp_profile_dir: Path,
    tmp_path: Path,
) -> None:
    (temp_host_dir / ROOT_CONFIG_FILENAME).write_text(f'profile = "{temp_profile_dir.name}"\n')
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = local_host.create_agent_state(
        work_dir_path=work_dir,
        options=CreateAgentOptions(
            name=AgentName("agy-quota-windows"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 47213"),
        ),
    )
    state_dir = get_agent_state_dir_path(local_host.host_dir, agent.id)
    now = datetime.now(timezone.utc)
    record_baseline(state_dir, now)
    quota = {
        "3p-5h": _UNSTARTED_WINDOW,
        "3p-weekly": _UNSTARTED_WINDOW,
        "gemini-5h": {
            "remaining_fraction": 0.98232585,
            "reset_time": _as_agy_time(now + timedelta(hours=3, minutes=30, seconds=30)),
            "reset_in_seconds": 12630,
        },
        "gemini-weekly": {
            "remaining_fraction": 0.49169424,
            "reset_time": _as_agy_time(now + timedelta(days=2, hours=12, minutes=30)),
            "reset_in_seconds": 217800,
        },
    }

    run_statusline(state_dir, json.dumps({"agent_state": "idle", "quota": quota}))
    run_pass(state_dir)
    result = cli_runner.invoke(usage, [], obj=plugin_manager, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    output_lines = result.stdout.splitlines()
    (section_start,) = [idx for idx, line in enumerate(output_lines) if line.startswith("[antigravity] (")]
    assert output_lines[section_start + 1 :] == [
        "gemini 5h: 2% used, resets in 3h 30m",
        "gemini 7d: 51% used, resets in 2d 12h",
    ]
