import json
from typing import Any

import pytest

from imbue.mngr.api.transcript import _REASONING_DISPLAY_LIMIT
from imbue.mngr.api.transcript import _TOOL_OUTPUT_DISPLAY_LIMIT
from imbue.mngr.api.transcript import _format_event_human
from imbue.mngr.api.transcript import _get_event_role
from imbue.mngr.api.transcript import _render_content
from imbue.mngr.api.transcript import format_transcript_human
from imbue.mngr.api.transcript import parse_transcript_events
from imbue.mngr.cli.testing import LEGACY_SAMPLE_TRANSCRIPT_EVENTS
from imbue.mngr.cli.testing import SAMPLE_ATIF_STREAM_EVENTS
from imbue.mngr.errors import MngrError
from imbue.mngr.utils.testing import capture_loguru


def test_get_event_role_maps_atif_records() -> None:
    assert _get_event_role({"type": "step", "source": "user"}) == "user"
    assert _get_event_role({"type": "step", "source": "agent"}) == "agent"
    assert _get_event_role({"type": "step", "source": "system"}) == "system"
    assert _get_event_role({"type": "observation", "results": []}) == "tool"
    assert _get_event_role({"type": "header", "schema_version": "ATIF-v1.7"}) is None


def test_get_event_role_returns_none_for_unknown_type() -> None:
    assert _get_event_role({"type": "something_else"}) is None


def test_get_event_role_returns_none_for_empty_event() -> None:
    assert _get_event_role({}) is None


