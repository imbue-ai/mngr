"""Unit tests for mngr_log.sh, which read each line it logs back as JSON."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Final

import pytest

_LIB: Final[Path] = Path(__file__).parent / "mngr_log.sh"
# How far the test's clock and the library's may read apart.
_CLOCK_SLACK: Final[timedelta] = timedelta(seconds=30)
_MESSAGE: Final[str] = 'a "quoted" back\\slash\ttab\nsecond line'


def _run_lib(log_file: Path, body: str, shell_setup: str = "") -> subprocess.CompletedProcess[str]:
    """Source the library, then run ``body`` with the message as ``$1``, in a shell whose zone and decimal point are not UTC's and C's.

    ``shell_setup`` runs before the library is sourced.
    """
    script = (
        f"{shell_setup}"
        f"_MNGR_LOG_TYPE=test _MNGR_LOG_SOURCE=test/source _MNGR_LOG_FILE={shlex.quote(str(log_file))}\n"
        f". {shlex.quote(str(_LIB))}\n"
        f"{body}"
    )
    return subprocess.run(
        ["bash", "-c", script, "log-test", _MESSAGE],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "TZ": "Asia/Tokyo", "LC_ALL": "de_DE.UTF-8"},
    )


@pytest.mark.parametrize(
    "shell_setup",
    [
        pytest.param("", id="the_bash_on_path"),
        # bash takes a special variable's behaviour away once it is unset, which leaves what an older bash has
        pytest.param("unset EPOCHREALTIME SRANDOM\n", id="a_bash_without_its_own_clock_and_random_numbers"),
    ],
)
def test_a_logged_line_reads_back_with_its_message_and_the_utc_time_it_was_written(
    tmp_path: Path, shell_setup: str
) -> None:
    """The library formats the time and makes the event id itself where bash can, and starts processes where it cannot."""
    log_file = tmp_path / "logs" / "events.jsonl"

    result = _run_lib(log_file, 'log_info "$1"\nlog_warn "$1"', shell_setup)

    assert result.returncode == 0, result.stderr
    lines = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [line["level"] for line in lines] == ["INFO", "WARNING"]
    assert [line["message"] for line in lines] == [_MESSAGE, _MESSAGE]
    assert lines[0]["event_id"] != lines[1]["event_id"]
    for line in lines:
        assert re.fullmatch(r"evt-[0-9a-f]{32}", line["event_id"])
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z", line["timestamp"])
        written_at = datetime.strptime(line["timestamp"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        assert abs(datetime.now(timezone.utc) - written_at) < _CLOCK_SLACK


def test_a_message_escaped_into_the_callers_variable_reads_back_as_json(tmp_path: Path) -> None:
    """The caller's variable has a name a script picks readily for a string."""
    result = _run_lib(tmp_path / "events.jsonl", 's=unset\n_json_escape_into s "$1"\nprintf \'%s\' "$s"')

    assert result.returncode == 0, result.stderr
    assert json.loads(f'"{result.stdout}"') == _MESSAGE
