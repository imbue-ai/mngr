from pathlib import Path

import pytest

import imbue.mngr_claude.resources as resources_package
from imbue.mngr_claude.resources import stream_snapshot

_FIXTURE_DIR = Path(resources_package.__file__).parent / "test_fixtures"


def _read_fixture(name: str) -> str:
    return (_FIXTURE_DIR / name).read_text(encoding="utf-8")


def _in_gray_of_2_1_355(pane: str) -> str:
    """``pane``, captured from an older Claude Code, with its status lines in the gray 2.1.355 draws them in."""
    assert "38;5;246m" in pane
    return pane.replace("38;5;246m", "38;5;248m")


def _render_full(fixture_name: str, ingest_count: int) -> str:
    block = stream_snapshot.extract_latest_assistant_block(_read_fixture(fixture_name))
    assert block is not None
    state = stream_snapshot.StreamBufferState()
    conversion = stream_snapshot.convert_block_to_markdown(block)
    for _ in range(ingest_count):
        state.ingest_block(conversion, has_marker=True)
    return stream_snapshot.format_buffer("uuid-test", state.body_lines)


def test_strip_ansi_removes_csi_and_osc() -> None:
    text = "\x1b[1mbold\x1b[0m \x1b]8;id=1;https://x.com\x1b\\link\x1b]8;;\x1b\\"
    assert stream_snapshot.strip_ansi(text) == "bold link"


def test_assistant_marker_is_achromatic_white() -> None:
    # The real assistant marker uses 256-color 231 (default text color, dark mode).
    line = "\x1b[38;5;231m\x1b[49m●\x1b[39m hello"
    assert stream_snapshot._marker_prefix_is_assistant(line)


def test_recording_circle_marker_is_recognised() -> None:
    """Claude draws the content-block marker as U+23FA as well as U+25CF."""
    line = "\x1b[38;5;231m\u23fa\x1b[39m Eilert Solheim came to the lighthouse"
    assert stream_snapshot._marker_prefix_is_assistant(line)
    assert stream_snapshot._line_is_any_marker(line)


def test_recording_circle_marker_extracts_the_same_region() -> None:
    """A real pane capture extracts identically with either marker glyph."""
    pane = _read_fixture("stream_markdown_demo_full.txt")
    with_dot = stream_snapshot.extract_message_region(pane)
    with_record = stream_snapshot.extract_message_region(pane.replace("\u25cf", "\u23fa"))
    assert with_dot is not None and with_record is not None
    assert len(with_dot[0]) == len(with_record[0])


def test_tool_marker_is_chromatic_and_rejected() -> None:
    # The real tool-call marker uses 256-color 114 (green).
    line = "\x1b[38;5;114m●\x1b[39m Skill(blueprint-generate)"
    assert stream_snapshot._line_is_any_marker(line)
    assert not stream_snapshot._marker_prefix_is_assistant(line)


def test_status_marker_mid_gray_is_rejected() -> None:
    # The footer status dot uses 256-color 246 (mid gray).
    line = "          \x1b[38;5;246m● high · /effort"
    assert stream_snapshot._line_is_any_marker(line)
    assert not stream_snapshot._marker_prefix_is_assistant(line)


def test_default_foreground_marker_accepted() -> None:
    # A light-mode terminal would render the marker in default/black.
    assert stream_snapshot._marker_prefix_is_assistant("\x1b[39m● text")
    assert stream_snapshot._marker_prefix_is_assistant("\x1b[38;5;16m● text")


def test_render_inline_bold_italic_link_code() -> None:
    state = stream_snapshot._InlineState()
    line = (
        "This is \x1b[1mbold\x1b[0m and \x1b[3mitalic\x1b[0m, a link to "
        "\x1b[94m\x1b]8;id=1;https://anthropic.com\x1b\\Anthropic\x1b[39m\x1b]8;;\x1b\\"
        " and \x1b[38;5;153mfoo()\x1b[39m code."
    )
    rendered = stream_snapshot.render_inline_line(line, state)
    assert rendered == "This is **bold** and *italic*, a link to [Anthropic](https://anthropic.com) and `foo()` code."


def test_render_inline_writes_a_link_to_its_own_text_as_a_bare_url() -> None:
    line = "See \x1b]8;id=1;https://example.com/a\x1b\\https://example.com/a\x1b]8;;\x1b\\ first."
    assert (
        stream_snapshot.render_inline_line(line, stream_snapshot._InlineState()) == "See https://example.com/a first."
    )


def test_render_inline_no_empty_markers_across_lines() -> None:
    # Bold opened on a heading line and closed at the start of the next line must
    # not leave a spurious "****" behind.
    state = stream_snapshot._InlineState()
    first = stream_snapshot.render_inline_line("\x1b[1mMarkdown Demo", state)
    assert first == "**Markdown Demo**"
    second = stream_snapshot.render_inline_line("\x1b[0mThis is plain.", state)
    assert second == "This is plain."


