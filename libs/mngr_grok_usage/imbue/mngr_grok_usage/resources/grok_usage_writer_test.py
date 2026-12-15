import json
import os
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr_grok.grok_config import CREDENTIAL_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import ROOTS_RELATIVE_PATH
from imbue.mngr_grok.resources.testing import SESSION_FIXTURE_NAMES
from imbue.mngr_grok.resources.testing import read_complete_jsonl_records
from imbue.mngr_grok.resources.testing import read_session_fixture
from imbue.mngr_grok.resources.testing import write_file_as_grok
from imbue.mngr_grok_usage.resources import grok_usage_writer
from imbue.mngr_grok_usage.resources.grok_usage_writer import BASELINE_PATH
from imbue.mngr_grok_usage.resources.grok_usage_writer import EVENTS_PATH
from imbue.mngr_grok_usage.resources.grok_usage_writer import RECORD_BASELINE_FLAG
from imbue.mngr_grok_usage.resources.grok_usage_writer import SINGLE_PASS_FLAG
from imbue.mngr_grok_usage.resources.grok_usage_writer import SessionReading
from imbue.mngr_grok_usage.resources.grok_usage_writer import UnreadableUsageFileError
from imbue.mngr_grok_usage.resources.grok_usage_writer import record_baseline
from imbue.mngr_grok_usage.resources.grok_usage_writer import run_pass

# The fixtures' label prefix for a top-level session: `R`, `R2`.
_ROOT_SESSION_LABEL_PREFIX: Final[str] = "R"


def _make_state_dir(tmp_path: Path) -> Path:
    state_dir = tmp_path / "agent"
    (state_dir / GROK_SESSIONS_RELATIVE_PATH).mkdir(parents=True)
    (state_dir / EVENTS_PATH).parent.mkdir(parents=True)
    return state_dir


def _write_usage(state_dir: Path, session_id: str, usage: dict[str, Any]) -> None:
    write_file_as_grok(state_dir / GROK_SESSIONS_RELATIVE_PATH / session_id / "usage.json", json.dumps(usage))


def _write_roots(state_dir: Path, session_ids: list[str]) -> None:
    (state_dir / ROOTS_RELATIVE_PATH).write_text("".join(f"{session_id}\n" for session_id in session_ids))


def _read_events(state_dir: Path) -> list[dict[str, Any]]:
    return read_complete_jsonl_records(state_dir / EVENTS_PATH)


def _read_event_tokens(state_dir: Path) -> list[tuple[str, dict[str, int]]]:
    return [(event["session_id"], event["tokens"]) for event in _read_events(state_dir)]


def _usage_steps(scenario: str) -> list[dict[str, Any]]:
    _, steps = read_session_fixture(scenario)
    return [step for step in steps if step["kind"] == "usage"]


def _stub_session_tokens(usage: dict[str, Any]) -> dict[str, int]:
    """The token buckets of a usage.json the stub model produced, which counts no cached tokens."""
    totals = usage["session"]
    return {"input": totals["inputTokens"], "output": totals["outputTokens"], "cache_read": 0, "cache_creation": 0}


def _usage_with_totals(input_tokens: int, output_tokens: int, cached_read: int, cache_creation: int) -> dict[str, Any]:
    """A grok 2.0.9 usage.json reduced to the session totals the writer reads."""
    return {
        "sessionId": "s",
        "updatedAt": "2026-12-07T00:01:08.315503+00:00",
        "session": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "cachedReadTokens": cached_read,
            "cacheCreationTokens": cache_creation,
            "primaryModelId": "grok-4.7",
        },
        "turns": [],
    }


@pytest.mark.parametrize("scenario", SESSION_FIXTURE_NAMES)
def test_reports_each_new_reading_of_each_root_session_of_a_captured_scenario(tmp_path: Path, scenario: str) -> None:
    label_by_id, _ = read_session_fixture(scenario)
    root_session_ids = [
        session_id for session_id, label in label_by_id.items() if label.startswith(_ROOT_SESSION_LABEL_PREFIX)
    ]
    state_dir = _make_state_dir(tmp_path)
    _write_roots(state_dir, root_session_ids)
    record_baseline(state_dir)
    last_reading_by_session: dict[str, SessionReading] = {}
    expected: list[tuple[str, dict[str, int]]] = []
    last_expected_tokens_by_session: dict[str, dict[str, int]] = {}

    for step in _usage_steps(scenario):
        _write_usage(state_dir, step["sessionId"], step["content"])
        run_pass(state_dir, last_reading_by_session)
        tokens = _stub_session_tokens(step["content"])
        if any(tokens.values()) and last_expected_tokens_by_session.get(step["sessionId"]) != tokens:
            expected.append((step["sessionId"], tokens))
            last_expected_tokens_by_session[step["sessionId"]] = tokens

    assert _read_event_tokens(state_dir) == expected
    assert {event["model"] for event in _read_events(state_dir)} == {"stub"}


