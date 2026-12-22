"""The emitter reads what mngr_antigravity's raw-transcript decoder and statusLine script write, where the agent keeps it."""

import json
import shutil
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr_antigravity.antigravity_config import AGY_HOME_RELATIVE_PATH
from imbue.mngr_antigravity.antigravity_config import QUOTA_FILENAME
from imbue.mngr_antigravity.antigravity_config import get_antigravity_settings_path
from imbue.mngr_antigravity.resources import decode_agy_transcript
from imbue.mngr_antigravity.resources.testing import AGY_STATUSLINE_QUOTA
from imbue.mngr_antigravity.resources.testing import STATUS_DONE
from imbue.mngr_antigravity.resources.testing import assistant_step
from imbue.mngr_antigravity.resources.testing import make_agent_conversation
from imbue.mngr_antigravity.resources.testing import make_conversation_db
from imbue.mngr_antigravity.resources.testing import run_statusline
from imbue.mngr_antigravity.resources.testing import trajectory_metadata_blob
from imbue.mngr_antigravity.resources.testing import user_step
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import EVENTS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import QUOTA_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import SETTINGS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import parse_record_time
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import record_baseline
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import run_pass

_ROOT_CONVERSATION_ID: Final[str] = "5a5a5a5a-1111-4111-8111-111111111111"
_SUBAGENT_CONVERSATION_ID: Final[str] = "6b6b6b6b-2222-4222-8222-222222222222"
_USER_INPUT_STEP_TYPE: Final[int] = 14
_PLANNER_RESPONSE_STEP_TYPE: Final[int] = 15
# 2026-12-18T07:46:14Z in epoch seconds.
_FIRST_STEP_SECONDS: Final[int] = 1797579974


def _planner_step(usage: dict[str, Any], seconds: int) -> bytes:
    return assistant_step(
        "<reply>",
        usage=usage,
        model_info_name="gemini-4-carbon",
        seconds=seconds,
        completed_at=(seconds + 4, 250_000_000),
    )


def test_the_emitter_reports_each_request_the_decoder_writes_under_the_root_conversation(tmp_path: Path) -> None:
    state_dir, app_data_dir = make_agent_conversation(
        tmp_path,
        _ROOT_CONVERSATION_ID,
        [
            (0, _USER_INPUT_STEP_TYPE, STATUS_DONE, user_step("<task>", seconds=_FIRST_STEP_SECONDS)),
            (
                1,
                _PLANNER_RESPONSE_STEP_TYPE,
                STATUS_DONE,
                _planner_step(
                    {"input_tokens": 1200, "output_tokens": 40, "cache_read_tokens": 300, "message_id": "m1"},
                    _FIRST_STEP_SECONDS + 1,
                ),
            ),
        ],
    )
    make_conversation_db(
        app_data_dir / "conversations" / f"{_SUBAGENT_CONVERSATION_ID}.db",
        [
            (
                0,
                _PLANNER_RESPONSE_STEP_TYPE,
                STATUS_DONE,
                _planner_step(
                    {"input_tokens": 700, "output_tokens": 9, "cache_write_tokens": 64, "message_id": "m2"},
                    _FIRST_STEP_SECONDS + 10,
                ),
            )
        ],
        trajectory_metadata=trajectory_metadata_blob(
            parent_conversation_id=_ROOT_CONVERSATION_ID, root_conversation_id=_ROOT_CONVERSATION_ID, nesting_depth=1
        ),
    )
    (state_dir / "antigravity_conversation_ids").write_text(f"{_ROOT_CONVERSATION_ID}\n{_SUBAGENT_CONVERSATION_ID}\n")
    baseline = parse_record_time("2026-12-18T07:00:00Z")
    assert baseline is not None
    record_baseline(state_dir, baseline)

    decode_agy_transcript.run_once(state_dir, app_data_dir)
    run_pass(state_dir)

    events = [json.loads(line) for line in (state_dir / EVENTS_PATH).read_text().splitlines()]
    assert [(event["message_id"], event["session_id"], event["model"], event["tokens"]) for event in events] == [
        (
            f"{_ROOT_CONVERSATION_ID}:1",
            _ROOT_CONVERSATION_ID,
            "gemini/gemini-4-carbon",
            {"input": 1200, "output": 40, "cache_read": 300, "cache_creation": 0},
        ),
        (
            f"{_SUBAGENT_CONVERSATION_ID}:0",
            _ROOT_CONVERSATION_ID,
            "gemini/gemini-4-carbon",
            {"input": 700, "output": 9, "cache_read": 0, "cache_creation": 64},
        ),
    ]
    assert events[0]["timestamp"] == "2026-12-18T07:46:19.250000000Z"


def test_the_emitter_reads_the_agy_settings_of_the_agent_s_own_home() -> None:
    assert SETTINGS_PATH == get_antigravity_settings_path(Path(*AGY_HOME_RELATIVE_PATH))


@pytest.mark.skipif(shutil.which("jq") is None, reason="statusline.sh records the quota windows with jq")
def test_the_emitter_reports_the_quota_windows_agy_gives_the_statusline(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    baseline = parse_record_time("2026-12-18T07:00:00Z")
    assert baseline is not None
    record_baseline(state_dir, baseline)

    run_statusline(
        state_dir,
        json.dumps({"conversation_id": _ROOT_CONVERSATION_ID, "agent_state": "idle", "quota": AGY_STATUSLINE_QUOTA}),
    )
    run_pass(state_dir)

    (event,) = [json.loads(line) for line in (state_dir / EVENTS_PATH).read_text().splitlines()]
    assert event["rate_limits"] == {
        "five_hour": {
            "used_percentage": 1.767415,
            "resets_at": 1797596987,
            "window_seconds": 18000,
            "label": "gemini 5h",
        },
        "seven_day": {
            "used_percentage": 50.830576,
            "resets_at": 1797717269,
            "window_seconds": 604800,
            "label": "gemini 7d",
        },
    }


def test_the_emitter_reads_the_quota_file_the_statusline_writes() -> None:
    assert QUOTA_PATH == Path(QUOTA_FILENAME)