def test_convert_table_to_pipes() -> None:
    table = [
        "┌─┬─┐",
        "│ Name │ Value │",
        "├─┼─┤",
        "│ alpha │ 1 │",
        "└─┴─┘",
    ]
    assert stream_snapshot.convert_table(table) == [
        "| Name | Value |",
        "| --- | --- |",
        "| alpha | 1 |",
    ]


def test_extract_message_region_marker_anchored() -> None:
    pane = "\x1b[38;5;231m\x1b[49m●\x1b[39m First line.\n  Second line.\n\n────────\n❯ "
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    lines, has_marker = result
    assert has_marker is True
    assert [stream_snapshot.strip_ansi(line) for line in lines] == ["First line.", "Second line."]


def test_extract_message_region_markerless_tail() -> None:
    # A scrolled message: no marker visible, just the indented tail above the footer.
    pane = (
        "  40. the tunnel led down.\n"
        "  41. cold air poured out.\n"
        "  42. they walked in silence.\n"
        "\n"
        "✻ Thinking…\n"
        "────────\n"
        "❯ \n"
        "  [12:00 user@host /x] branch\n"
    )
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    lines, has_marker = result
    assert has_marker is False
    assert [stream_snapshot.strip_ansi(line) for line in lines] == [
        "40. the tunnel led down.",
        "41. cold air poured out.",
        "42. they walked in silence.",
    ]


def test_block_above_a_tool_output_connector_is_finished_without_colors() -> None:
    # A tool call begins as the message ends; its grey marker circle is off, so in a
    # capture without colors its line looks like an indented continuation. The "⎿"
    # connector under it still shows the message has ended.
    pane = (
        "\x1b[38;5;231m●\x1b[39m The answer is below.\n"
        "  Here are the details.\n"
        "  Running 1 shell command…\n"
        "  ⎿  $ cd /home/user/project\n"
        "     echo hello\n"
        "\n"
        "────────\n"
    )
    assert stream_snapshot.extract_message_region(pane) is None


def test_extract_keeps_assistant_text_containing_running() -> None:
    # Ordinary prose that merely starts with "Running" must not be truncated; only
    # the "⎿" connector ends the block, and there is none here.
    pane = "\x1b[38;5;231m●\x1b[39m A short tale.\n  Running water flowed past the old mill all night.\n\n────────\n"
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    lines, _ = result
    assert [stream_snapshot.strip_ansi(line) for line in lines] == [
        "A short tale.",
        "Running water flowed past the old mill all night.",
    ]


@pytest.mark.parametrize(
    "fixture_name",
    [
        # The previous turn's reply, the line that ended that turn, the next message, and its tool call.
        pytest.param("stream_previous_reply_above_sent_message.txt", id="previous_reply_above_next_message"),
        # The same reply as the next turn starts, before Claude has drawn its message.
        pytest.param("stream_previous_reply_above_turn_end_line.txt", id="previous_reply_above_turn_end_line"),
        pytest.param("stream_reply_above_running_tool.txt", id="running_tool_call"),
        # The reply, the gray "Ran 3 shell commands" its tool calls collapsed into, a subagent
        # call, and the background-agents list ("● main") under the input box.
        pytest.param("stream_reply_above_ran_tool_group.txt", id="finished_tool_group_summary"),
        # A tool group starting under the reply while its gray marker is blinked off, before the
        # tool output connector has drawn.
        pytest.param("stream_reply_above_blinking_tool_marker.txt", id="blinked_off_tool_marker"),
        # A tool call waiting on a hook, under the gray output of the one before it: tmux wrote no
        # escape for its gray marker, since the row above ended in that gray.
        pytest.param(
            "stream_reply_above_pending_tool_marker_under_tool_output.txt", id="tool_marker_in_the_color_above_it"
        ),
        # The same in a turn that has written no message.
        pytest.param("stream_pending_tool_marker_under_tool_output.txt", id="tool_marker_alone_in_the_color_above_it"),
    ],
)
def test_block_with_more_of_the_conversation_under_it_is_not_being_written(fixture_name: str) -> None:
    """Real captures whose last assistant block is finished, in the gray they were drawn in and in 2.1.355's."""
    pane = _read_fixture(fixture_name)
    assert stream_snapshot.extract_message_region(pane) is None
    assert stream_snapshot.extract_message_region(_in_gray_of_2_1_355(pane)) is None


