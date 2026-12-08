from collections import Counter
from pathlib import Path

import pytest

from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr_grok.resources.testing import REWRITTEN_LINE_SESSION_FIXTURE_NAMES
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


def _replay_and_convert_fixture(tmp_path: Path, stub_mngr_log_sh: str, scenario: str, pass_stride: int | None) -> Path:
    """The agent state dir after the scenario is replayed and the installed converter flushes it."""
    state_dir = tmp_path / f"agent-state-{pass_stride}"
    install_transcript_scripts(state_dir, TRANSCRIPT_SCRIPT_NAMES, stub_mngr_log_sh)
    replay_session_fixture(state_dir, scenario, pass_stride)
    run_agent_command_script(state_dir, "common_transcript.sh", "--single-pass")
    return state_dir


def _convert_replayed_fixture(
    tmp_path: Path, stub_mngr_log_sh: str, scenario: str, pass_stride: int | None
) -> dict[str, list[str]]:
    """Each session's steps, described, after the scenario is replayed and the installed converter flushes it."""
    state_dir = _replay_and_convert_fixture(tmp_path, stub_mngr_log_sh, scenario, pass_stride)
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


def _count_messages_calls_and_results(state_dir: Path) -> Counter[tuple[str, str]]:
    """How often each non-empty message, each tool call and each call's result is in the agent's common transcript."""
    counts: Counter[tuple[str, str]] = Counter()
    for record in read_common_transcript_records(state_dir)[1:]:
        if record["type"] == "observation":
            counts.update(("result", result["source_call_id"]) for result in record["results"])
        else:
            counts.update(("call", call["tool_call_id"]) for call in record.get("tool_calls", ()))
            if record["message"]:
                counts[(record["source"], record["message"])] += 1
    return counts


@pytest.mark.parametrize("scenario", REWRITTEN_LINE_SESSION_FIXTURE_NAMES)
@pytest.mark.parametrize("pass_stride", [2, 5, None])
def test_a_message_grok_writes_twice_gives_its_text_calls_and_results_once_however_often_the_streamer_runs_a_pass(
    tmp_path: Path, stub_mngr_log_sh: str, scenario: str, pass_stride: int | None
) -> None:
    counts, counts_with_a_pass_after_every_step = (
        _count_messages_calls_and_results(_replay_and_convert_fixture(tmp_path, stub_mngr_log_sh, scenario, stride))
        for stride in (pass_stride, 1)
    )

    assert counts == counts_with_a_pass_after_every_step
    assert {count for (kind, _), count in counts.items() if kind in ("call", "result")} == {1}
    assert sorted(name for kind, name in counts if kind == "result") == sorted(
        name for kind, name in counts if kind == "call"
    )
