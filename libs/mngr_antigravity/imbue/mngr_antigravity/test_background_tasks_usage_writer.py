"""antigravity_background_tasks.sh runs the usage writer that imbue-mngr-antigravity-usage installs."""

import importlib.resources
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.utils.parent_process import is_pid_alive
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import build_background_tasks_supervisor_env
from imbue.mngr.utils.testing import create_background_tasks_state_dir
from imbue.mngr.utils.testing import is_background_tasks_supervisor_polling
from imbue.mngr.utils.testing import renamed_tmux_session
from imbue.mngr.utils.testing import running_background_tasks_supervisor
from imbue.mngr_antigravity import resources as _antigravity_resources

_USAGE_WRITER_SCRIPT_NAME: Final[str] = "antigravity_usage.sh"

# Records each start's pid, then stays alive like the long-lived writer.
_STAND_IN_USAGE_WRITER: Final[str] = """#!/usr/bin/env bash
set -euo pipefail
echo "$$" >> "$MNGR_AGENT_STATE_DIR/usage_writer_starts"
exec tail -f /dev/null
"""


def _usage_writer_start_pids(state_dir: Path) -> list[int]:
    starts_path = state_dir / "usage_writer_starts"
    return [int(line) for line in starts_path.read_text().split()] if starts_path.exists() else []


@pytest.mark.tmux
def test_supervisor_starts_a_present_usage_writer_once_and_stops_it_on_exit(tmp_path: Path) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    (state_dir / "commands" / _USAGE_WRITER_SCRIPT_NAME).write_text(_STAND_IN_USAGE_WRITER)
    script = importlib.resources.files(_antigravity_resources) / "antigravity_background_tasks.sh"
    with renamed_tmux_session() as (_old_name, new_name, pane_id):
        env = build_background_tasks_supervisor_env(state_dir, pane_id)
        with importlib.resources.as_file(script) as script_path:
            with running_background_tasks_supervisor(script_path, [new_name], env) as process:
                assert poll_until(lambda: len(_usage_writer_start_pids(state_dir)) == 1, timeout=5.0)
                assert is_background_tasks_supervisor_polling(process)
                (writer_pid,) = _usage_writer_start_pids(state_dir)
                assert is_pid_alive(writer_pid)

        assert poll_until(lambda: not is_pid_alive(writer_pid), timeout=5.0)
    assert _usage_writer_start_pids(state_dir) == [writer_pid]


@pytest.mark.tmux
def test_supervisor_without_a_usage_writer_starts_none(tmp_path: Path) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    script = importlib.resources.files(_antigravity_resources) / "antigravity_background_tasks.sh"
    with renamed_tmux_session() as (_old_name, new_name, pane_id):
        env = build_background_tasks_supervisor_env(state_dir, pane_id)
        with importlib.resources.as_file(script) as script_path:
            with running_background_tasks_supervisor(script_path, [new_name], env) as process:
                assert is_background_tasks_supervisor_polling(process)

    events_log = (state_dir / "events" / "logs" / "antigravity_background_tasks" / "events.jsonl").read_text()
    assert "Started usage writer" not in events_log