@pytest.mark.parametrize(
    ("fixture_name", "expected_first_line"),
    [
        # The previous turn's reply is on screen above the message this one answers.
        pytest.param(
            "stream_reply_being_written_under_sent_message.txt",
            "The Instagram DMs template is now public: https://github.com/exampleuser/instagram-dms",
            id="under_sent_message",
        ),
        pytest.param(
            "stream_reply_above_queued_message_2_1_227.txt",
            "Paragraph 1: the scroll fix keeps the newest message in view while photos and videos load, and this "
            "sentence is here to make the reply long enough that its first line scrolls off the top of the",
            id="above_indented_queued_message",
        ),
        pytest.param(
            "stream_reply_above_queued_message_2_1_323.txt",
            "Paragraph 1: the scroll fix keeps the newest message in view while photos and videos load, and this "
            "sentence is here to make the reply long enough that its first line scrolls off the top of the",
            id="above_gray_queued_message",
        ),
        pytest.param(
            "stream_reply_above_queued_message_2_1_355.txt",
            "The map is at https://example.com/12751814 today.",
            id="above_lighter_gray_queued_message",
        ),
        # The spinner, with its tip under it, while the turn's Stop hooks run.
        pytest.param(
            "stream_table_with_wrapped_cells.txt", "| Option | What it does | Trade-off |", id="above_spinner_and_tip"
        ),
    ],
)
def test_block_with_only_transient_rows_under_it_is_being_written(fixture_name: str, expected_first_line: str) -> None:
    """Real captures whose last assistant block is the last thing in the conversation."""
    result = stream_snapshot.extract_message_region(_read_fixture(fixture_name))
    assert result is not None
    lines, has_marker = result
    assert has_marker is True
    assert stream_snapshot.convert_block_to_markdown(lines).lines[0] == expected_first_line


_SPINNER_ROW = "\x1b[38;5;174m✻\x1b[39m \x1b[38;5;174mThinking it over… \x1b[38;5;246m(3s)\x1b[39m"
# The blank row and the input box Claude draws under its conversation.
_BLANK_ROW_AND_INPUT_BOX = "\n────────\n❯\xa0\n────────\n"


@pytest.mark.parametrize(
    "sent_message_row",
    [
        pytest.param("\x1b[38;5;239m\x1b[48;5;237m❯ \x1b[38;5;231mAnd the next thing?\x1b[39m", id="claude_2_1_227"),
        pytest.param("\x1b[38;5;246m\x1b[48;5;237m❯ \x1b[38;5;231mAnd the next thing?\x1b[39m", id="claude_2_1_323"),
        pytest.param("\x1b[38;5;248m\x1b[48;5;236m❯ \x1b[38;5;231mAnd the next thing?\x1b[39m", id="claude_2_1_355"),
        pytest.param(
            "\x1b[38;5;239m\x1b[48;5;237m❯ \x1b[38;5;231mWait… what about the tests?\x1b[39m",
            id="text_with_an_ellipsis",
        ),
    ],
)
def test_block_directly_above_a_sent_message_is_not_being_written(sent_message_row: str) -> None:
    pane = f"\x1b[38;5;231m●\x1b[39m All done.\n\n{sent_message_row}\n{_BLANK_ROW_AND_INPUT_BOX}"
    assert stream_snapshot.extract_message_region(pane) is None


@pytest.mark.parametrize(
    "spinner_row",
    [
        pytest.param(_SPINNER_ROW, id="with_its_glyph"),
        pytest.param(
            "  \x1b[38;5;174mRunning the tests\x1b[38;5;216m…\x1b[38;5;174m \x1b[38;5;246m(12s · ↓\x1b[39m "
            "\x1b[38;5;246m490 tokens)",
            id="glyph_blinked_off",
        ),
    ],
)
def test_block_above_a_spinner_with_a_verb_of_several_words_is_read_without_the_spinner(spinner_row: str) -> None:
    pane = f"\x1b[38;5;231m●\x1b[39m Still going.\n\n{spinner_row}\n{_BLANK_ROW_AND_INPUT_BOX}"
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    assert [stream_snapshot.strip_ansi(line) for line in result[0]] == ["Still going."]


def test_spinner_with_its_glyph_blinked_off_is_not_read_as_the_message() -> None:
    """A real capture of a block Claude has just started, with the spinner under it drawn without its glyph."""
    result = stream_snapshot.extract_message_region(_read_fixture("stream_spinner_under_empty_marker.txt"))
    assert result is not None
    assert stream_snapshot.convert_block_to_markdown(result[0]).lines == [""]


