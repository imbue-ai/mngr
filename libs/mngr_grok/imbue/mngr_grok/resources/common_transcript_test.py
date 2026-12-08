from pathlib import Path

import pytest

from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr_grok.resources.testing import SESSION_FIXTURES_AND_PASS_STRIDES
from imbue.mngr_grok.resources.testing import SESSION_FIXTURE_NAMES
from imbue.mngr_grok.resources.testing import TRANSCRIPT_SCRIPT_NAMES
from imbue.mngr_grok.resources.testing import describe_common_record
from imbue.mngr_grok.resources.testing import install_transcript_scripts
from imbue.mngr_grok.resources.testing import read_common_record_extra
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_session_fixture
from imbue.mngr_grok.resources.testing import replay_session_fixture
from imbue.mngr_grok.resources.testing import run_agent_command_script


def _convert_replayed_fixture(
    tmp_path: Path, stub_mngr_log_sh: str, scenario: str, pass_stride: int | None
) -> dict[str, list[str]]:
    """Each session's steps, described, after the scenario is replayed and the installed converter flushes it."""
    state_dir = tmp_path / f"agent-state-{pass_stride}"
    install_transcript_scripts(state_dir, TRANSCRIPT_SCRIPT_NAMES, stub_mngr_log_sh)
    replay_session_fixture(state_dir, scenario, pass_stride)
    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")
    label_by_id, _ = read_session_fixture(scenario)
    steps_by_session: dict[str, list[str]] = {}
    for record in read_common_transcript_records(state_dir)[1:]:
        steps_by_session.setdefault(read_common_record_extra(record)["session_id"], []).append(
            describe_common_record(record, label_by_id)
        )
    return steps_by_session


@pytest.mark.parametrize("scenario", SESSION_FIXTURE_NAMES)
def test_emitted_common_records_conform_to_canonical_schema(
    tmp_path: Path, stub_mngr_log_sh: str, scenario: str
) -> None:
    """Every record the real hook handler, streamer and converter emit for a captured grok session validates."""
    state_dir = tmp_path / "agent-state"
    install_transcript_scripts(state_dir, TRANSCRIPT_SCRIPT_NAMES, stub_mngr_log_sh)
    replay_session_fixture(state_dir, scenario, 1)

    run_agent_command_script(state_dir, "stream_transcript.sh", "--single-pass")
    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")

    records = read_common_transcript_records(state_dir)
    assert records[0]["type"] == "header"
    assert {record["type"] for record in records[1:]} <= {"step", "observation"}
    assert {record["source"] for record in records[1:] if record["type"] == "step"} >= {"user", "agent"}
    assert all(record["emitter"] == "grok/common_transcript" for record in records)
    assert len({record["event_id"] for record in records}) == len(records)
    for record in records:
        assert validate_common_transcript_record(record) is None, record


@pytest.mark.parametrize(("scenario", "pass_stride"), SESSION_FIXTURES_AND_PASS_STRIDES)
def test_each_session_s_steps_are_the_same_however_often_the_streamer_runs_a_pass(
    tmp_path: Path, stub_mngr_log_sh: str, scenario: str, pass_stride: int | None
) -> None:
    steps_by_session = _convert_replayed_fixture(tmp_path, stub_mngr_log_sh, scenario, pass_stride)

    assert steps_by_session == _convert_replayed_fixture(tmp_path, stub_mngr_log_sh, scenario, 1)