def _parse_events(content: str, roles: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return parse_transcript_events(
        content,
        roles=roles,
        source_description="transcript file 'events.jsonl' for agent 'test-agent'",
    )


def _user_step_line(message: str) -> str:
    return json.dumps({"type": "step", "source": "user", "message": message})


def _agent_step_line(message: str) -> str:
    return json.dumps({"type": "step", "source": "agent", "message": message})


def test_parse_transcript_events_parses_jsonl_lines() -> None:
    content = _user_step_line("hello") + "\n" + _agent_step_line("hi") + "\n"
    events = _parse_events(content)
    assert [event["source"] for event in events] == ["user", "agent"]


def test_parse_transcript_events_filters_by_role() -> None:
    content = (
        _user_step_line("hello")
        + "\n"
        + _agent_step_line("hi")
        + "\n"
        + json.dumps({"type": "observation", "results": [{"source_call_id": "c1", "content": "ok"}]})
        + "\n"
    )
    events = _parse_events(content, roles=("user",))
    assert len(events) == 1
    assert events[0]["message"] == "hello"


def test_parse_transcript_events_filters_multiple_roles() -> None:
    content = (
        _user_step_line("hello")
        + "\n"
        + _agent_step_line("hi")
        + "\n"
        + json.dumps({"type": "observation", "results": [{"source_call_id": "c1", "content": "ok"}]})
        + "\n"
    )
    events = _parse_events(content, roles=("user", "tool"))
    assert [event["type"] for event in events] == ["step", "observation"]


def test_parse_transcript_events_skips_blank_lines() -> None:
    content = "\n\n" + _user_step_line("hello") + "\n\n"
    assert len(_parse_events(content)) == 1


def test_parse_transcript_events_skips_malformed_json() -> None:
    content = "not json\n" + _user_step_line("hello") + "\n"
    # Mid-file malformed lines emit a logger.warning; absorb it so it doesn't
    # leak to uncaptured output. The dedicated mid-file warning test asserts on it.
    with capture_loguru(level="WARNING"):
        events = _parse_events(content)
    assert len(events) == 1


def test_parse_transcript_events_warns_on_mid_file_corruption() -> None:
    content = _user_step_line("hello") + "\n" + "this is not json {{{\n" + _agent_step_line("hi") + "\n"
    with capture_loguru(level="WARNING") as log_output:
        events = _parse_events(content)
    assert len(events) == 2
    assert "Skipped corrupt JSONL line" in log_output.getvalue()


def test_parse_transcript_events_silent_on_partial_last_line() -> None:
    content = _user_step_line("hello") + "\nincomplete{"
    with capture_loguru(level="WARNING") as log_output:
        events = _parse_events(content)
    assert len(events) == 1
    assert log_output.getvalue() == ""


def test_parse_transcript_events_warns_when_a_role_filter_matches_nothing() -> None:
    content = _user_step_line("hello") + "\n"
    with capture_loguru(level="WARNING") as log_output:
        events = _parse_events(content, roles=("assistant",))
    assert events == []
    assert "--role assistant" in log_output.getvalue()
    assert "user, agent, system, tool" in log_output.getvalue()


def test_parse_transcript_events_rejects_an_old_format_stream() -> None:
    content = "\n".join(json.dumps(event) for event in LEGACY_SAMPLE_TRANSCRIPT_EVENTS) + "\n"

    with pytest.raises(MngrError) as exc_info:
        _parse_events(content)

    assert "agent 'test-agent'" in str(exc_info.value)
    assert "pre-ATIF" in str(exc_info.value)


def test_parse_transcript_events_rejects_an_old_format_stream_even_when_filtering() -> None:
    # The role filter must not hide the old-format error: legacy records map to no
    # ATIF role, so filtering would otherwise silently yield an empty transcript.
    content = json.dumps(LEGACY_SAMPLE_TRANSCRIPT_EVENTS[1]) + "\n"

    with pytest.raises(MngrError):
        _parse_events(content, roles=("agent",))


def test_format_atif_agent_step_shows_message_thinking_and_tool_calls() -> None:
    event = {
        "type": "step",
        "timestamp": "2026-01-01T00:00:01Z",
        "source": "agent",
        "message": "running it",
        "reasoning_content": "the user wants the thing",
        "tool_calls": [{"tool_call_id": "c1", "function_name": "Bash", "arguments": {"command": "echo hi"}}],
    }

    result = _format_event_human(event, is_full=False)

    assert result.startswith("[2026-01-01T00:00:01Z] agent:")
    assert "(thinking) the user wants the thing" in result
    assert "running it" in result
    assert '-> Bash({"command":"echo hi"})' in result


def test_format_atif_step_truncates_tool_arguments_unless_full() -> None:
    long_command = "x" * 500
    event = {
        "type": "step",
        "timestamp": "2026-01-01T00:00:01Z",
        "source": "agent",
        "message": "",
        "tool_calls": [{"tool_call_id": "c1", "function_name": "Bash", "arguments": {"command": long_command}}],
    }

    truncated = _format_event_human(event, is_full=False)
    full = _format_event_human(event, is_full=True)

    assert "..." in truncated
    assert long_command not in truncated
    assert long_command in full


def test_format_atif_observation_shows_tool_name_error_and_output() -> None:
    event = {
        "type": "observation",
        "timestamp": "2026-01-01T00:00:02Z",
        "results": [
            {"source_call_id": "c1", "content": "boom", "extra": {"is_error": True, "tool_name": "Bash"}},
        ],
    }

    result = _format_event_human(event, is_full=False)

    assert "tool (Bash) [ERROR]:" in result
    assert "boom" in result


def test_format_atif_observation_truncates_output_unless_full() -> None:
    long_output = "y" * 3000
    event = {
        "type": "observation",
        "timestamp": "2026-01-01T00:00:02Z",
        "results": [{"source_call_id": "c1", "content": long_output, "extra": {"tool_name": "Bash"}}],
    }

    truncated = _format_event_human(event, is_full=False)
    full = _format_event_human(event, is_full=True)

    assert truncated.endswith("y" * _TOOL_OUTPUT_DISPLAY_LIMIT + "...")
    assert long_output in full


def test_format_atif_system_step_renders_inline_observation() -> None:
    event = {
        "type": "step",
        "timestamp": "2026-01-01T00:00:03Z",
        "source": "system",
        "message": "Context compaction performed",
        "observation": {"results": [{"content": "Summary: prior context."}]},
    }

    result = _format_event_human(event, is_full=False)

    assert result.startswith("[2026-01-01T00:00:03Z] system:")
    assert "Context compaction performed" in result
    assert "Summary: prior context." in result


def test_format_atif_step_truncates_reasoning_unless_full() -> None:
    long_reasoning = "z" * 900
    event = {
        "type": "step",
        "timestamp": "2026-01-01T00:00:01Z",
        "source": "agent",
        "reasoning_content": long_reasoning,
    }

    truncated = _format_event_human(event, is_full=False)
    full = _format_event_human(event, is_full=True)

    assert truncated.endswith("z" * _REASONING_DISPLAY_LIMIT + "...")
    assert long_reasoning in full


def test_format_atif_step_without_content_is_no_content() -> None:
    event = {"type": "step", "timestamp": "2026-01-01T00:00:01Z", "source": "agent"}

    result = _format_event_human(event, is_full=False)

    assert result == "[2026-01-01T00:00:01Z] agent:\n(no content)"


def test_format_atif_observation_without_results_says_no_results() -> None:
    event = {"type": "observation", "timestamp": "2026-01-01T00:00:02Z", "results": []}

    result = _format_event_human(event, is_full=False)

    assert result == "[2026-01-01T00:00:02Z] tool: (no results)"


def test_render_content_renders_text_and_image_parts() -> None:
    rendered = _render_content(
        [
            {"type": "text", "text": "before the screenshot"},
            {"type": "image", "source": {"media_type": "image/png", "path": "images/shot.png"}},
            {"type": "text", "text": "after the screenshot"},
        ]
    )

    assert rendered == "before the screenshot\n[image: image/png]\nafter the screenshot"


def test_render_content_passes_a_plain_string_through() -> None:
    assert _render_content("just text") == "just text"


def test_format_transcript_human_separates_events_with_a_blank_line() -> None:
    rendered = format_transcript_human(SAMPLE_ATIF_STREAM_EVENTS[1:3], is_full=False)

    assert rendered == (
        "[2026-01-01T00:00:00Z] user:\nHello\n"
        "\n"
        '[2026-01-01T00:00:01Z] agent:\nWorld\n  -> Bash({"command":"echo ok"})\n'
    )


def test_format_transcript_human_renders_no_events_as_empty() -> None:
    assert format_transcript_human([], is_full=False) == ""
