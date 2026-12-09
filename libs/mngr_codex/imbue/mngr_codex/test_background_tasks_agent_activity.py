"""The codex background-tasks supervisor refreshes activity/agent exactly while the agent works.

The host's idle watcher and ``mngr list``'s ``agent_activity_time`` read that file's mtime, so
an agent mid-turn, or with work left running past its turn, must keep it fresh.
"""

import importlib.resources
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import build_background_tasks_supervisor_env
from imbue.mngr.utils.testing import create_background_tasks_state_dir
from imbue.mngr.utils.testing import install_background_task_library
from imbue.mngr.utils.testing import is_background_tasks_supervisor_polling
from imbue.mngr.utils.testing import renamed_tmux_session
from imbue.mngr.utils.testing import running_background_tasks_supervisor
from imbue.mngr.utils.testing import write_stale_agent_activity
from imbue.mngr_codex import resources as _codex_resources
from imbue.mngr_codex.codex_config import ACTIVE_MARKER_FILENAME
from imbue.mngr_codex.resources.record_background_tasks import RECORD_DIR_NAME

_TURN_ID: Final[str] = "01a1f4c7-93be-7d02-a1c5-5e7f20b6d3a8"
_TASK_RECORD_NAME: Final[str] = "task-exec-7c41e2b9"
_EXPIRED_RECORD_AGE_SECONDS: Final[int] = 2 * 86400


def _write_task_record(state_dir: Path, seen_at: int) -> None:
    record_dir = state_dir / RECORD_DIR_NAME
    record_dir.mkdir(exist_ok=True)
    (record_dir / _TASK_RECORD_NAME).write_text(f"seen:{seen_at} kind:SHELL native_type:backgroundTerminals\n")


def _mark_turn_in_progress(state_dir: Path) -> None:
    (state_dir / ACTIVE_MARKER_FILENAME).write_text(f"{_TURN_ID}\n")


def _record_running_background_task(state_dir: Path) -> None:
    _write_task_record(state_dir, int(time.time()))


@contextmanager
def _polling_codex_supervisor(state_dir: Path) -> Generator[None, None, None]:
    script = importlib.resources.files(_codex_resources) / "codex_background_tasks.sh"
    with renamed_tmux_session() as (_old_name, new_name, pane_id):
        env = build_background_tasks_supervisor_env(state_dir, pane_id)
        with importlib.resources.as_file(script) as script_path:
            with running_background_tasks_supervisor(script_path, [new_name], env) as process:
                assert is_background_tasks_supervisor_polling(process)
                yield


@pytest.mark.tmux
@pytest.mark.parametrize(
    "start_working",
    [
        pytest.param(_mark_turn_in_progress, id="turn_in_progress"),
        pytest.param(_record_running_background_task, id="background_task_running"),
    ],
)
def test_a_running_supervisor_refreshes_agent_activity_while_the_agent_works(
    tmp_path: Path, start_working: Callable[[Path], None]
) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    install_background_task_library(state_dir)
    activity_path = write_stale_agent_activity(state_dir)
    stale_mtime = activity_path.stat().st_mtime

    with _polling_codex_supervisor(state_dir):
        # Started only now, since a launch clears the turn marker and task records it finds.
        start_working(state_dir)
        is_refreshed = poll_until(lambda: activity_path.stat().st_mtime > stale_mtime, timeout=15.0)

    assert is_refreshed, "the supervisor never refreshed activity/agent while the agent worked"


@pytest.mark.tmux
def test_a_supervisor_leaves_agent_activity_alone_while_the_agent_is_idle(tmp_path: Path) -> None:
    state_dir = create_background_tasks_state_dir(tmp_path / "state")
    install_background_task_library(state_dir)
    activity_path = write_stale_agent_activity(state_dir)
    stale_mtime = activity_path.stat().st_mtime
    # A killed codex's leftover turn marker and task record, which a launch clears, and another
    # writer's record whose keepalive window has passed.
    _mark_turn_in_progress(state_dir)
    _write_task_record(state_dir, int(time.time()))
    (state_dir / RECORD_DIR_NAME / "lease-expired").write_text(
        f"seen:{int(time.time()) - _EXPIRED_RECORD_AGE_SECONDS}\n"
    )

    with _polling_codex_supervisor(state_dir):
        pass

    assert activity_path.stat().st_mtime == stale_mtime
