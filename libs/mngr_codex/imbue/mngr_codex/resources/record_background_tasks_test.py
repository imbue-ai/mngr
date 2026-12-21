"""Unit tests for record_background_tasks.py: which records codex's listing yields, and how they are written."""

from __future__ import annotations

import errno
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr.hosts.background_tasks import parse_background_tasks
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr_codex.codex_config import APP_SERVER_THREAD_FILENAME
from imbue.mngr_codex.codex_config import ROOT_SESSION_FILENAME
from imbue.mngr_codex.codex_config import get_codex_app_server_socket_path
from imbue.mngr_codex.codex_config import get_codex_home
from imbue.mngr_codex.resources.record_background_tasks import CodexThread
from imbue.mngr_codex.resources.record_background_tasks import RECORD_DIR_NAME
from imbue.mngr_codex.resources.record_background_tasks import ROOT_THREAD_FILE_NAMES
from imbue.mngr_codex.resources.record_background_tasks import SESSION_TITLE_DIR_NAME
from imbue.mngr_codex.resources.record_background_tasks import SESSION_TITLE_FILE_NAME
from imbue.mngr_codex.resources.record_background_tasks import app_server_socket_path
from imbue.mngr_codex.resources.record_background_tasks import find_session_title
from imbue.mngr_codex.resources.record_background_tasks import plan_records
from imbue.mngr_codex.resources.record_background_tasks import read_root_thread_id
from imbue.mngr_codex.resources.record_background_tasks import write_records
from imbue.mngr_codex.resources.record_background_tasks import write_session_title

_ROOT: Final[str] = "01a1f2b2-6d9c-7b93-87cc-4beb530e40ef"
_TITLE_THREAD: Final[str] = "01a1f2b4-0062-7d10-ab9e-7c3b52147701"
_SUBAGENT: Final[str] = "01a1f2b8-4a8a-7060-9962-1bb9cb835f6e"
_TERMINAL: Final[str] = "exec-44abb3ff-4033-431a-a745-8f7cfbd78908"
_SHELL: Final[tuple[str, str]] = ("SHELL", "backgroundTerminals")
_WORKING_SUBAGENT: Final[tuple[str, str]] = ("SUBAGENT", "subagent")


def _thread(
    thread_id: str,
    is_turn_open: bool = False,
    parent_thread_id: str | None = None,
    terminal_ids: Sequence[str] = (),
    thread_source: str | None = None,
    name: str | None = None,
) -> CodexThread:
    return CodexThread(
        thread_id=thread_id,
        parent_thread_id=parent_thread_id,
        thread_source=thread_source,
        name=name,
        is_turn_open=is_turn_open,
        background_terminal_ids=tuple(terminal_ids),
    )


def _working_subagent(terminal_ids: Sequence[str] = ()) -> CodexThread:
    return _thread(
        _SUBAGENT, is_turn_open=True, parent_thread_id=_ROOT, terminal_ids=terminal_ids, thread_source="subagent"
    )


def _root_with_its_turn_open() -> CodexThread:
    return _thread(_ROOT, is_turn_open=True, terminal_ids=[_TERMINAL])


@pytest.mark.parametrize(
    ("threads", "expected_records"),
    [
        pytest.param([_thread(_ROOT)], {}, id="nothing_listed"),
        pytest.param(
            [_thread(_ROOT, terminal_ids=[_TERMINAL])], {f"task-{_TERMINAL}": _SHELL}, id="idle_root_terminal"
        ),
        pytest.param(
            [_thread(_ROOT), _working_subagent()], {f"task-{_SUBAGENT}": _WORKING_SUBAGENT}, id="working_subagent"
        ),
        pytest.param(
            [_thread(_ROOT), _working_subagent(terminal_ids=[_TERMINAL])],
            {f"task-{_SUBAGENT}": _WORKING_SUBAGENT},
            id="working_subagent_covers_its_own_commands",
        ),
        pytest.param(
            [_thread(_ROOT), _thread(_SUBAGENT, parent_thread_id=_ROOT, terminal_ids=[_TERMINAL])],
            {f"task-{_TERMINAL}": _SHELL},
            id="idle_subagent_terminal",
        ),
        pytest.param(
            [_thread(_ROOT), _thread(_SUBAGENT, is_turn_open=True, parent_thread_id=_ROOT)],
            {f"task-{_SUBAGENT}": ("SUBAGENT", "")},
            id="subagent_without_a_thread_source",
        ),
        pytest.param(
            [_thread(_ROOT, terminal_ids=["exec/1 2"])], {"task-exec_1_2": _SHELL}, id="id_outside_the_name_alphabet"
        ),
        pytest.param([_root_with_its_turn_open()], {}, id="open_turn_adds_no_terminal"),
        pytest.param(
            [_root_with_its_turn_open(), _working_subagent()],
            {f"task-{_SUBAGENT}": _WORKING_SUBAGENT},
            id="open_turn_with_a_working_subagent",
        ),
        pytest.param(
            [_thread(_ROOT, terminal_ids=[_TERMINAL]), _thread(_TITLE_THREAD, is_turn_open=True)],
            {f"task-{_TERMINAL}": _SHELL},
            id="another_top_level_threads_open_turn",
        ),
    ],
)
def test_plan_records_names_the_background_work_codex_lists(
    threads: list[CodexThread], expected_records: dict[str, tuple[str, str]]
) -> None:
    assert plan_records(threads, frozenset()) == expected_records


