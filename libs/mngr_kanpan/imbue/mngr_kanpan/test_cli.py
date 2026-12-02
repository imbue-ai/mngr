import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.cli.testing import create_test_agent_state
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr_kanpan.cli import kanpan


@pytest.mark.acceptance
@pytest.mark.tmux
@pytest.mark.parametrize("output_format", ("json", "jsonl"))
def test_kanpan_json_prints_an_agents_state_cell_and_the_published_signals_behind_it(
    output_format: str,
    local_host: Host,
    temp_work_dir: Path,
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    agent = create_test_agent_state(local_host, temp_work_dir, "failed-agent")
    ended_at = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=30)).replace(microsecond=0)
    turn_end_path = get_agent_state_dir_path(local_host.host_dir, agent.id) / TURN_END_FILE_NAME
    turn_end_path.write_text(f"ended:{int(ended_at.timestamp())} kind:FAILED native_type:rate_limit\n")

    result = cli_runner.invoke(kanpan, ["--format", output_format], obj=plugin_manager, catch_exceptions=False)

    assert result.exit_code == 0
    records = [json.loads(line) for line in result.stdout.splitlines()]
    entries = records if output_format == "jsonl" else records[0]["sections"][0]["entries"]
    [entry] = entries
    assert entry["name"] == "failed-agent"
    assert entry["cells"]["state"] == {
        "text": "STOPPED 3h · FAILED rate_limit",
        "url": None,
        "color": None,
        "runs": [],
    }
    assert entry["turn_end"] == {
        "kind": "FAILED",
        "native_type": "rate_limit",
        "ended_at": ended_at.isoformat().replace("+00:00", "Z"),
    }
    assert entry["host_state"] == "RUNNING"
    assert entry["background_tasks"] == []