@pytest.mark.parametrize(
    ("block_row", "expected_text"),
    [
        pytest.param("  Hmm… that is odd.", "Hmm… that is odd.", id="word_in_the_text_color"),
        pytest.param(
            "  \x1b[38;5;153mfoo\x1b[39m… and then the rest.", "foo… and then the rest.", id="inline_code_span"
        ),
        pytest.param(
            "  \x1b[38;5;153mfoo…\x1b[39m and then the rest.",
            "foo… and then the rest.",
            id="inline_code_span_holding_the_ellipsis",
        ),
        pytest.param("  \x1b[38;5;153mfoo…\x1b[39m", "foo…", id="only_an_inline_code_span"),
        pytest.param(
            "  \x1b[94m\x1b]8;id=1;https://example.com/a\x1b\\See more…\x1b[39m\x1b]8;;\x1b\\",
            "See more…",
            id="only_a_link",
        ),
        pytest.param(
            '  \x1b[34mreturn\x1b[39m \x1b[31m"wait…"\x1b[39m', 'return "wait…"', id="code_with_every_token_colored"
        ),
    ],
)
def test_block_row_starting_with_a_word_and_an_ellipsis_is_not_taken_for_the_spinner(
    block_row: str, expected_text: str
) -> None:
    pane = f"\x1b[38;5;231m●\x1b[39m Let me think.\n{block_row}\n  One more row.\n\n────────\n"
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    assert [stream_snapshot.strip_ansi(line) for line in result[0]] == [
        "Let me think.",
        expected_text,
        "One more row.",
    ]


def test_block_row_starting_with_a_marker_glyph_is_read_as_a_row_of_the_block() -> None:
    pane = (
        "\x1b[38;5;231m●\x1b[39m Status of the services:\n"
        "  ● api is running\n"
        "  ● db is running\n"
        f"\n{_SPINNER_ROW}\n{_BLANK_ROW_AND_INPUT_BOX}"
    )
    result = stream_snapshot.extract_message_region(pane)
    assert result is not None
    assert [stream_snapshot.strip_ansi(line) for line in result[0]] == [
        "Status of the services:",
        "● api is running",
        "● db is running",
    ]


_CODE_BLOCK_WITH_TWO_BLANK_ROWS = (
    "\x1b[38;5;231m●\x1b[39m Here is the module.\n"
    "\n"
    "  \x1b[34mimport\x1b[39m os\n"
    "\n"
    "\n"
    "  \x1b[34mdef\x1b[39m main():\n"
    "      \x1b[34mpass\x1b[39m\n"
)


@pytest.mark.parametrize(
    "pane_above_input_box",
    [
        pytest.param(_CODE_BLOCK_WITH_TWO_BLANK_ROWS, id="rest_of_a_code_block"),
        # The notice Claude right-aligns above its input box, in a color other than the status gray.
        pytest.param(
            "\x1b[38;5;231m●\x1b[39m Here is the module.\n\n  \x1b[34mimport\x1b[39m os\n\n\n"
            + " " * 40
            + "\x1b[38;5;114m✔ Update installed · /restart to apply\n",
            id="notice_in_another_color",
        ),
    ],
)
def test_block_whose_region_two_blank_rows_ended_is_being_written(pane_above_input_box: str) -> None:
    result = stream_snapshot.extract_message_region(f"{pane_above_input_box}{_BLANK_ROW_AND_INPUT_BOX}")
    assert result is not None
    assert [stream_snapshot.strip_ansi(line) for line in result[0]] == ["Here is the module.", "", "import os"]


def test_block_whose_region_two_blank_rows_ended_is_not_being_written_above_a_tool_call() -> None:
    tool_call_row = "\x1b[38;5;114m●\x1b[39m Bash(ls)"
    pane = f"{_CODE_BLOCK_WITH_TWO_BLANK_ROWS}\n{tool_call_row}\n{_BLANK_ROW_AND_INPUT_BOX}"
    assert stream_snapshot.extract_message_region(pane) is None


def test_wrapped_table_cells_are_joined_into_their_row() -> None:
    """A real capture of a table whose cells wrap onto a second and third line."""
    block = stream_snapshot.extract_latest_assistant_block(_read_fixture("stream_table_with_wrapped_cells.txt"))
    assert block is not None
    assert stream_snapshot.convert_block_to_markdown(block).lines == [
        "| Option | What it does | Trade-off |",
        "| --- | --- | --- |",
        "| Anchor | Only reads text the agent wrote after the current message, so an older reply can never come "
        "back as a preview of the new one | Depends on how the terminal draws the message the user sent, which can "
        "change between versions |",
        "| Tolerant | Treats a preview as already shown when most of its words match a reply the chat already has "
        "| A brand new reply that repeats an older one closely may lose its preview for a moment |",
        "Both options were measured against the same recordings.",
    ]