def test_a_top_level_thread_with_its_turn_open_keeps_the_terminal_records_already_written() -> None:
    records = plan_records([_root_with_its_turn_open()], frozenset({f"task-{_TERMINAL}", "task-gone"}))

    assert records == {f"task-{_TERMINAL}": _SHELL}


def test_the_thread_whose_turn_is_ending_has_its_terminals_recorded_though_codex_reports_its_turn_open() -> None:
    threads = [_root_with_its_turn_open(), _thread(_TITLE_THREAD, is_turn_open=True)]

    assert plan_records(threads, frozenset(), ended_thread_id=_ROOT) == {f"task-{_TERMINAL}": _SHELL}


def test_write_records_writes_each_line_then_removes_only_this_writers_absent_records(tmp_path: Path) -> None:
    record_dir = tmp_path / RECORD_DIR_NAME
    record_dir.mkdir()
    (record_dir / "task-ended").write_text("seen:1795099000 kind:SHELL native_type:backgroundTerminals\n")
    (record_dir / "lease-other-writer").write_text("seen:1795099000\n")
    (record_dir / f"task-{_SUBAGENT}").write_text("seen:1795099000 kind:SUBAGENT native_type:subagent\n")

    write_records(
        record_dir,
        {
            f"task-{_TERMINAL}": _SHELL,
            f"task-{_SUBAGENT}": _WORKING_SUBAGENT,
            "task-review": ("SUBAGENT", "sub agent/x"),
        },
        1795100000,
    )

    assert {path.name: path.read_text() for path in record_dir.iterdir()} == {
        f"task-{_TERMINAL}": "seen:1795100000 kind:SHELL native_type:backgroundTerminals\n",
        f"task-{_SUBAGENT}": "seen:1795100000 kind:SUBAGENT native_type:subagent\n",
        "task-review": "seen:1795100000 kind:SUBAGENT native_type:sub%20agent%2Fx\n",
        "lease-other-writer": "seen:1795099000\n",
    }


def test_written_records_read_back_as_the_kind_and_native_type_the_writer_meant(tmp_path: Path) -> None:
    record_dir = tmp_path / BACKGROUND_TASK_DIR_NAME
    write_records(
        record_dir,
        {f"task-{_TERMINAL}": _SHELL, f"task-{_SUBAGENT}": _WORKING_SUBAGENT, "task-x": ("SUBAGENT", "")},
        1795100000,
    )

    raw = "\n".join(f"{path.name}\t{path.read_text().rstrip()}" for path in sorted(record_dir.iterdir()))
    tasks = {task.name: (task.kind, task.native_type, task.last_seen_at) for task in parse_background_tasks(raw)}

    assert {name: (kind, native_type) for name, (kind, native_type, _) in tasks.items()} == {
        f"task-{_TERMINAL}": (BackgroundTaskKind.SHELL, "backgroundTerminals"),
        f"task-{_SUBAGENT}": (BackgroundTaskKind.SUBAGENT, "subagent"),
        "task-x": (BackgroundTaskKind.SUBAGENT, ""),
    }
    assert {int(seen.timestamp()) for _, _, seen in tasks.values() if seen is not None} == {1795100000}


def test_write_records_with_nothing_listed_removes_this_writers_records(tmp_path: Path) -> None:
    record_dir = tmp_path / RECORD_DIR_NAME
    record_dir.mkdir()
    (record_dir / "task-ended").write_text("seen:1795099000\n")

    write_records(record_dir, {}, 1795100000)

    assert list(record_dir.iterdir()) == []


def test_write_records_with_nothing_listed_and_no_record_dir_creates_none(tmp_path: Path) -> None:
    write_records(tmp_path / RECORD_DIR_NAME, {}, 1795100000)

    assert not (tmp_path / RECORD_DIR_NAME).exists()


def test_the_record_dir_is_the_one_mngr_reads() -> None:
    assert RECORD_DIR_NAME == BACKGROUND_TASK_DIR_NAME


def test_the_socket_is_the_one_mngr_launches_the_app_server_on(tmp_path: Path) -> None:
    state_dir = tmp_path / "agents" / "agent-0f2c4c9e1d8b4f6aa1b3c5d7e9f01234"

    assert app_server_socket_path(state_dir) == get_codex_app_server_socket_path(get_codex_home(state_dir))


_SESSION_TITLE: Final[str] = "Fix the login redirect for SSO ünïcode — users"


