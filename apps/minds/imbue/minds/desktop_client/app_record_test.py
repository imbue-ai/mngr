import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import psutil
import pytest

from imbue.minds.desktop_client.app_record import APP_LAUNCH_ARGV_ENV_VAR
from imbue.minds.desktop_client.app_record import AppLaunchCommand
from imbue.minds.desktop_client.app_record import AppLaunchCommandError
from imbue.minds.desktop_client.app_record import AppRecord
from imbue.minds.desktop_client.app_record import app_record_path
from imbue.minds.desktop_client.app_record import build_app_record
from imbue.minds.desktop_client.app_record import find_launched_backend_process_group
from imbue.minds.desktop_client.app_record import parse_launch_command_from_environ
from imbue.minds.desktop_client.app_record import read_app_record
from imbue.minds.desktop_client.app_record import remove_app_record
from imbue.minds.desktop_client.app_record import write_app_record


def test_parse_launch_command_reads_a_json_argv_and_is_none_when_unset() -> None:
    parsed = parse_launch_command_from_environ({APP_LAUNCH_ARGV_ENV_VAR: '["open", "-g", "-a", "Imbue Studio"]'})
    assert parsed == AppLaunchCommand(argv=("open", "-g", "-a", "Imbue Studio"))
    assert parse_launch_command_from_environ({}) is None
    assert parse_launch_command_from_environ({APP_LAUNCH_ARGV_ENV_VAR: "  "}) is None


@pytest.mark.parametrize("raw", ["not json", '"a string"', "[]", '["ok", 3]', "{}"])
def test_parse_launch_command_rejects_anything_but_a_non_empty_string_array(raw: str) -> None:
    with pytest.raises(AppLaunchCommandError):
        parse_launch_command_from_environ({APP_LAUNCH_ARGV_ENV_VAR: raw})


def test_app_record_round_trips_and_is_removed_cleanly(tmp_path: Path) -> None:
    path = app_record_path(tmp_path / "state")
    record = build_app_record(
        tier="staging",
        root_name="minds-staging",
        version="0.8.6",
        socket_path=tmp_path / "api.sock",
        http_url="http://127.0.0.1:52817",
        launch=AppLaunchCommand(argv=("/opt/imbue-studio/imbue-studio", "--background")),
        started_at=datetime(2026, 10, 15, 17, 2, 11, tzinfo=timezone.utc),
    )

    write_app_record(path, record)
    loaded = read_app_record(path)

    assert loaded == record
    assert loaded.launch is not None
    assert loaded.launch.argv[-1] == "--background"
    remove_app_record(path)
    assert not path.exists()
    # Removing an absent record is not an error: a crashed run may already have none.
    remove_app_record(path)


def test_app_record_without_a_launch_command_round_trips(tmp_path: Path) -> None:
    path = app_record_path(tmp_path)
    record = build_app_record(
        tier="production",
        root_name="minds",
        version="unknown",
        socket_path=tmp_path / "api.sock",
        http_url="http://127.0.0.1:8420",
        launch=None,
        started_at=datetime.now(timezone.utc),
    )
    write_app_record(path, record)
    assert read_app_record(path).launch is None


@contextmanager
def _backend_leading_its_own_group() -> Generator[subprocess.Popen[bytes], None, None]:
    backend = subprocess.Popen(
        [sys.executable, "-c", "import threading; threading.Event().wait()"], start_new_session=True
    )
    try:
        yield backend
    finally:
        backend.kill()
        backend.wait(timeout=10)


def _write_record_naming(path: Path, pid: int, started_at: datetime) -> None:
    write_app_record(
        path,
        AppRecord(
            tier="dev-alice",
            root_name="minds-dev-alice",
            version="0.12.0",
            pid=pid,
            started_at=started_at,
            socket_path=path.parent / "api.sock",
            http_url="http://127.0.0.1:52817",
        ),
    )


def test_the_launched_backend_s_process_group_is_the_group_its_recorded_pid_leads(tmp_path: Path) -> None:
    path = app_record_path(tmp_path / "state")
    launched_at = psutil.Process().create_time()
    with _backend_leading_its_own_group() as backend:
        _write_record_naming(path, backend.pid, datetime.now(timezone.utc))

        assert find_launched_backend_process_group(path, launched_at) == backend.pid


def test_a_recorded_backend_older_than_the_launch_is_not_the_launch_s(tmp_path: Path) -> None:
    path = app_record_path(tmp_path / "state")
    with _backend_leading_its_own_group() as backend:
        _write_record_naming(path, backend.pid, datetime.now(timezone.utc))
        launched_at = psutil.Process(backend.pid).create_time() + 60

        assert find_launched_backend_process_group(path, launched_at) is None


def test_a_process_created_after_the_record_was_written_is_not_the_recorded_backend(tmp_path: Path) -> None:
    path = app_record_path(tmp_path / "state")
    launched_at = psutil.Process().create_time()
    with _backend_leading_its_own_group() as backend:
        _write_record_naming(path, backend.pid, datetime.now(timezone.utc) - timedelta(hours=1))

        assert find_launched_backend_process_group(path, launched_at) is None


def test_no_backend_is_found_when_the_recorded_one_has_exited_or_nothing_is_recorded(tmp_path: Path) -> None:
    path = app_record_path(tmp_path / "state")
    launched_at = psutil.Process().create_time()
    assert find_launched_backend_process_group(path, launched_at) is None
    with _backend_leading_its_own_group() as backend:
        exited_pid = backend.pid
    _write_record_naming(path, exited_pid, datetime.now(timezone.utc))

    assert find_launched_backend_process_group(path, launched_at) is None