def test_prose_under_a_code_block_that_ends_in_a_colored_token_is_not_read_as_code() -> None:
    # tmux writes the escape that ends the string's color where the next cell is drawn: at the
    # start of the prose row, since the blank row between them has no cells.
    pane = (
        "\x1b[38;5;231m●\x1b[39m Here is the function.\n"
        "\n"
        '  \x1b[34mreturn\x1b[39m \x1b[31m"hello"\n'
        "\n"
        "\x1b[39m  It \x1b[1malways\x1b[0m greets.\n"
        f"{_BLANK_ROW_AND_INPUT_BOX}"
    )
    block = stream_snapshot.extract_latest_assistant_block(pane)
    assert block is not None
    assert stream_snapshot.convert_block_to_markdown(block).lines == [
        "Here is the function.",
        "",
        "```",
        'return "hello"',
        "```",
        "",
        "It **always** greets.",
    ]


def test_each_row_starts_with_the_escapes_for_the_style_the_rows_above_left_in_force() -> None:
    pane = "\n".join(
        [
            "\x1b[38;5;246mgray \x1b[1mbold",
            # A background whose last operand is 0, which is not a reset.
            "still gray and bold\x1b[0m\x1b[48;5;0mon black",
            "\x1b[38;2;10;0;30mtruecolor\x1b[39m",
            "plain on black\x1b[49m",
            "plain",
        ]
    )
    assert stream_snapshot._rows_in_their_own_style(pane) == [
        "\x1b[38;5;246mgray \x1b[1mbold",
        "\x1b[38;5;246m\x1b[1mstill gray and bold\x1b[0m\x1b[48;5;0mon black",
        "\x1b[48;5;0m\x1b[38;2;10;0;30mtruecolor\x1b[39m",
        "\x1b[48;5;0mplain on black\x1b[49m",
        "plain",
    ]


def test_indented_default_color_marker_is_not_an_assistant_block() -> None:
    assert not stream_snapshot._marker_prefix_is_assistant("\x1b[1m  ● main\x1b[0m")


def test_a_background_color_does_not_make_a_gray_marker_an_assistant_block() -> None:
    assert not stream_snapshot._marker_prefix_is_assistant("\x1b[38;5;246;48;5;97m● Running 1 shell command")


def test_status_gray_starts_on_a_blank_or_a_glyph() -> None:
    assert stream_snapshot._starts_in_status_gray("  \x1b[38;5;246mRan \x1b[1m3\x1b[0m shell commands")
    assert stream_snapshot._starts_in_status_gray("\x1b[38;5;246m \x1b[39m Running 1 shell command…")
    assert stream_snapshot._starts_in_status_gray("  \x1b]8;;file:///tmp/a\x07\x1b[38;5;246mRead 1 file\x1b]8;;\x07")
    assert stream_snapshot._starts_in_status_gray("  \x1b[38;5;246;48;5;33mRan 3 shell commands")
    assert stream_snapshot._starts_in_status_gray("  \x1b[38;5;246;48;2;0;97;37mRan 3 shell commands")
    assert not stream_snapshot._starts_in_status_gray("  \x1b[38;5;231mRan out of ideas, so I stopped.")
    assert not stream_snapshot._starts_in_status_gray("  \x1b[32m# check the cache\x1b[39m")
    assert not stream_snapshot._starts_in_status_gray("  plain prose with no color")


def test_extract_markerless_does_not_start_at_a_status_line() -> None:
    pane = "  \x1b[38;5;246mRan 3 shell commands\x1b[39m\n  more text below it\n\n────────\n❯ \n"
    assert stream_snapshot.extract_message_region(pane) is None


def test_compute_overlap() -> None:
    assert stream_snapshot.compute_overlap(["a", "b", "c"], ["b", "c", "d"]) == 2
    assert stream_snapshot.compute_overlap(["a", "b"], ["a", "b", "c", "d"]) == 2
    assert stream_snapshot.compute_overlap(["a", "b"], ["x", "y"]) == 0


def test_stitch_appends_revealed_tail() -> None:
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["a", "b", "c"]
    state._merge_prose(["b", "c", "d", "e"], has_marker=False)
    assert state.body_lines == ["a", "b", "c", "d", "e"]


def test_stitch_marker_no_overlap_resets_to_new_message() -> None:
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["old", "message"]
    state._merge_prose(["brand", "new"], has_marker=True)
    assert state.body_lines == ["brand", "new"]


def test_stitch_markerless_no_overlap_keeps_body() -> None:
    # A marker-less region with no overlap is lost continuity (or unrelated
    # content); it must NOT reset the accumulated body.
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["old", "message"]
    state._merge_prose(["unrelated", "tail"], has_marker=False)
    assert state.body_lines == ["old", "message"]


def test_stitch_markerless_does_not_start_empty_body() -> None:
    # Without a marker and with nothing to overlap, there is no anchor to start.
    state = stream_snapshot.StreamBufferState()
    state._merge_prose(["some", "tail"], has_marker=False)
    assert state.body_lines == []


