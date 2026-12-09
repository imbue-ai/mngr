"""The antigravity background-tasks supervisor refreshes activity/agent exactly while the agent works.

The host's idle watcher and ``mngr list``'s ``agent_activity_time`` read that file's mtime, so
an agent mid-turn, or with work left running past its turn, must keep it fresh.
"""

import importlib.resources
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.utils.testing import build_background_tasks_supervisor_env
from imbue.mngr.utils.testing import create_background_tasks_state_dir
from imbue.mngr.utils.testing import install_background_task_library
from imbue.mngr.utils.testing import is_background_tasks_supervisor_polling
from imbue.mngr.utils.testing import renamed_tmux_session
from imbue.mngr.utils.testing import running_background_tasks_supervisor
from imbue.mngr.utils.testing import write_stale_agent_activity
from imbue.mngr_antigravity import resources as _antigravity_resources
from imbue.mngr_antigravity.antigravity_config import ACTIVE_MARKER_FILENAME

_EXPIRED_RECORD_AGE_SECONDS: Final[int] = 2 * 86400


def _write_task_record(state_dir: Path, seen_at: int) -> None:
    record_dir = state_dir / BACKGROUND_TASK_DIR_NAME
    record_dir.mkdir(exist_ok=True)
    (record_dir / "agy-task-1").write_text(f"seen:{seen_at} kind:SHELL native_type:task_count\n")


def _mark_turn_in_progress(state_dir: Path) -> None:
    (state_dir / ACTIVE_MARKER_FILENAME).touch()


def _record_running_background_task(state_dir: Path) -> None:
    _write_task_record(state_dir, int(time.time()))


def _record_expired_background_task(state_dir: Path) -> None:
    _write_task_record(state_dir, int(time.time()) - _EXPIRED_RECORD_AGE_SECONDS)


def _leave_agent_idle(state_dir: Path) -> None:
    pass


def _run_supervisor_through_one_poll(state_dir: Path) -> None:
    script = importlib.resources.files(_antigravity_resources) / "antigravity_background_tasks.sh"
    with renamed_tmux_session() as (_old_name, new_name, pane_id):
        env = build_background_tasks_supervisor_env(state_dir, pane_id)
        with importlib.resources.as_file(script) as script_path:
            with running_background_tasks_supervisor(script_path, [new_name], env) as process:
                assert is_background_tasks_supervisor_polling(process)


@pytest.mark.tmux
@pytest.mark.parametrize(
    "start_working",
    [
        pytest.param(_mark_turn_in_progress, id="turn_in_progress"),
        pytest.param(_record_running_background_task, id="background_task_running"),
    ],
)
def test_a_supervisor_refreshes_agent_activity_while_the_agent_works(
    tmp_path: Path, start_working: Callable[[Path], None]
) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    install_background_task_library(state_dir)
    activity_path = write_stale_agent_activity(state_dir)
    stale_mtime = activity_path.stat().st_mtime
    start_working(state_dir)

    _run_supervisor_through_one_poll(state_dir)

    assert activity_path.stat().st_mtime > stale_mtime


@pytest.mark.tmux
@pytest.mark.parametrize(
    "set_up_idle_agent",
    [
        pytest.param(_leave_agent_idle, id="nothing_recorded"),
        pytest.param(_record_expired_background_task, id="background_task_expired"),
    ],
)
def test_a_supervisor_leaves_agent_activity_alone_while_the_agent_is_idle(
    tmp_path: Path, set_up_idle_agent: Callable[[Path], None]
) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    install_background_task_library(state_dir)
    activity_path = write_stale_agent_activity(state_dir)
    stale_mtime = activity_path.stat().st_mtime
    set_up_idle_agent(state_dir)

    _run_supervisor_through_one_poll(state_dir)

    assert activity_path.stat().st_mtime == stale_mtime
