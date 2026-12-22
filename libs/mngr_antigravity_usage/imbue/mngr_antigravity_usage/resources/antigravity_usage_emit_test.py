import ast
import json
import os
import re
import sys
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr_antigravity.resources.testing import AGY_STATUSLINE_QUOTA
from imbue.mngr_antigravity.resources.testing import STATUSLINE_QUOTA_WINDOW_KEYS
from imbue.mngr_antigravity.resources.testing import planner_response_event
from imbue.mngr_antigravity.resources.testing import user_input_event
from imbue.mngr_antigravity_usage.resources import antigravity_usage_emit
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import BASELINE_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import CURSOR_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import EVENTS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import QUOTA_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import QUOTA_SESSION_ID
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RAW_TRANSCRIPT_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RECORD_BASELINE_FLAG
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import REPORTED_WINDOWS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import SETTINGS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import UnreadableUsageStateError
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import build_usage_windows
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import parse_record_time
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import record_baseline
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import run_pass
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import to_pricing_model
from imbue.mngr_antigravity_usage.testing import AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID
from imbue.mngr_antigravity_usage.testing import AGY_RAW_TRANSCRIPT_FIXTURE_PATH

_BEFORE_THE_FIXTURE: Final[str] = "2026-12-18T07:00:00Z"
_ROOT_CONVERSATION_ID: Final[str] = "11111111-1111-4111-8111-111111111111"
_CHILD_CONVERSATION_ID: Final[str] = "22222222-2222-4222-8222-222222222222"
_GRANDCHILD_CONVERSATION_ID: Final[str] = "33333333-3333-4333-8333-333333333333"
_ORPHAN_CONVERSATION_ID: Final[str] = "44444444-4444-4444-8444-444444444444"


def _make_state_dir(tmp_path: Path) -> Path:
    state_dir = tmp_path / "agent"
    (state_dir / RAW_TRANSCRIPT_PATH).parent.mkdir(parents=True)
    return state_dir


def _record_baseline_at(state_dir: Path, iso_time: str) -> None:
    moment = parse_record_time(iso_time)
    assert moment is not None
    record_baseline(state_dir, moment)


def _fixture_lines() -> list[str]:
    return AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text().splitlines(keepends=True)


def _append_transcript(state_dir: Path, text: str) -> None:
    with (state_dir / RAW_TRANSCRIPT_PATH).open("a") as transcript_file:
        transcript_file.write(text)


def _append_records(state_dir: Path, records: list[dict[str, Any]]) -> None:
    _append_transcript(state_dir, "".join(json.dumps(record) + "\n" for record in records))