def test_a_cloned_session_reports_only_the_tokens_after_its_baseline(tmp_path: Path) -> None:
    copied_usage, *own_usage_steps = _usage_steps("clone")
    session_id = copied_usage["sessionId"]
    state_dir = _make_state_dir(tmp_path)
    _write_usage(state_dir, session_id, copied_usage["content"])
    record_baseline(state_dir)
    _write_roots(state_dir, [session_id])
    last_reading_by_session: dict[str, SessionReading] = {}

    run_pass(state_dir, last_reading_by_session)
    events_before_own_turn = _read_events(state_dir)
    for step in own_usage_steps:
        _write_usage(state_dir, step["sessionId"], step["content"])
        run_pass(state_dir, last_reading_by_session)

    assert events_before_own_turn == []
    assert _read_event_tokens(state_dir)[-1] == (
        session_id,
        {"input": 1854 - 1844, "output": 42 - 38, "cache_read": 0, "cache_creation": 0},
    )


def test_input_leaves_out_the_cached_tokens_grok_counts_in_it(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(30761, 50, 29824, 100))

    run_pass(state_dir, {})

    assert _read_event_tokens(state_dir) == [
        ("s", {"input": 30761 - 29824 - 100, "output": 50, "cache_read": 29824, "cache_creation": 100})
    ]


def test_the_baseline_is_recorded_once(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    record_baseline(state_dir)
    _write_usage(state_dir, "s", _usage_with_totals(20, 2, 0, 0))

    record_baseline(state_dir)

    assert json.loads((state_dir / BASELINE_PATH).read_text()) == {
        "s": {"input": 10, "output": 1, "cache_read": 0, "cache_creation": 0}
    }


def test_nothing_is_reported_before_the_baseline_is_recorded(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))

    run_pass(state_dir, {})

    assert _read_events(state_dir) == []