def test_stitch_markerless_ignores_stale_shorter_snapshot() -> None:
    # A transient shorter marker-less snapshot must not shrink the body (an
    # alignment that would shorten the accumulated body is rejected).
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["a", "b", "c", "d"]
    state._merge_prose(["a", "b"], has_marker=False)
    assert state.body_lines == ["a", "b", "c", "d"]


def test_stitch_marker_anchored_takes_full_region() -> None:
    # A marker-anchored region is the full current message; it replaces the body.
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["a", "b"]
    state._merge_prose(["a", "b", "c", "d"], has_marker=True)
    assert state.body_lines == ["a", "b", "c", "d"]


def test_stitch_markerless_tolerates_volatile_last_row() -> None:
    # The body's last row is volatile (Claude re-wraps the streaming row). A
    # marker-less region re-includes a changed version of it plus new rows;
    # alignment must drop the volatile row and continue rather than freeze.
    state = stream_snapshot.StreamBufferState()
    state._prose_lines = ["L1", "L2", "L3", "L4", "L5-old"]
    state._merge_prose(["L3", "L4", "L5-new", "L6"], has_marker=False)
    assert state.body_lines == ["L1", "L2", "L3", "L4", "L5-new", "L6"]


def test_table_render_is_monotonic_as_rows_arrive() -> None:
    # Header-only table then full table: the body must only grow (prefix-extend),
    # never re-emit the prose or duplicate the table.
    header_only = stream_snapshot.BlockConversion(
        lines=["Some prose."],
        pending_table=["┌─┬─┐", "│ A │ B │", "├─┼─┤", "└─┴─┘"],
    )
    full = stream_snapshot.BlockConversion(
        lines=["Some prose."],
        pending_table=["┌─┬─┐", "│ A │ B │", "├─┼─┤", "│ 1 │ 2 │", "└─┴─┘"],
    )
    state = stream_snapshot.StreamBufferState()
    # First sighting of the table is deferred.
    state.ingest_block(header_only, has_marker=True)
    assert "| A | B |" not in "\n".join(state.body_lines)
    # Stable across two polls: the header-only table resolves.
    state.ingest_block(header_only, has_marker=True)
    after_header = state.body_lines
    assert "| A | B |" in "\n".join(after_header)
    # The table grew (new signature), so it defers again, then resolves when stable.
    state.ingest_block(full, has_marker=True)
    state.ingest_block(full, has_marker=True)
    after_full = state.body_lines
    # Body grew monotonically: the header-only render is a prefix of the full render.
    assert after_full[: len(after_header)] == after_header
    assert "| 1 | 2 |" in "\n".join(after_full)
    # Prose appears exactly once (no duplication).
    assert "\n".join(after_full).count("Some prose.") == 1


def test_message_that_is_only_a_table_drops_the_prose_of_the_message_before_it() -> None:
    state = stream_snapshot.StreamBufferState()
    state.ingest_block(stream_snapshot.BlockConversion(lines=["Checking first."], pending_table=None), has_marker=True)
    table_only = stream_snapshot.BlockConversion(lines=[], pending_table=["┌─┬─┐", "│ A │ B │", "└─┴─┘"])
    state.ingest_block(table_only, has_marker=True)
    state.ingest_block(table_only, has_marker=True)
    assert state.body_lines == ["| A | B |", "| --- | --- |"]


def test_message_ending_in_a_table_drops_the_table_of_the_message_before_it() -> None:
    state = stream_snapshot.StreamBufferState()
    first = stream_snapshot.BlockConversion(
        lines=["First message.", ""], pending_table=["┌─┬─┐", "│ A │ B │", "└─┴─┘"]
    )
    state.ingest_block(first, has_marker=True)
    state.ingest_block(first, has_marker=True)
    second = stream_snapshot.BlockConversion(
        lines=["Second message.", ""], pending_table=["┌─┬─┐", "│ X │ Y │", "└─┴─┘"]
    )

    state.ingest_block(second, has_marker=True)
    assert state.body_lines == ["Second message.", ""]

    state.ingest_block(second, has_marker=True)
    assert state.body_lines == ["Second message.", "", "| X | Y |", "| --- | --- |"]


def test_markerless_rows_of_a_table_continue_only_a_message_whose_table_is_being_read() -> None:
    """A tool's output whose rows all hold box-drawing characters reads as a marker-less region with no prose."""
    table_rows = stream_snapshot.BlockConversion(lines=[], pending_table=["│ 1 │ 2 │", "└─┴─┘"])
    state = stream_snapshot.StreamBufferState()
    assert not state.ingest_block(table_rows, has_marker=False)

    message = stream_snapshot.BlockConversion(lines=["Editing the table."], pending_table=None)
    state.ingest_block(message, has_marker=True)
    assert not state.ingest_block(table_rows, has_marker=False)
    assert not state.ingest_block(table_rows, has_marker=False)
    assert state.body_lines == ["Editing the table."]

    message_ending_in_a_table = stream_snapshot.BlockConversion(
        lines=["Here it is.", ""], pending_table=["┌─┬─┐", "│ A │ B │"]
    )
    state.ingest_block(message_ending_in_a_table, has_marker=True)
    assert state.ingest_block(table_rows, has_marker=False)