def _read_events(state_dir: Path) -> list[dict[str, Any]]:
    events_path = state_dir / EVENTS_PATH
    return [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []


def _read_cursor_offset(state_dir: Path) -> int:
    return json.loads((state_dir / CURSOR_PATH).read_text())["offset"]


def _emit_fixture(tmp_path: Path) -> list[dict[str, Any]]:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_transcript(state_dir, AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())
    run_pass(state_dir)
    return _read_events(state_dir)


def _planner_record(conversation_id: str, step_index: int, **kwargs: Any) -> dict[str, Any]:
    return planner_response_event(
        conversation_id,
        step_index,
        "<reply>",
        timestamp="2026-12-18T08:00:00.000000Z",
        completed_at="2026-12-18T08:00:05.000000Z",
        model_name="gemini-4-neon",
        usage={"input_tokens": 100 + step_index, "output_tokens": 10, "cache_read_tokens": 0},
        **kwargs,
    )


def test_each_request_of_the_real_session_becomes_one_event_with_its_tokens(tmp_path: Path) -> None:
    events = _emit_fixture(tmp_path)

    assert [(event["message_id"], event["tokens"]) for event in events] == [
        (
            f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1",
            {"input": 10564, "output": 23, "cache_read": 0, "cache_creation": 0},
        ),
        (
            f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:4",
            {"input": 10797, "output": 23, "cache_read": 0, "cache_creation": 0},
        ),
        (
            f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:6",
            {"input": 2159, "output": 66, "cache_read": 8748, "cache_creation": 0},
        ),
        (
            f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:8",
            {"input": 2209, "output": 16, "cache_read": 8858, "cache_creation": 0},
        ),
    ]


def test_an_event_is_a_cost_snapshot_of_the_root_conversation_timed_when_the_request_completed(
    tmp_path: Path,
) -> None:
    first_event = _emit_fixture(tmp_path)[0]

    assert {key: value for key, value in first_event.items() if key not in ("event_id", "tokens")} == {
        "timestamp": "2026-12-18T07:38:27.119122000Z",
        "type": "cost_snapshot",
        "source": "antigravity/usage",
        "session_id": AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID,
        "message_id": f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1",
        "cost": None,
        "model": "gemini/gemini-4-neon",
        "cost_mode": "SUBSCRIPTION",
    }


def test_each_event_has_an_event_id_of_its_own_even_when_a_request_is_reported_again(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_transcript(state_dir, "".join(_fixture_lines()[:2]))
    run_pass(state_dir)
    (state_dir / CURSOR_PATH).unlink()

    run_pass(state_dir)

    events = _read_events(state_dir)
    assert [event["message_id"] for event in events] == [f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1"] * 2
    assert all(re.fullmatch(r"evt-[0-9a-f]{32}", event["event_id"]) for event in events)
    assert events[0]["event_id"] != events[1]["event_id"]


def test_nothing_is_emitted_before_a_baseline_is_recorded(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _append_transcript(state_dir, AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())

    run_pass(state_dir)

    assert _read_events(state_dir) == []
    assert not (state_dir / CURSOR_PATH).exists()


def test_requests_created_before_the_baseline_are_skipped(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, "2026-12-18T07:46:14.675255Z")
    _append_transcript(state_dir, AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())

    run_pass(state_dir)

    assert [event["message_id"] for event in _read_events(state_dir)] == [
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:4",
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:6",
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:8",
    ]


def test_the_baseline_is_recorded_once(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, "2026-12-18T07:00:00Z")

    _record_baseline_at(state_dir, "2026-12-18T09:00:00Z")

    assert json.loads((state_dir / BASELINE_PATH).read_text()) == {"recorded_at": "2026-12-18T07:00:00.000000000Z"}


def test_a_later_pass_resumes_at_the_cursor_and_reports_only_the_new_requests(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    lines = _fixture_lines()
    _append_transcript(state_dir, "".join(lines[:2]))
    run_pass(state_dir)
    events_after_first_pass = _read_events(state_dir)

    _append_transcript(state_dir, "".join(lines[2:]))
    run_pass(state_dir)
    run_pass(state_dir)

    assert [event["message_id"] for event in events_after_first_pass] == [
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1"
    ]
    assert [event["message_id"].split(":")[1] for event in _read_events(state_dir)] == ["1", "4", "6", "8"]
    assert _read_cursor_offset(state_dir) == AGY_RAW_TRANSCRIPT_FIXTURE_PATH.stat().st_size


def test_a_partial_last_line_is_left_for_the_next_pass(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    lines = _fixture_lines()
    complete_text = "".join(lines[:4])
    half_of_the_next_request = len(lines[4]) // 2
    _append_transcript(state_dir, complete_text + lines[4][:half_of_the_next_request])
    run_pass(state_dir)
    events_with_a_partial_line = _read_events(state_dir)
    offset_with_a_partial_line = _read_cursor_offset(state_dir)

    _append_transcript(state_dir, lines[4][half_of_the_next_request:])
    run_pass(state_dir)

    assert [event["message_id"] for event in events_with_a_partial_line] == [
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1"
    ]
    assert offset_with_a_partial_line == len(complete_text.encode())
    assert [event["message_id"] for event in _read_events(state_dir)] == [
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1",
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:4",
    ]


def test_a_malformed_line_is_skipped_and_the_rest_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    lines = _fixture_lines()
    _append_transcript(state_dir, "".join(lines[:2]) + '{"type": "PLANNER_RESPONSE", "usage": \n' + "".join(lines[2:]))

    run_pass(state_dir)

    assert len(_read_events(state_dir)) == 4
    assert "Skipped an unreadable line" in caplog.text


def test_a_transcript_that_shrank_below_the_cursor_is_read_again_from_the_top(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_transcript(state_dir, AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())
    run_pass(state_dir)

    (state_dir / RAW_TRANSCRIPT_PATH).write_text("".join(_fixture_lines()[:2]))
    run_pass(state_dir)

    assert [event["message_id"].split(":")[1] for event in _read_events(state_dir)] == ["1", "4", "6", "8", "1"]
    assert _read_cursor_offset(state_dir) == len("".join(_fixture_lines()[:2]).encode())


def test_an_unreadable_cursor_rereads_the_transcript_from_the_top(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_transcript(state_dir, "".join(_fixture_lines()[:2]))
    (state_dir / CURSOR_PATH).write_text("{")

    run_pass(state_dir)

    assert [event["message_id"] for event in _read_events(state_dir)] == [
        f"{AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID}:1"
    ]


def test_a_subagent_s_requests_count_in_the_session_of_its_root_conversation(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(
        state_dir,
        [
            _planner_record(_ROOT_CONVERSATION_ID, 1),
            _planner_record(_CHILD_CONVERSATION_ID, 1, is_sidechain=True, parent_conv_id=_ROOT_CONVERSATION_ID),
            _planner_record(_GRANDCHILD_CONVERSATION_ID, 1, is_sidechain=True, parent_conv_id=_CHILD_CONVERSATION_ID),
            _planner_record(_ORPHAN_CONVERSATION_ID, 1, is_sidechain=True),
        ],
    )

    run_pass(state_dir)

    assert [(event["message_id"], event["session_id"]) for event in _read_events(state_dir)] == [
        (f"{_ROOT_CONVERSATION_ID}:1", _ROOT_CONVERSATION_ID),
        (f"{_CHILD_CONVERSATION_ID}:1", _ROOT_CONVERSATION_ID),
        (f"{_GRANDCHILD_CONVERSATION_ID}:1", _ROOT_CONVERSATION_ID),
        (f"{_ORPHAN_CONVERSATION_ID}:1", _ORPHAN_CONVERSATION_ID),
    ]


def test_a_subagent_s_parent_learned_in_one_pass_places_its_requests_in_a_later_one(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(
        state_dir,
        [
            user_input_event(
                _CHILD_CONVERSATION_ID, 0, "<task>", is_sidechain=True, parent_conv_id=_ROOT_CONVERSATION_ID
            ),
        ],
    )
    run_pass(state_dir)

    _append_records(
        state_dir,
        [_planner_record(_GRANDCHILD_CONVERSATION_ID, 1, is_sidechain=True, parent_conv_id=_CHILD_CONVERSATION_ID)],
    )
    run_pass(state_dir)

    assert [event["session_id"] for event in _read_events(state_dir)] == [_ROOT_CONVERSATION_ID]


@pytest.mark.parametrize(
    ("settings_text", "expected_cost_mode"),
    [
        (None, "SUBSCRIPTION"),
        ("", "SUBSCRIPTION"),
        (json.dumps({"model": "Gemini 4 Neon (High)"}), "SUBSCRIPTION"),
        (json.dumps({"modelProvider": "gemini"}), "API_KEY"),
        (json.dumps({"modelProvider": "vertex"}), "SUBSCRIPTION"),
    ],
)
def test_each_event_counts_as_api_cost_only_while_agy_uses_a_gemini_api_key(
    tmp_path: Path, settings_text: str | None, expected_cost_mode: str
) -> None:
    state_dir = _make_state_dir(tmp_path)
    if settings_text is not None:
        (state_dir / SETTINGS_PATH).parent.mkdir(parents=True)
        (state_dir / SETTINGS_PATH).write_text(settings_text)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 1)])

    run_pass(state_dir)

    assert [event["cost_mode"] for event in _read_events(state_dir)] == [expected_cost_mode]


@pytest.mark.parametrize("settings_text", ["{", "[]"])
def test_unreadable_agy_settings_fail_the_pass_and_keep_the_cursor(tmp_path: Path, settings_text: str) -> None:
    state_dir = _make_state_dir(tmp_path)
    (state_dir / SETTINGS_PATH).parent.mkdir(parents=True)
    (state_dir / SETTINGS_PATH).write_text(settings_text)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 1)])

    with pytest.raises(UnreadableUsageStateError, match="settings.json"):
        run_pass(state_dir)

    assert _read_events(state_dir) == []
    assert not (state_dir / CURSOR_PATH).exists()


def test_a_pass_with_nothing_new_since_the_cursor_reads_no_agy_settings(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 1)])
    run_pass(state_dir)
    (state_dir / SETTINGS_PATH).parent.mkdir(parents=True)
    (state_dir / SETTINGS_PATH).write_text("{")

    run_pass(state_dir)

    assert [event["message_id"] for event in _read_events(state_dir)] == [f"{_ROOT_CONVERSATION_ID}:1"]


@pytest.mark.parametrize(
    ("model_name", "expected_model"),
    [
        ("gemini-4-neon", "gemini/gemini-4-neon"),
        ("gemini-3.8-flash", "gemini/gemini-3.8-flash"),
        ("claude-sonnet-4-6", "anthropic/claude-sonnet-4-6"),
        ("gpt-oss-120b", None),
        ("Gemini 4 Carbon", None),
        (None, None),
    ],
)
def test_a_gemini_or_claude_model_is_named_by_its_price_key_and_another_has_none(
    model_name: str | None, expected_model: str | None
) -> None:
    assert to_pricing_model(model_name) == expected_model


def test_cache_writes_are_reported_as_cache_creation(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    record = _planner_record(_ROOT_CONVERSATION_ID, 1)
    record["usage"] = {"input_tokens": 50, "output_tokens": 7, "cache_read_tokens": 900, "cache_write_tokens": 300}
    _append_records(state_dir, [record])

    run_pass(state_dir)

    assert [event["tokens"] for event in _read_events(state_dir)] == [
        {"input": 50, "output": 7, "cache_read": 900, "cache_creation": 300}
    ]


@pytest.mark.parametrize(
    "malformed_change",
    [
        {"usage": {"input_tokens": 50, "output_tokens": -1, "cache_read_tokens": 0}},
        {"usage": {"input_tokens": 50, "output_tokens": True, "cache_read_tokens": 0}},
        {"usage": {"input_tokens": 50, "output_tokens": 7}},
        {"created_at": "", "completed_at": "not a time"},
        {"step_index": None},
    ],
)
def test_a_planner_record_that_cannot_be_counted_is_skipped_and_the_rest_reported(
    tmp_path: Path, malformed_change: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _append_records(state_dir, [{**_planner_record(_ROOT_CONVERSATION_ID, 1), **malformed_change}])
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 2)])

    run_pass(state_dir)

    assert [event["message_id"] for event in _read_events(state_dir)] == [f"{_ROOT_CONVERSATION_ID}:2"]
    assert "Skipped planner record" in caplog.text


def test_a_planner_record_without_usage_is_not_a_request(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    record = _planner_record(_ROOT_CONVERSATION_ID, 1)
    del record["usage"]
    _append_records(state_dir, [record])

    run_pass(state_dir)

    assert _read_events(state_dir) == []
    assert _read_cursor_offset(state_dir) == (state_dir / RAW_TRANSCRIPT_PATH).stat().st_size


_QUOTA_RECORDED_AT_SECONDS: Final[float] = datetime(2026, 12, 18, 7, 40, 2, 512000, tzinfo=timezone.utc).timestamp()
# The gemini windows of AGY_STATUSLINE_QUOTA; its third-party windows have not started.
_GEMINI_USAGE_WINDOWS: Final[dict[str, dict[str, Any]]] = {
    "five_hour": {"used_percentage": 1.767415, "resets_at": 1797596987, "window_seconds": 18000, "label": "gemini 5h"},
    "seven_day": {
        "used_percentage": 50.830576,
        "resets_at": 1797717269,
        "window_seconds": 604800,
        "label": "gemini 7d",
    },
}


def _write_quota(state_dir: Path, quota: Any) -> None:
    (state_dir / QUOTA_PATH).write_text(json.dumps(quota))
    os.utime(state_dir / QUOTA_PATH, (_QUOTA_RECORDED_AT_SECONDS, _QUOTA_RECORDED_AT_SECONDS))


def _quota_events(state_dir: Path) -> list[dict[str, Any]]:
    return [event for event in _read_events(state_dir) if "rate_limits" in event]


def _window(
    remaining_fraction: object, reset_time: object = "2026-12-18T10:00:00Z", **fields: object
) -> dict[str, object]:
    return {"remaining_fraction": remaining_fraction, "reset_time": reset_time, **fields}


def test_agy_s_quota_windows_in_use_become_one_event_timed_when_they_were_recorded(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _write_quota(state_dir, AGY_STATUSLINE_QUOTA)

    run_pass(state_dir)

    (event,) = _read_events(state_dir)
    assert re.fullmatch(r"evt-[0-9a-f]{32}", event.pop("event_id"))
    assert event == {
        "timestamp": "2026-12-18T07:40:02.512000000Z",
        "type": "cost_snapshot",
        "source": "antigravity/usage",
        "session_id": QUOTA_SESSION_ID,
        "cost": None,
        "rate_limits": _GEMINI_USAGE_WINDOWS,
    }


@pytest.mark.parametrize(
    ("quota_name", "expected_window_key", "expected_label", "expected_window_seconds"),
    [
        ("gemini-5h", "five_hour", "gemini 5h", 18000),
        ("gemini-weekly", "seven_day", "gemini 7d", 604800),
        ("3p-5h", "third_party_five_hour", "third-party 5h", 18000),
        ("3p-weekly", "third_party_seven_day", "third-party 7d", 604800),
    ],
)
def test_each_quota_window_agy_reports_maps_to_its_usage_window(
    quota_name: str, expected_window_key: str, expected_label: str, expected_window_seconds: int
) -> None:
    usage_windows = build_usage_windows({quota_name: _window(0.25, remaining_amount=40)})

    assert usage_windows == {
        expected_window_key: {
            "used_percentage": 75.0,
            "resets_at": 1797588000,
            "window_seconds": expected_window_seconds,
            "label": expected_label,
        }
    }


def test_the_usage_windows_keep_their_order_whatever_order_agy_reports_them_in() -> None:
    quota = {name: _window(0.5) for name in ("3p-weekly", "gemini-weekly", "3p-5h", "gemini-5h")}

    assert list(build_usage_windows(quota)) == [
        "five_hour",
        "seven_day",
        "third_party_five_hour",
        "third_party_seven_day",
    ]


@pytest.mark.parametrize(
    "quota_window",
    [
        pytest.param(_window(1, "1970-01-01T00:00:00Z", reset_in_seconds=0), id="not_started"),
        pytest.param(_window(0.4, disabled=True), id="disabled"),
        pytest.param({"remaining_amount": 40, "reset_time": "2026-12-18T10:00:00Z"}, id="amount_only"),
        pytest.param("0.4", id="not_a_window"),
    ],
)
def test_a_quota_window_not_in_use_is_left_out(quota_window: object, caplog: pytest.LogCaptureFixture) -> None:
    assert build_usage_windows({"gemini-5h": quota_window, "gemini-weekly": _window(0.5)}) == {
        "seven_day": {"used_percentage": 50.0, "resets_at": 1797588000, "window_seconds": 604800, "label": "gemini 7d"}
    }
    assert caplog.text == ""


@pytest.mark.parametrize(
    "quota_window",
    [
        pytest.param(_window("0.4"), id="fraction_not_a_number"),
        pytest.param(_window(True), id="fraction_a_boolean"),
        pytest.param(_window(1.5), id="fraction_above_one"),
        pytest.param(_window(-0.1), id="fraction_below_zero"),
        pytest.param({"remaining_fraction": 0.4}, id="no_reset_time"),
        pytest.param(_window(0.4, "tomorrow"), id="reset_time_not_a_time"),
    ],
)
def test_a_malformed_quota_window_is_left_out_with_a_warning(
    quota_window: object, caplog: pytest.LogCaptureFixture
) -> None:
    assert build_usage_windows({"gemini-5h": quota_window}) == {}
    assert "Skipped quota window gemini-5h" in caplog.text


def test_a_quota_window_mngr_does_not_know_is_left_out() -> None:
    assert build_usage_windows({"gemini-daily": _window(0.5)}) == {}


@pytest.mark.parametrize(
    "quota",
    [
        pytest.param({}, id="empty"),
        pytest.param({name: _window(1, "1970-01-01T00:00:00Z") for name in AGY_STATUSLINE_QUOTA}, id="none_started"),
    ],
)
def test_quota_with_no_window_in_use_reports_nothing(tmp_path: Path, quota: dict[str, Any]) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _write_quota(state_dir, quota)

    run_pass(state_dir)

    assert _read_events(state_dir) == []
    assert not (state_dir / REPORTED_WINDOWS_PATH).exists()


def test_unchanged_usage_windows_are_reported_once_and_changed_ones_again(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _write_quota(state_dir, AGY_STATUSLINE_QUOTA)
    run_pass(state_dir)
    gemini_5h = AGY_STATUSLINE_QUOTA["gemini-5h"]
    _write_quota(state_dir, {**AGY_STATUSLINE_QUOTA, "gemini-5h": {**gemini_5h, "reset_in_seconds": 17000}})
    run_pass(state_dir)
    _write_quota(state_dir, {**AGY_STATUSLINE_QUOTA, "gemini-5h": {**gemini_5h, "remaining_amount": 7}})
    run_pass(state_dir)

    _write_quota(state_dir, {**AGY_STATUSLINE_QUOTA, "gemini-5h": {**gemini_5h, "remaining_fraction": 0.9}})
    run_pass(state_dir)
    run_pass(state_dir)

    assert [event["rate_limits"]["five_hour"]["used_percentage"] for event in _quota_events(state_dir)] == [
        1.767415,
        10.0,
    ]


def test_an_unreadable_record_of_the_reported_windows_reports_them_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _write_quota(state_dir, AGY_STATUSLINE_QUOTA)
    run_pass(state_dir)
    (state_dir / REPORTED_WINDOWS_PATH).write_text("{")

    run_pass(state_dir)

    assert [event["rate_limits"] for event in _quota_events(state_dir)] == [_GEMINI_USAGE_WINDOWS] * 2
    assert "usage_reported_windows.json" in caplog.text


def test_quota_windows_are_reported_before_any_request_reaches_the_transcript(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent"
    state_dir.mkdir()
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    _write_quota(state_dir, AGY_STATUSLINE_QUOTA)

    run_pass(state_dir)

    assert [event["rate_limits"] for event in _quota_events(state_dir)] == [_GEMINI_USAGE_WINDOWS]


def test_no_quota_windows_are_reported_before_a_baseline_is_recorded(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_quota(state_dir, AGY_STATUSLINE_QUOTA)

    run_pass(state_dir)

    assert _read_events(state_dir) == []


@pytest.mark.parametrize("quota_text", ["{", "[]"])
def test_unreadable_quota_windows_are_skipped_with_a_warning_and_the_requests_still_reported(
    tmp_path: Path, quota_text: str, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = _make_state_dir(tmp_path)
    _record_baseline_at(state_dir, _BEFORE_THE_FIXTURE)
    (state_dir / QUOTA_PATH).write_text(quota_text)
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 1)])

    run_pass(state_dir)

    assert [event.get("message_id") for event in _read_events(state_dir)] == [f"{_ROOT_CONVERSATION_ID}:1"]
    assert "quota windows" in caplog.text


def test_every_quota_window_key_the_emitter_reads_is_pinned() -> None:
    emitter_source = Path(antigravity_usage_emit.__file__).read_text()
    keys_read = set(re.findall(r'quota_window\.get\("(\w+)"\)', emitter_source))

    assert keys_read and keys_read <= STATUSLINE_QUOTA_WINDOW_KEYS, (
        f"the emitter reads quota window keys {sorted(keys_read)}, not all listed in STATUSLINE_QUOTA_WINDOW_KEYS; "
        "the release test that checks the agy binary pins only the listed keys"
    )


def test_main_records_the_baseline_and_then_reports_the_requests_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = _make_state_dir(tmp_path)
    monkeypatch.setenv("MNGR_AGENT_STATE_DIR", str(state_dir))
    request_after_the_baseline = {
        **_planner_record(_ROOT_CONVERSATION_ID, 2),
        "created_at": "2099-01-01T00:00:00.000000Z",
        "completed_at": "2099-01-01T00:00:04.000000Z",
    }

    assert antigravity_usage_emit.main([RECORD_BASELINE_FLAG]) == 0
    _append_records(state_dir, [_planner_record(_ROOT_CONVERSATION_ID, 1), request_after_the_baseline])
    assert antigravity_usage_emit.main([]) == 0

    assert [event["message_id"] for event in _read_events(state_dir)] == [f"{_ROOT_CONVERSATION_ID}:2"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-18T07:38:27.119122Z", datetime(2026, 12, 18, 7, 38, 27, 119122, tzinfo=timezone.utc)),
        ("2026-12-18T07:38:27.119122987Z", datetime(2026, 12, 18, 7, 38, 27, 119122, tzinfo=timezone.utc)),
        ("2026-12-18T07:38:27Z", datetime(2026, 12, 18, 7, 38, 27, tzinfo=timezone.utc)),
        ("2026-12-18T09:38:27.5+02:00", datetime(2026, 12, 18, 7, 38, 27, 500000, tzinfo=timezone.utc)),
        ("2026-12-18T07:38:27", datetime(2026, 12, 18, 7, 38, 27, tzinfo=timezone.utc)),
        ("2026-13-18T07:38:27Z", None),
        ("0001-01-01T00:00:00+01:00", None),
        ("2026-12-18T07:38:27Z trailing", None),
        ("", None),
        (1796380707, None),
    ],
)
def test_record_times_are_read_as_utc_to_the_microsecond(value: object, expected: datetime | None) -> None:
    assert parse_record_time(value) == expected


def test_the_emitter_parses_as_python_3_9_and_imports_only_the_standard_library() -> None:
    emitter_path = Path(antigravity_usage_emit.__file__)

    tree = ast.parse(emitter_path.read_text(), feature_version=(3, 9))

    imported_root_names = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert sorted(name for name in imported_root_names if name not in sys.stdlib_module_names) == []