def test_an_unchanged_reading_is_reported_once(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    last_reading_by_session: dict[str, SessionReading] = {}

    run_pass(state_dir, last_reading_by_session)
    run_pass(state_dir, last_reading_by_session)

    assert len(_read_events(state_dir)) == 1


def test_an_unreadable_usage_file_is_skipped_until_it_is_whole(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    write_file_as_grok(state_dir / GROK_SESSIONS_RELATIVE_PATH / "s" / "usage.json", '{"session": {')
    last_reading_by_session: dict[str, SessionReading] = {}

    run_pass(state_dir, last_reading_by_session)
    events_while_unreadable = _read_events(state_dir)
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    run_pass(state_dir, last_reading_by_session)

    assert events_while_unreadable == []
    assert _read_event_tokens(state_dir) == [("s", {"input": 10, "output": 1, "cache_read": 0, "cache_creation": 0})]


def test_the_event_is_a_cost_snapshot_timed_by_the_usage_file(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    usage_path = state_dir / GROK_SESSIONS_RELATIVE_PATH / "s" / "usage.json"
    os.utime(usage_path, ns=(1_796_380_460_905_123_000, 1_796_380_460_905_123_000))

    run_pass(state_dir, {})

    (event,) = _read_events(state_dir)
    assert event["event_id"].startswith("evt-")
    assert {key: value for key, value in event.items() if key not in ("event_id", "tokens")} == {
        "timestamp": "2026-12-04T10:34:20.905123000Z",
        "type": "cost_snapshot",
        "source": "grok/usage",
        "session_id": "s",
        "cost": None,
        "model": "xai/grok-4.7",
        "cost_mode": None,
    }


@pytest.mark.parametrize(
    ("primary_model_id", "expected_model"),
    [("grok-4.7", "xai/grok-4.7"), ("grok-4.5", "xai/grok-4.5"), ("stub", "stub"), ("gpt-5.5", "gpt-5.5"), (7, None)],
)
def test_a_grok_model_is_named_by_its_xai_price_key_and_another_keeps_grok_s_name(
    tmp_path: Path, primary_model_id: object, expected_model: str | None
) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    usage = _usage_with_totals(10, 1, 0, 0)
    usage["session"]["primaryModelId"] = primary_model_id
    _write_usage(state_dir, "s", usage)

    run_pass(state_dir, {})

    assert [event["model"] for event in _read_events(state_dir)] == [expected_model]


@pytest.mark.parametrize(
    ("credential", "expected_cost_mode"), [("login\n", "SUBSCRIPTION"), ("api_key\n", "API_KEY"), (None, None)]
)
def test_each_event_carries_the_cost_mode_of_the_credential_grok_s_launch_recorded(
    tmp_path: Path, credential: str | None, expected_cost_mode: str | None
) -> None:
    state_dir = _make_state_dir(tmp_path)
    if credential is not None:
        (state_dir / CREDENTIAL_RELATIVE_PATH).write_text(credential)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))

    run_pass(state_dir, {})

    assert [event["cost_mode"] for event in _read_events(state_dir)] == [expected_cost_mode]


def test_the_writer_records_the_baseline_and_then_the_usage_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "agent"
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    _write_roots(state_dir, ["s"])
    monkeypatch.setenv("MNGR_AGENT_STATE_DIR", str(state_dir))

    assert grok_usage_writer.main([RECORD_BASELINE_FLAG]) == 0
    _write_usage(state_dir, "s", _usage_with_totals(25, 3, 0, 0))
    assert grok_usage_writer.main([SINGLE_PASS_FLAG]) == 0

    assert _read_event_tokens(state_dir) == [("s", {"input": 15, "output": 2, "cache_read": 0, "cache_creation": 0})]


def _run_writer_once(state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNGR_AGENT_STATE_DIR", str(state_dir))
    assert grok_usage_writer.main([SINGLE_PASS_FLAG]) == 0


def test_a_restarted_writer_reports_only_what_changed_since_its_last_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = _make_state_dir(tmp_path)
    (state_dir / CREDENTIAL_RELATIVE_PATH).write_text("api_key\n")
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    _write_usage(state_dir, "s", _usage_with_totals(10, 1, 0, 0))
    _run_writer_once(state_dir, monkeypatch)
    (state_dir / CREDENTIAL_RELATIVE_PATH).write_text("login\n")

    _run_writer_once(state_dir, monkeypatch)
    events_after_restart = _read_events(state_dir)
    _write_usage(state_dir, "s", _usage_with_totals(25, 3, 0, 0))
    _run_writer_once(state_dir, monkeypatch)

    assert [event["cost_mode"] for event in events_after_restart] == ["API_KEY"]
    assert [(event["tokens"]["input"], event["cost_mode"]) for event in _read_events(state_dir)] == [
        (10, "API_KEY"),
        (25, "SUBSCRIPTION"),
    ]


def test_output_keeps_the_reasoning_tokens_grok_counts_in_it(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["s"])
    usage = _usage_with_totals(1200, 114, 0, 0)
    usage["session"]["reasoningTokens"] = 113
    _write_usage(state_dir, "s", usage)

    run_pass(state_dir, {})

    assert _read_event_tokens(state_dir) == [
        ("s", {"input": 1200, "output": 114, "cache_read": 0, "cache_creation": 0})
    ]


@pytest.mark.parametrize(
    "malformed_usage",
    [
        {"session": None},
        {"session": {"inputTokens": 10, "outputTokens": 1, "cachedReadTokens": 0}},
        {"session": {"inputTokens": 10, "outputTokens": True, "cachedReadTokens": 0, "cacheCreationTokens": 0}},
        ["not", "an", "object"],
    ],
)
def test_a_malformed_usage_file_is_skipped_and_the_other_sessions_are_reported(
    tmp_path: Path, malformed_usage: Any
) -> None:
    state_dir = _make_state_dir(tmp_path)
    record_baseline(state_dir)
    _write_roots(state_dir, ["bad", "good"])
    _write_usage(state_dir, "bad", malformed_usage)
    _write_usage(state_dir, "good", _usage_with_totals(10, 1, 0, 0))

    run_pass(state_dir, {})

    assert _read_event_tokens(state_dir) == [
        ("good", {"input": 10, "output": 1, "cache_read": 0, "cache_creation": 0})
    ]


def test_recording_the_baseline_fails_on_a_malformed_usage_file(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_usage(state_dir, "s", {"session": {"inputTokens": 10}})

    with pytest.raises(UnreadableUsageFileError, match="session.outputTokens"):
        record_baseline(state_dir)

    assert not (state_dir / BASELINE_PATH).exists()
