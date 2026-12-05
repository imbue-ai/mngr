import os
import signal
import subprocess
from pathlib import Path
from typing import Any
from typing import Final

from imbue.mngr.utils.polling import poll_until
from imbue.mngr_grok.plugin import COMMON_TRANSCRIPT_SCRIPT_NAMES
from imbue.mngr_grok.resources.testing import install_transcript_scripts
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_raw_transcript_entries
from imbue.mngr_grok.resources.testing import replay_session_fixture
from imbue.mngr_grok.resources.testing import run_agent_command_script
from imbue.mngr_grok.resources.testing import write_raw_transcript_entries

_TURN_END_EVENT_TYPE: Final[str] = "turn_end"


def _stage_converter(tmp_path: Path, stub_mngr_log_sh: str) -> Path:
    state_dir = tmp_path / "agent-state"
    install_transcript_scripts(state_dir, COMMON_TRANSCRIPT_SCRIPT_NAMES, stub_mngr_log_sh)
    return state_dir


def _plain_raw_entries(tmp_path: Path) -> list[dict[str, Any]]:
    """The raw transcript of the captured two-turn session."""
    replayed_state_dir = tmp_path / "replayed-agent-state"
    replay_session_fixture(replayed_state_dir, "plain", 1)
    return read_raw_transcript_entries(replayed_state_dir)


def _entries_before_first_turn_end(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turn_end_idx = next(
        idx for idx, entry in enumerate(entries) if entry.get("event", {}).get("type") == _TURN_END_EVENT_TYPE
    )
    return entries[:turn_end_idx]


def test_single_pass_emits_steps_still_open_at_the_end_of_the_input(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_converter(tmp_path, stub_mngr_log_sh)
    write_raw_transcript_entries(state_dir, _entries_before_first_turn_end(_plain_raw_entries(tmp_path)))

    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")

    assert [record.get("source") for record in read_common_transcript_records(state_dir)] == [None, "user", "agent"]


def test_turn_end_single_pass_holds_steps_still_open(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_converter(tmp_path, stub_mngr_log_sh)
    write_raw_transcript_entries(state_dir, _entries_before_first_turn_end(_plain_raw_entries(tmp_path)))

    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass", "--hold-open-steps")

    assert [record.get("source") for record in read_common_transcript_records(state_dir)] == [None, "user"]


def test_single_pass_without_input_writes_nothing(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_converter(tmp_path, stub_mngr_log_sh)
    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")

    assert read_common_transcript_records(state_dir) == []


def test_single_pass_skips_while_the_convert_lock_is_held(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_converter(tmp_path, stub_mngr_log_sh)
    write_raw_transcript_entries(state_dir, _plain_raw_entries(tmp_path))
    lock_dir = state_dir / ".common_transcript_convert.lock"
    lock_dir.mkdir()

    run_agent_command_script(
        state_dir, "common_transcript.sh", "--single-pass", extra_env={"MNGR_CONVERT_LOCK_TIMEOUT": "0"}
    )
    assert read_common_transcript_records(state_dir) == []

    lock_dir.rmdir()
    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")
    assert [record.get("source") for record in read_common_transcript_records(state_dir)] == [
        None,
        "user",
        "agent",
        "user",
        "agent",
    ]


def test_daemon_converts_the_input_and_holds_the_open_step(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_converter(tmp_path, stub_mngr_log_sh)
    write_raw_transcript_entries(state_dir, _entries_before_first_turn_end(_plain_raw_entries(tmp_path)))
    watcher = subprocess.Popen(
        ["bash", str(state_dir / "commands" / "common_transcript.sh")],
        env={**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert poll_until(lambda: len(read_common_transcript_records(state_dir)) == 2, timeout=5.0)
        assert watcher.poll() is None
    finally:
        os.killpg(watcher.pid, signal.SIGTERM)
        watcher.wait(timeout=10)

    assert [record.get("source") for record in read_common_transcript_records(state_dir)] == [None, "user"]