@pytest.mark.parametrize(
    ("threads", "root_thread_id", "expected_session_title"),
    [
        pytest.param([_thread(_ROOT, name=_SESSION_TITLE)], _ROOT, _SESSION_TITLE, id="named_root"),
        pytest.param(
            [_thread(_ROOT, name=f"  {_SESSION_TITLE}\n")], _ROOT, f"  {_SESSION_TITLE}\n", id="kept_verbatim"
        ),
        pytest.param([_thread(_ROOT)], _ROOT, None, id="unnamed_root"),
        pytest.param([_thread(_ROOT, name=" \n")], _ROOT, None, id="blank_name"),
        pytest.param(
            [
                _thread(_ROOT),
                _thread(_TITLE_THREAD, name="Other"),
                _thread(_SUBAGENT, parent_thread_id=_ROOT, name="Sub"),
            ],
            _ROOT,
            None,
            id="only_other_threads_named",
        ),
        pytest.param([_thread(_ROOT, name=_SESSION_TITLE)], None, None, id="no_root_recorded"),
        pytest.param([_thread(_TITLE_THREAD, name="Other")], _ROOT, None, id="root_not_loaded"),
    ],
)
def test_find_session_title_is_the_root_threads_name_as_codex_lists_it(
    threads: list[CodexThread], root_thread_id: str | None, expected_session_title: str | None
) -> None:
    assert find_session_title(threads, root_thread_id) == expected_session_title


def _session_title_path(state_dir: Path) -> Path:
    return state_dir / SESSION_TITLE_DIR_NAME / SESSION_TITLE_FILE_NAME


def test_write_session_title_creates_the_status_dir_and_writes_the_session_title_exactly(tmp_path: Path) -> None:
    write_session_title(tmp_path, _SESSION_TITLE)

    assert _session_title_path(tmp_path).read_bytes() == _SESSION_TITLE.encode("utf-8")
    assert sorted(path.name for path in (tmp_path / SESSION_TITLE_DIR_NAME).iterdir()) == [SESSION_TITLE_FILE_NAME]


def test_write_session_title_replaces_a_different_session_title(tmp_path: Path) -> None:
    write_session_title(tmp_path, "Earlier title")

    write_session_title(tmp_path, _SESSION_TITLE)

    assert _session_title_path(tmp_path).read_text(encoding="utf-8") == _SESSION_TITLE
    assert sorted(path.name for path in (tmp_path / SESSION_TITLE_DIR_NAME).iterdir()) == [SESSION_TITLE_FILE_NAME]


def test_write_session_title_leaves_an_unchanged_session_title_file_untouched(tmp_path: Path) -> None:
    write_session_title(tmp_path, _SESSION_TITLE)
    written = _session_title_path(tmp_path).stat()

    write_session_title(tmp_path, _SESSION_TITLE)

    rewritten = _session_title_path(tmp_path).stat()
    assert (rewritten.st_ino, rewritten.st_mtime_ns) == (written.st_ino, written.st_mtime_ns)


_WRITE_SESSION_TITLE_PROGRAM: Final[str] = (
    "import sys, pathlib\n"
    "from imbue.mngr_codex.resources.record_background_tasks import write_session_title\n"
    "write_session_title(pathlib.Path(sys.argv[1]), sys.argv[2])\n"
)


def test_a_failed_session_title_write_leaves_no_staging_file(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "sh",
            "-c",
            'ulimit -f 0 && exec "$0" "$@"',
            sys.executable,
            "-c",
            _WRITE_SESSION_TITLE_PROGRAM,
            str(tmp_path),
            "Fix login bug",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert f"[Errno {errno.EFBIG}]" in result.stderr
    assert list((tmp_path / SESSION_TITLE_DIR_NAME).iterdir()) == []


@pytest.mark.parametrize(
    ("pointer_contents", "expected_root"),
    [
        pytest.param(
            {APP_SERVER_THREAD_FILENAME: _ROOT, ROOT_SESSION_FILENAME: _SUBAGENT}, _ROOT, id="app_server_thread"
        ),
        pytest.param({ROOT_SESSION_FILENAME: f"{_ROOT}\n"}, _ROOT, id="root_session_only"),
        pytest.param(
            {APP_SERVER_THREAD_FILENAME: "\n", ROOT_SESSION_FILENAME: _ROOT}, _ROOT, id="empty_app_server_thread"
        ),
        pytest.param({}, None, id="none_recorded"),
    ],
)
def test_read_root_thread_id_reads_the_first_recorded_root(
    pointer_contents: dict[str, str], expected_root: str | None, tmp_path: Path
) -> None:
    for file_name, content in pointer_contents.items():
        (tmp_path / file_name).write_text(content)

    assert read_root_thread_id(tmp_path) == expected_root


def test_the_root_thread_files_are_the_ones_mngr_records_the_root_thread_in() -> None:
    assert ROOT_THREAD_FILE_NAMES == (APP_SERVER_THREAD_FILENAME, ROOT_SESSION_FILENAME)


def test_the_session_title_file_is_the_one_mngr_reads() -> None:
    assert Path(SESSION_TITLE_DIR_NAME, SESSION_TITLE_FILE_NAME) == Path(SESSION_TITLE_RELATIVE_PATH)