def test_format_buffer_id_line_and_trailing_blank_trim() -> None:
    assert stream_snapshot.format_buffer("id-1", ["line", "", ""]) == "id-1\nline"
    assert stream_snapshot.format_buffer("", []) == ""


def test_full_fixture_reconstructs_markdown() -> None:
    # Two ingests so the (stable) trailing table resolves.
    rendered = _render_full("stream_markdown_demo_full.txt", ingest_count=2)
    assert "**Markdown Demo**" in rendered
    assert "This is **bold** and *italic* text, with a link to [Anthropic](https://anthropic.com)." in rendered
    assert "- First item" in rendered
    assert "1. Step one" in rendered
    assert "> This is a blockquote." in rendered
    assert "Call `foo()` inline." in rendered
    assert "```" in rendered
    assert "def greet(name):" in rendered
    assert "| Name | Type | Value |" in rendered
    assert "| --- | --- | --- |" in rendered
    assert '| beta | str | "hi" |' in rendered


def test_pretable_fixture_streams_only_what_is_visible() -> None:
    rendered = _render_full("stream_markdown_demo_pretable.txt", ingest_count=1)
    assert "**Markdown Demo**" in rendered
    assert "| Name |" not in rendered


def test_table_deferred_until_stable_across_polls() -> None:
    block = stream_snapshot.extract_latest_assistant_block(_read_fixture("stream_markdown_demo_table_building.txt"))
    assert block is not None
    conversion = stream_snapshot.convert_block_to_markdown(block)
    assert conversion.pending_table is not None

    state = stream_snapshot.StreamBufferState()
    state.ingest_block(conversion, has_marker=True)
    first = stream_snapshot.format_buffer("id", state.body_lines)
    # First poll: the (possibly still-growing) table is withheld.
    assert "| Name |" not in first
    assert "Call `foo()` inline." in first

    state.ingest_block(conversion, has_marker=True)
    second = stream_snapshot.format_buffer("id", state.body_lines)
    # Second identical poll: the table is stable and is appended.
    assert "| Name | Type | Value |" in second


def test_streaming_sequence_appends_without_reset() -> None:
    state = stream_snapshot.StreamBufferState()
    for fixture in (
        "stream_markdown_demo_pretable.txt",
        "stream_markdown_demo_table_building.txt",
        "stream_markdown_demo_full.txt",
        "stream_markdown_demo_full.txt",
    ):
        block = stream_snapshot.extract_latest_assistant_block(_read_fixture(fixture))
        assert block is not None
        state.ingest_block(stream_snapshot.convert_block_to_markdown(block), has_marker=True)
    rendered = stream_snapshot.format_buffer("final-id", state.body_lines)
    # The heading from the first snapshot survives all the way through.
    assert rendered.count("**Markdown Demo**") == 1
    assert "| gamma | float | 3.14 |" in rendered


@pytest.mark.parametrize(
    "fixture_name",
    [
        pytest.param("stream_previous_reply_above_sent_message.txt", id="next_message_sent"),
        pytest.param("stream_previous_reply_above_turn_end_line.txt", id="next_message_not_yet_drawn"),
    ],
)
def test_body_is_empty_while_the_last_message_on_the_pane_is_an_earlier_turns(fixture_name: str) -> None:
    """Real captures of the previous turn's reply as the next turn starts and runs a tool."""
    pane = _read_fixture(fixture_name)

    assert stream_snapshot._body_lines_for_pane(pane, stream_snapshot.StreamBufferState()) == []
    assert stream_snapshot._body_lines_for_pane(_in_gray_of_2_1_355(pane), stream_snapshot.StreamBufferState()) == []


def test_body_keeps_the_message_the_running_turn_finished_above_its_tool_calls() -> None:
    """A real capture of a message with a tool call running under it, which no poll saw being written."""
    state = stream_snapshot.StreamBufferState()

    assert stream_snapshot._body_lines_for_pane(_read_fixture("stream_reply_above_running_tool.txt"), state) == [
        "Looking at https://github.com/exampleuser/instagram-dms first."
    ]


def test_tool_call_whose_marker_tmux_wrote_no_color_for_is_not_read_as_a_message() -> None:
    """Real captures of a tool call waiting on a hook under the gray output of the call before it."""
    alone = _read_fixture("stream_pending_tool_marker_under_tool_output.txt")
    under_a_message = _read_fixture("stream_reply_above_pending_tool_marker_under_tool_output.txt")

    assert stream_snapshot.extract_running_turn_message_region(alone) is None
    assert stream_snapshot._body_lines_for_pane(under_a_message, stream_snapshot.StreamBufferState()) == [
        "Checking something."
    ]


@pytest.mark.parametrize(
    "tool_call_rows",
    [
        pytest.param(
            "  \x1b[38;5;246mRan \x1b[1m3\x1b[0m\x1b[38;5;246m shell commands \x1b[39m\n",
            id="finished_tool_group_summary",
        ),
        pytest.param(
            "  \x1b[38;5;248mRan \x1b[1m3 \x1b[0m\x1b[38;5;248mshell commands\x1b[39m\n",
            id="finished_tool_group_summary_2_1_355",
        ),
        # vitest marks a failing file with the glyph Claude draws before a message.
        pytest.param(
            "\x1b[38;5;114m●\x1b[39m \x1b[1mBash\x1b[0m(npx vitest run)\n"
            "\x1b[38;5;246m  ⎿   RUN  v1.6.0 /tmp/project\x1b[39m\n"
            "\x1b[38;5;246m      ❯ src/a.test.ts (2 tests | 1 failed)\x1b[39m\n",
            id="tool_output_row_that_reads_as_a_queued_message",
        ),
    ],
)
def test_message_above_tool_calls_and_the_end_of_its_turn_is_not_the_running_turns(tool_call_rows: str) -> None:
    # A turn that ended on a tool call, then the next turn's message and its own tool call.
    pane = (
        "\x1b[38;5;231m●\x1b[39m Checking the cache.\n"
        "\n"
        f"{tool_call_rows}"
        "\n"
        "\x1b[38;5;246m✻\x1b[39m \x1b[38;5;246mWorked for 4s\x1b[39m\n"
        "\n"
        "\x1b[38;5;239m\x1b[48;5;237m❯ \x1b[38;5;231mAnd the next thing?\x1b[39m\n"
        "\n"
        "  \x1b[38;5;246mRan \x1b[1m1\x1b[0m\x1b[38;5;246m shell command \x1b[39m\n"
        f"{_BLANK_ROW_AND_INPUT_BOX}"
    )
    assert stream_snapshot.extract_running_turn_message_region(pane) is None
    assert stream_snapshot.extract_message_region(pane) is None


def test_body_is_empty_for_a_markerless_region_the_stitched_message_does_not_continue() -> None:
    """A tool's output taller than the pane reads as a marker-less region."""
    state = stream_snapshot.StreamBufferState()
    under_the_conversation = f"\n{_SPINNER_ROW}\n{_BLANK_ROW_AND_INPUT_BOX}"
    message_pane = f"\x1b[38;5;231m●\x1b[39m First row.\n  Second row.\n{under_the_conversation}"
    # A row of an Edit's diff, drawn as in stream_table_with_wrapped_cells.txt.
    diff_row = "     \x1b[2m\x1b[38;5;231m 20 \x1b[0m\x1b[38;5;231m 20\n"
    tool_output_pane = f"{diff_row * 40}{under_the_conversation}"
    scrolled_message_pane = f"  Second row.\n  Third row.\n{under_the_conversation}"

    assert stream_snapshot._body_lines_for_pane(message_pane, state) == ["First row.", "Second row."]
    assert stream_snapshot._body_lines_for_pane(tool_output_pane, state) == []
    assert stream_snapshot._body_lines_for_pane(scrolled_message_pane, state) == [
        "First row.",
        "Second row.",
        "Third row.",
    ]


def test_read_last_complete_assistant_id(tmp_path: Path) -> None:
    transcript = tmp_path / "events.jsonl"
    transcript.write_text(
        '{"type": "user", "uuid": "u1"}\n'
        '{"type": "assistant", "uuid": "a1"}\n'
        '{"type": "assistant", "uuid": "a2"}\n'
        "not json\n",
        encoding="utf-8",
    )
    assert stream_snapshot._read_last_complete_assistant_id(transcript) == "a2"


def test_read_last_complete_assistant_id_missing_file(tmp_path: Path) -> None:
    assert stream_snapshot._read_last_complete_assistant_id(tmp_path / "nope.jsonl") == ""


def test_agent_pane_target_addresses_window_by_name() -> None:
    """The pane is targeted by session id and primary window name (not the literal :0
    index), so capture is correct regardless of the user's base-index or a session rename."""
    assert stream_snapshot._agent_pane_target("$3", "agent") == "$3:agent"
    target = stream_snapshot._agent_pane_target("$3", "primary")
    assert target == "$3:primary"
    assert ":0" not in target
