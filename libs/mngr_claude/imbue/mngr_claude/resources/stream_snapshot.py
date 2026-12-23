#!/usr/bin/env python3
"""Approximate response streaming for Claude agents by watching the tmux pane.

This script runs as a background watcher while the agent's tmux session is
alive. On a configurable interval it captures the agent's tmux pane (with ANSI
escape codes preserved), reverse-maps the terminal-rendered assistant text back
into markdown, and writes the current in-progress assistant message to
``$MNGR_AGENT_STATE_DIR/plugin/claude/stream_buffer``.

Buffer format:
  line 1     -> uuid of the last *complete* assistant message (empty if none)
  lines 2..  -> the in-progress assistant text, reverse-mapped to markdown

The body is strict-append within a single message (snapshots are overlap-stitched
onto what was already accumulated). A snapshot that shows a message's first row
replaces the body with that message. One that shows only a scrolled tail and
overlaps nothing accumulated leaves the body empty for that poll, and what was
accumulated is kept for a later snapshot to continue. When the agent goes idle
(the ``active`` file disappears) the body is emptied and only the id line remains.

Only the running turn's last block is read. Claude keeps finished blocks on screen,
the previous turn's reply included, so until Claude writes something in a turn the
last block on the pane is an earlier turn's, and the body is empty. A block the
turn has finished, with only its tool calls under it, stays in the body with the
rows Claude drew last (see ``_what_follows_block``). ``extract_message_region`` is
narrower, for callers that want a block only while Claude is still writing it.

Standalone: no mngr imports, uses only the Python stdlib, so it runs on remote
hosts where mngr is not installed. The pure reverse-mapping functions are imported
directly by the unit tests.

Usage: stream_snapshot.py <tmux_session_id> [primary_window_name]

``tmux_session_id`` is the tmux session id (``$N``) of the agent's session, not its
name: renaming an agent renames its session, while the id stays fixed for the
session's life, so the watcher keeps tracking the right session across a rename.

``primary_window_name`` is the name of the agent's primary tmux window (config
``tmux.primary_window_name``, default ``agent``). The pane is captured by
targeting that window by name rather than the literal ``:0`` index, so capture
works regardless of the user's tmux ``base-index``.

Requires environment variables:
  MNGR_AGENT_STATE_DIR                  - the agent's state directory
  MNGR_CLAUDE_STREAM_SNAPSHOT_INTERVAL  - poll interval in seconds (float, > 0)

Optional environment variables:
  MNGR_AGENT_ID                         - keys the pidfile (falls back to the session id)
"""

from __future__ import annotations

import enum
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

# The glyphs Claude prints at the start of every assistant text block and
# tool-call block.
_MARKERS: frozenset[str] = frozenset("\u25cf\u23fa")


def _find_marker(line: str) -> int:
    """The index of the first marker glyph in ``line``, or -1 if it holds none."""
    for index, character in enumerate(line):
        if character in _MARKERS:
            return index
    return -1


# Box-drawing characters Claude uses to render markdown tables.
_BOX_DRAWING_CHARS: frozenset[str] = frozenset("─│┌┐└┘├┤┬┴┼")

# The dim left-bar glyph Claude renders before blockquote lines (U+258E).
_BLOCKQUOTE_BAR: str = "▎"

# The connector glyph Claude prints on the first line of a tool call's rendered
# output (e.g. "  ⎿  $ cd ..."). It is U+23BF, distinct from the box-drawing
# characters used in markdown tables, and never appears in assistant prose, so its
# presence reliably marks the start of a tool-call block (the end of the message).
_TOOL_OUTPUT_CONNECTOR: str = "⎿"

# The glyph Claude draws before a message the user sent (and before the text of its input box).
_USER_MESSAGE_GLYPH: str = "❯"

# How many columns Claude indents every row of a block after its marker row.
_BLOCK_INDENT_WIDTH: int = 2

# 256-color foreground code Claude uses for inline code spans.
_INLINE_CODE_COLOR: int = 153

# Foregrounds (as _foreground_of gives them) Claude draws its own status lines in (see
# _starts_in_status_gray): 256-color 246 through Claude Code 2.1.331, and 248 in 2.1.355.
_STATUS_GRAY_FOREGROUNDS: frozenset[int] = frozenset({1000 + 246, 1000 + 248})

# When stitching a marker-less (scrolled) region onto the accumulated body, the
# body's last few rows are volatile because Claude re-wraps the currently-streaming
# row. Tolerate dropping up to this many trailing body rows when searching for the
# alignment between the body and the new region.
_MAX_VOLATILE_TAIL_LINES: int = 5

# Basic-color SGR foreground code Claude draws a link in (bright blue).
_LINK_COLOR: int = 94

# Basic-color SGR foreground codes that indicate syntax-highlighted code-block
# content. The link color is not one of them.
_CODE_COLOR_CODES: frozenset[int] = frozenset({31, 32, 33, 34, 35, 36, 91, 92, 93, 95, 96})

# Regex matching a CSI escape sequence (e.g. "\x1b[1m", "\x1b[38;5;231m").
_CSI_RE = re.compile(r"\x1b\[([0-9;]*)([A-Za-z])")

# Regex matching any ANSI escape sequence (CSI or OSC) for plain stripping.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# The rule Claude draws above and below its input box, in the first column: one inside a reply
# or a tool's output is indented.
_INPUT_BOX_RULE_RE = re.compile(r"^─{8,}\s*$")

# Claude's working indicator: a glyph, then a verb ending in an ellipsis, then what it is doing
# ("✻ Musing… (7s · ↓ 204 tokens)"). The verbs are configurable and may be several words.
_SPINNER_RE = re.compile(r"^\S [^(]*…")
# The same with its glyph blinked off, which leaves the verb indented.
_SPINNER_WITHOUT_GLYPH_RE = re.compile(r"^\s+[^\W\d_][^(…]*…")


# ANSI tokenization helpers


def strip_ansi(text: str) -> str:
    """Remove all ANSI escape sequences (CSI and OSC) from a string."""
    return _ANSI_RE.sub("", text)


def _iter_sgr_params(text: str) -> list[int]:
    """Return all SGR numeric parameters appearing in CSI 'm' sequences in order."""
    params: list[int] = []
    for match in _CSI_RE.finditer(text):
        if match.group(2) != "m":
            continue
        raw_params = match.group(1)
        for part in raw_params.split(";"):
            if part == "":
                params.append(0)
            else:
                params.append(int(part))
    return params


def _has_code_color(text: str) -> bool:
    """True if the line draws a character in a basic color used for code syntax highlighting.

    An escape for such a color that colors nothing does not count: a row under a highlighted one
    starts with the escapes for the color that one ended in and the one that ends it.
    """
    return any(
        foreground in _CODE_COLOR_CODES
        for character, foreground in _iter_visible_characters(text)
        if not character.isspace()
    )


# Assistant-marker detection


def _foreground_of(params: list[int]) -> int | None:
    """The foreground a flattened list of SGR codes leaves set.

    None is the terminal default, 30-37 and 90-97 a basic color, 1000 + N the
    256-color N, and -1 a truecolor.
    """
    foreground: int | None = None
    index = 0
    while index < len(params):
        code = params[index]
        if code == 0 or code == 39:
            foreground = None
        elif code in (38, 48, 58) and index + 2 < len(params) and params[index + 1] == 5:
            # Background (48) and underline (58) colors take the same operands as a foreground.
            if code == 38:
                foreground = 1000 + params[index + 2]
            index += 2
        elif code in (38, 48, 58) and index + 4 < len(params) and params[index + 1] == 2:
            if code == 38:
                foreground = -1
            index += 4
        elif 30 <= code <= 37 or 90 <= code <= 97:
            foreground = code
        else:
            # Other SGR codes (bold, italic, background, etc.) do not change fg.
            pass
        index += 1
    return foreground


def _is_achromatic_marker_color(params: list[int]) -> bool:
    """Decide whether an SGR foreground state denotes the default text color.

    Assistant text markers are rendered in the theme's default text color (white
    in a dark terminal, black in a light one). Tool-call markers are chromatic
    (e.g. green 114) and status markers are mid-gray (e.g. 248). We therefore
    accept only "default", pure white, and pure black foregrounds and reject
    everything else.

    ``params`` is the flattened list of SGR codes active up to and including the
    marker glyph.
    """
    return _is_text_color(_foreground_of(params))


def _is_text_color(foreground: int | None) -> bool:
    """True if ``foreground`` (as ``_foreground_of`` gives it) is the default, pure white, or pure black."""
    if foreground is None:
        return True
    # Basic white / black (normal and bright).
    if foreground in (30, 37, 90, 97):
        return True
    # 256-color: 1000 + N. White corner (231, 255, 15, 7), black corner (16, 0, 8).
    if foreground >= 1000:
        color_256 = foreground - 1000
        return color_256 in (0, 7, 8, 15, 16, 231, 255)
    return False


def _is_block_content_color(foreground: int | None) -> bool:
    """True if ``foreground`` (as ``_foreground_of`` gives it) is a color Claude draws a block's own rows in.

    Those are the text color, the colors of highlighted code, and the colors of a link and of inline code.
    """
    return (
        _is_text_color(foreground)
        or foreground in _CODE_COLOR_CODES
        or foreground in (_LINK_COLOR, 1000 + _INLINE_CODE_COLOR)
    )


def _marker_prefix_is_assistant(line: str) -> bool:
    """True if ``line`` begins (after ANSI) with an assistant-text marker glyph.

    An assistant block's marker sits in the first column. The same glyph indented
    is something else in the default color, such as the "● main" row of the
    background-agents list under the input box.
    """
    marker_index = _find_marker(line)
    if marker_index == -1:
        return False
    prefix = line[:marker_index]
    if strip_ansi(prefix) != "":
        return False
    return _is_achromatic_marker_color(_iter_sgr_params(prefix))


def _line_is_any_marker(line: str) -> bool:
    """True if the line's first visible character is the marker glyph (any color)."""
    marker_index = _find_marker(line)
    if marker_index == -1:
        return False
    return strip_ansi(line[:marker_index]).strip() == ""


def _iter_visible_characters(line: str) -> Iterator[tuple[str, int | None]]:
    """Each character of ``line`` that ``strip_ansi`` keeps, with its foreground (as ``_foreground_of`` gives it)."""
    params: list[int] = []
    foreground: int | None = None
    index = 0
    while index < len(line):
        match = _ANSI_RE.match(line, index)
        if match is not None:
            params.extend(_iter_sgr_params(match.group(0)))
            foreground = _foreground_of(params)
            index = match.end()
            continue
        yield line[index], foreground
        index += 1


def _starts_in_status_gray(line: str) -> bool:
    """True if a leading blank or the first glyph of the line is in Claude's status gray.

    Claude draws its own status lines in mid-gray: a finished tool group's summary
    ("Ran 3 shell commands"), a tool call's output, and a tool marker blinked off,
    which leaves a gray blank cell where the marker sits. Assistant prose never
    starts in it (code comments are colored, quote bars dim).
    """
    for character, foreground in _iter_visible_characters(line):
        if foreground in _STATUS_GRAY_FOREGROUNDS:
            return True
        if not character.isspace():
            return False
    return False


def _foreground_of_visible_character(line: str, character_index: int) -> int | None:
    """The foreground (as ``_foreground_of`` gives it) of the ``character_index``-th visible character of ``line``."""
    for index, (_, foreground) in enumerate(_iter_visible_characters(line)):
        if index == character_index:
            return foreground
    return None


def _indent_width(visible_line: str) -> int:
    return len(visible_line) - len(visible_line.lstrip())


def _is_spinner_line(line: str) -> bool:
    """True for Claude's working indicator, the line that shows what it is doing and for how long.

    With its glyph blinked off it is indented like a row of the block above it, and only its color
    tells it from a row of the block that holds an ellipsis: Claude draws none of the spinner's row
    in a color it draws a block's rows in (see ``_is_block_content_color``).
    """
    visible = strip_ansi(line)
    if _line_is_any_marker(line) or visible.startswith(_USER_MESSAGE_GLYPH):
        return False
    indent_width = _indent_width(visible)
    if _foreground_of_visible_character(line, indent_width) in _STATUS_GRAY_FOREGROUNDS:
        return False
    if _SPINNER_RE.match(visible) is not None:
        return True
    if _SPINNER_WITHOUT_GLYPH_RE.match(visible) is None:
        return False
    return not any(
        _is_block_content_color(foreground)
        for character, foreground in _iter_visible_characters(line)
        if not character.isspace()
    )


def _is_queued_message_line(line: str) -> bool:
    """True for the first row of a message waiting in Claude's queue, which it draws under the conversation.

    A message the user sent is drawn in the first column with its text in white. One still waiting
    is indented (Claude Code 2.1.227) or keeps its text in the status gray (2.1.323).
    """
    visible = strip_ansi(line)
    indent_width = _indent_width(visible)
    message_prefix = _USER_MESSAGE_GLYPH + " "
    if not visible.startswith(message_prefix, indent_width):
        return False
    if indent_width > 0:
        return True
    return _foreground_of_visible_character(line, len(message_prefix)) in _STATUS_GRAY_FOREGROUNDS


class _WhatFollowsBlock(enum.Enum):
    """What Claude drew between a block and the input box."""

    # Nothing of the conversation: Claude is still writing the block.
    NOTHING = "NOTHING"
    # Tool calls of the turn the block belongs to, which is still running.
    TOOL_CALLS_OF_ITS_TURN = "TOOL_CALLS_OF_ITS_TURN"
    # The end of its turn, or a message the user sent: the block is an earlier turn's.
    A_LATER_TURN = "A_LATER_TURN"


def _is_turn_boundary_line(line: str) -> bool:
    """True for a row Claude draws between turns: the line that ends a turn, or a message the user sent.

    Both start in the first column. The line that ends a turn ("✻ Worked for 3s") is in the status
    gray from its glyph on, where a tool call's marker is a marker glyph and its summary is indented.
    """
    visible = strip_ansi(line)
    if _indent_width(visible) > 0 or _line_is_any_marker(line):
        return False
    if visible.startswith(_USER_MESSAGE_GLYPH + " "):
        return not _is_queued_message_line(line)
    return _starts_in_status_gray(line)


def _what_follows_block(lines: list[str], start_index: int) -> _WhatFollowsBlock:
    """What Claude drew of the conversation at or below ``lines[start_index]``, the row that ended a block.

    The block Claude is writing is the last thing in the conversation: between it and the input box
    there is at most the spinner, a queued message, and notices right-aligned in the status gray.
    Any other row there is a later tool call, the line that ends a turn, or a message, all of which
    Claude draws only once the block above is finished.

    A row indented like the block's own is none of those: it is more of the block, under a run of
    blank rows that ended its region (a code block with two blank lines).

    Claude draws the spinner and a queued message last, so no row under one is a tool call. A row
    of a tool's output can read as either, so only the input box ends the search for the rows
    Claude draws between turns.
    """
    is_followed_by_tool_calls = False
    is_under_spinner_or_queued_message = False
    for line in lines[start_index:]:
        visible = strip_ansi(line)
        if visible.strip() == "":
            continue
        if _INPUT_BOX_RULE_RE.match(visible):
            break
        if _is_turn_boundary_line(line):
            return _WhatFollowsBlock.A_LATER_TURN
        if is_under_spinner_or_queued_message:
            continue
        if _is_spinner_line(line) or _is_queued_message_line(line):
            is_under_spinner_or_queued_message = True
            continue
        is_notice = _indent_width(visible) > _BLOCK_INDENT_WIDTH and _starts_in_status_gray(line)
        if not (is_notice or _is_block_continuation_line(line)):
            is_followed_by_tool_calls = True
    if is_followed_by_tool_calls:
        return _WhatFollowsBlock.TOOL_CALLS_OF_ITS_TURN
    return _WhatFollowsBlock.NOTHING


# Row styles


def _style_after(row: str, style: tuple[str, str, tuple[str, ...]]) -> tuple[str, str, tuple[str, ...]]:
    """The style in force after ``row``, given the one in force before it.

    A style is the escapes that set it: the foreground's, the background's, and the others since
    the last reset (bold, dim, italic and the like, and the ones that end them).
    """
    foreground, background, others = style
    codes = _iter_sgr_params(row)
    index = 0
    while index < len(codes):
        code = codes[index]
        # An extended color takes operands: "38;5;N" or "38;2;R;G;B".
        width = 1
        if code in (38, 48, 58) and index + 1 < len(codes):
            width = 3 if codes[index + 1] == 5 else 5
        escape = "\x1b[" + ";".join(str(operand) for operand in codes[index : index + width]) + "m"
        if code == 0:
            foreground, background, others = "", "", ()
        elif code == 38 or 30 <= code <= 37 or 90 <= code <= 97:
            foreground = escape
        elif code == 39:
            foreground = ""
        elif code == 48 or 40 <= code <= 47 or 100 <= code <= 107:
            background = escape
        elif code == 49:
            background = ""
        else:
            others = (*others, escape)
        index += width
    return foreground, background, others


def _rows_in_their_own_style(pane_text: str) -> list[str]:
    """The rows of a captured pane, each starting with the escapes for the style its first cell is drawn in.

    tmux writes an escape only where a cell's style differs from the cell before it, and the cell
    before a row's first is the last of the row above. A row that starts in the color the row
    above ended in therefore carries no escape for it: a tool call's gray marker under a row of
    gray tool output is captured as a bare glyph, which read alone is an assistant marker.
    """
    rows: list[str] = []
    style: tuple[str, str, tuple[str, ...]] = ("", "", ())
    for row in pane_text.split("\n"):
        foreground, background, others = style
        rows.append(f"{foreground}{background}{''.join(others)}{row}")
        style = _style_after(row, style)
    return rows


# Block extraction


def _deindent_continuation(line: str) -> str:
    """Strip the two-space block indent from a continuation line, preserving ANSI.

    Leading ANSI escapes and the first two literal spaces (Claude's block indent)
    are consumed; any further spaces (real nested indentation) and the rest of the
    line are kept verbatim.
    """
    result: list[str] = []
    index = 0
    spaces_removed = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char == "\x1b":
            match = _CSI_RE.match(line, index)
            if match is None:
                match = re.match(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", line[index:])
                if match is not None:
                    result.append(match.group(0))
                    index += match.end()
                    continue
            if match is not None:
                result.append(match.group(0))
                index = match.end()
                continue
            result.append(char)
            index += 1
        elif char == " " and spaces_removed < _BLOCK_INDENT_WIDTH:
            spaces_removed += 1
            index += 1
        else:
            result.append(line[index:])
            break
    return "".join(result)


def _strip_marker_prefix(line: str) -> str:
    """Return the content after the assistant marker glyph and its single space."""
    marker_index = _find_marker(line)
    rest = line[marker_index + 1 :]
    # Drop leading ANSI and a single separating space.
    index = 0
    space_removed = False
    result: list[str] = []
    while index < len(rest):
        char = rest[index]
        if char == "\x1b":
            match = _CSI_RE.match(rest, index)
            if match is not None:
                result.append(match.group(0))
                index = match.end()
                continue
            result.append(char)
            index += 1
        elif char == " " and not space_removed:
            space_removed = True
            index += 1
        else:
            result.append(rest[index:])
            break
    return "".join(result)


def _is_block_continuation_line(line: str) -> bool:
    """True if a non-blank ``line`` under a block is another row of it, False if it is something Claude drew after it.

    A block's rows are indented by two columns. What follows a block is one of:

    - a line that is not indented (the next tool call's marker, the line that ends a
      turn, the next message, the spinner, the input-box border), or
    - a ``⎿`` tool-output connector, or
    - a line drawn in the status gray (see ``_starts_in_status_gray``): the
      summary a finished tool group collapses into ("Ran 3 shell commands"),
      which sits under the message with no marker of its own, or a tool marker
      blinked off, or
    - the spinner with its glyph blinked off (see ``_is_spinner_line``).

    A marker glyph that is indented is text the block wrote, such as a row
    "● api is running": a tool call's marker sits in the first column.

    A tool marker blinked off in a capture without colors ("  Running 1 shell
    command…") reads as a row of the block. The connector that draws under it
    shows the block is finished, and leaves that row in it.
    """
    stripped = strip_ansi(line)
    if not stripped.startswith(" " * _BLOCK_INDENT_WIDTH):
        return False
    if stripped.strip().startswith(_TOOL_OUTPUT_CONNECTOR):
        return False
    return not (_starts_in_status_gray(line) or _is_spinner_line(line))


def _collect_region_lines(lines: list[str], start_index: int, strip_first_marker: bool) -> tuple[list[str], int]:
    """Collect the de-indented rows of the block starting at ``start_index``, and the index of the row that ended it.

    The block ends at the first row that is not one of its own (see
    ``_is_block_continuation_line``), or at a run of two or more consecutive blank
    lines (the TUI pads the viewport with blank rows below the message before the
    footer; the message itself only ever uses single blank lines between
    paragraphs). The index returned is ``len(lines)`` when it runs to the end of the pane.

    ``strip_first_marker`` controls whether the first line is treated as a marker
    line (strip the ``●`` prefix) or a plain continuation line (de-indent).
    """
    if strip_first_marker:
        first = _strip_marker_prefix(lines[start_index])
    else:
        first = _deindent_continuation(lines[start_index])
    region: list[str] = [first]
    consecutive_blanks = 0
    end_index = len(lines)
    for index in range(start_index + 1, len(lines)):
        line = lines[index]
        is_blank = strip_ansi(line).strip() == ""
        consecutive_blanks = consecutive_blanks + 1 if is_blank else 0
        is_end_of_block = consecutive_blanks >= 2 if is_blank else not _is_block_continuation_line(line)
        if is_end_of_block:
            end_index = index
            break
        region.append("" if is_blank else _deindent_continuation(line))

    while region and region[-1] == "":
        region.pop()
    return region, end_index


def _extract_last_message_region(pane_text: str) -> tuple[list[str], bool, _WhatFollowsBlock] | None:
    """The last assistant message on a captured pane, whether its first row is visible, and what follows it.

    None if the pane shows no assistant message. When the message's ``●`` marker has scrolled off
    the top (a long message), the topmost two-space-indented content region is its visible tail.

    Claude's TUI redraws within the viewport rather than scrolling content into
    tmux's scrollback, so scrolled-off lines cannot be recovered by capturing
    more scrollback -- the marker-less continuation path is what allows streaming
    to continue past the point where the marker scrolls off.
    """
    lines = _rows_in_their_own_style(pane_text)

    # Prefer the marker-anchored region: find the last assistant marker line.
    for index in range(len(lines) - 1, -1, -1):
        if _line_is_any_marker(lines[index]) and _marker_prefix_is_assistant(lines[index]):
            region, end_index = _collect_region_lines(lines, index, strip_first_marker=True)
            return region, True, _what_follows_block(lines, end_index)

    # No marker visible: take the topmost two-space-indented content region (the
    # scrolled message tail). Stop scanning at any marker or status line -- content
    # below a (tool-call) marker is not assistant prose.
    for index, line in enumerate(lines):
        stripped = strip_ansi(line)
        if stripped.strip() == "":
            continue
        if _line_is_any_marker(line) or _starts_in_status_gray(line):
            break
        if stripped.startswith(" " * _BLOCK_INDENT_WIDTH):
            region, end_index = _collect_region_lines(lines, index, strip_first_marker=False)
            return (region, False, _what_follows_block(lines, end_index)) if region else None
        break
    return None


def extract_message_region(pane_text: str) -> tuple[list[str], bool] | None:
    """Extract the assistant message Claude is writing from a captured pane.

    Returns ``(de_indented_lines, has_marker)``, or None if Claude is not writing a
    message: the pane shows none, or the last one it shows is finished (see
    ``_what_follows_block``). ``has_marker`` is True when the region is anchored at the
    assistant ``●`` marker (the message start is visible); False when only the
    message tail is visible (a long message has scrolled the marker off the top),
    in which case the region is returned for overlap-stitching against the
    accumulated body.
    """
    result = _extract_last_message_region(pane_text)
    if result is None or result[2] != _WhatFollowsBlock.NOTHING:
        return None
    return result[0], result[1]


def extract_running_turn_message_region(pane_text: str) -> tuple[list[str], bool] | None:
    """Extract the last assistant message of the turn that is running from a captured pane.

    As ``extract_message_region``, and also a message the turn has finished and is running tool
    calls under, so that a reader of deltas gets the rows Claude drew just before the first of
    them. None for a message of an earlier turn.
    """
    result = _extract_last_message_region(pane_text)
    if result is None or result[2] == _WhatFollowsBlock.A_LATER_TURN:
        return None
    return result[0], result[1]


def extract_latest_assistant_block(pane_text: str) -> list[str] | None:
    """Return the marker-anchored assistant block Claude is writing, or None if there is none.

    Thin wrapper over :func:`extract_message_region` that yields only the
    marker-anchored block (used by tests and callers that require the message
    start to be present): None when Claude is writing no message, or when only
    the message's tail is visible.
    """
    result = extract_message_region(pane_text)
    if result is None or not result[1]:
        return None
    return result[0]


# Inline markdown reconstruction


class _InlineState:
    """Mutable emphasis/link state carried across the lines of a block.

    Uses class-level defaults (all immutable) rather than __init__; each instance
    shadows them on first assignment, so instances stay independent.
    """

    is_bold: bool = False
    is_italic: bool = False
    is_code: bool = False
    link_url: str | None = None


def _apply_sgr_to_state(params: list[int], state: _InlineState) -> None:
    """Update emphasis state from a list of SGR parameters."""
    index = 0
    while index < len(params):
        code = params[index]
        if code == 0:
            state.is_bold = False
            state.is_italic = False
            state.is_code = False
        elif code == 1:
            state.is_bold = True
        elif code == 3:
            state.is_italic = True
        elif code == 22:
            state.is_bold = False
        elif code == 23:
            state.is_italic = False
        elif code == 39:
            state.is_code = False
        elif code == 38 and index + 2 < len(params) and params[index + 1] == 5:
            state.is_code = params[index + 2] == _INLINE_CODE_COLOR
            index += 2
        else:
            # Other SGR codes do not affect emphasis/link state.
            pass
        index += 1


def _wrap_run(text: str, is_bold: bool, is_italic: bool, is_code: bool, link_url: str | None) -> str:
    """Wrap a single styled run of text in the appropriate markdown markers."""
    if text == "":
        return ""
    if link_url is not None:
        # Claude draws a bare URL as a link to itself.
        return text if text == link_url else f"[{text}]({link_url})"
    # Whitespace-only runs are emitted verbatim so we never produce "** **".
    if text.strip() == "":
        return text
    prefix = ""
    suffix = ""
    if is_code:
        # Inline code wins: emphasis markers inside code are not meaningful.
        return f"`{text}`"
    if is_bold:
        prefix += "**"
        suffix = "**" + suffix
    if is_italic:
        prefix += "*"
        suffix = "*" + suffix
    return f"{prefix}{text}{suffix}"


def render_inline_line(line: str, state: _InlineState) -> str:
    """Reverse-map one ANSI line into markdown, threading emphasis state.

    Text is grouped into styled runs (a run ends whenever an SGR or OSC link
    sequence changes the active style) and each run is wrapped independently, so
    no empty or unbalanced markers are ever produced. Emphasis/link state carries
    across lines via ``state``.
    """
    out: list[str] = []
    run: list[str] = []

    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char == "\x1b":
            osc = re.match(r"\x1b\]8;([^;]*);([^\x07\x1b]*)(?:\x07|\x1b\\)", line[index:])
            if osc is not None:
                out.append(_flush_run(run, state))
                url = osc.group(2)
                state.link_url = None if url == "" else url
                index += osc.end()
                continue
            csi = _CSI_RE.match(line, index)
            if csi is not None:
                if csi.group(2) == "m":
                    out.append(_flush_run(run, state))
                    params: list[int] = [0 if part == "" else int(part) for part in csi.group(1).split(";")]
                    _apply_sgr_to_state(params, state)
                index = csi.end()
                continue
            index += 1
            continue
        run.append(char)
        index += 1

    out.append(_flush_run(run, state))
    return "".join(out)


def _flush_run(run: list[str], state: "_InlineState") -> str:
    """Render the accumulated run with the current style, clearing ``run`` in place."""
    if not run:
        return ""
    rendered = _wrap_run("".join(run), state.is_bold, state.is_italic, state.is_code, state.link_url)
    run.clear()
    return rendered


# Table reconstruction


def _is_table_line(deindented: str) -> bool:
    """True if a de-indented line is part of a box-drawing table."""
    stripped = strip_ansi(deindented)
    return any(char in _BOX_DRAWING_CHARS for char in stripped)


def convert_table(table_lines: list[str]) -> list[str]:
    """Convert box-drawing table lines into GitHub-flavored markdown rows.

    Claude draws a border line between every two rows, so the content lines between
    two borders are one row whose cells wrapped, and are joined cell by cell. The
    border lines are dropped; the first row becomes the header and a ``| --- |``
    separator is inserted after it. Returns the original lines as-is if no pipe
    rows are found (not actually a table).
    """
    rows: list[list[str]] = []
    is_continuing_row = False
    for line in table_lines:
        stripped = strip_ansi(line)
        if "│" not in stripped:
            is_continuing_row = False
            continue
        cells = [cell.strip() for cell in stripped.split("│")]
        # split on the vertical bar yields empty leading/trailing cells.
        cells = [cell for cell in cells[1:-1]] if len(cells) >= 2 else cells
        if is_continuing_row:
            rows[-1] = _join_wrapped_cells(rows[-1], cells)
        else:
            rows.append(cells)
        is_continuing_row = True

    if not rows:
        return [strip_ansi(line) for line in table_lines]

    column_count = max(len(row) for row in rows)
    out: list[str] = []
    header = rows[0]
    out.append("| " + " | ".join(_pad_row(header, column_count)) + " |")
    out.append("| " + " | ".join(["---"] * column_count) + " |")
    for row in rows[1:]:
        out.append("| " + " | ".join(_pad_row(row, column_count)) + " |")
    return out


def _pad_row(row: list[str], column_count: int) -> list[str]:
    return row + [""] * (column_count - len(row))


def _join_wrapped_cells(cells: list[str], continuation_cells: list[str]) -> list[str]:
    """Append each cell of a row's next content line to the cell above it."""
    column_count = max(len(cells), len(continuation_cells))
    upper_cells = _pad_row(cells, column_count)
    lower_cells = _pad_row(continuation_cells, column_count)
    return [
        " ".join(part for part in (upper_cells[column_idx], lower_cells[column_idx]) if part != "")
        for column_idx in range(column_count)
    ]


# Block -> markdown (with a deferred trailing table region)


class BlockConversion:
    """Result of converting an assistant block to markdown.

    ``lines`` are the resolved markdown lines. ``pending_table`` holds the raw
    de-indented lines of a trailing box-drawing region whose completeness is not
    yet known; it is None when there is no such trailing region.
    """

    def __init__(self, lines: list[str], pending_table: list[str] | None) -> None:
        self.lines = lines
        self.pending_table = pending_table


def convert_block_to_markdown(block_lines: list[str]) -> BlockConversion:
    """Reverse-map an assistant block to markdown, deferring a trailing table.

    A box-drawing region that is the trailing content of the block is returned as
    ``pending_table`` rather than included in ``lines`` (its completeness can only
    be judged by the caller across polls). A box-drawing region with content after
    it is resolved inline, since something following it proves it is complete.
    """
    # Identify a trailing run of table lines (ignoring trailing blanks).
    last_content_index = -1
    for index in range(len(block_lines) - 1, -1, -1):
        if block_lines[index] != "":
            last_content_index = index
            break

    trailing_table_start: int | None = None
    if last_content_index >= 0 and _is_table_line(block_lines[last_content_index]):
        # Walk back over the contiguous run of table and interleaved blank lines.
        cursor = last_content_index
        while cursor - 1 >= 0 and (_is_table_line(block_lines[cursor - 1]) or block_lines[cursor - 1] == ""):
            cursor -= 1
        # Advance past any leading blanks so the run begins at the first table line.
        while cursor < len(block_lines) and not _is_table_line(block_lines[cursor]):
            cursor += 1
        trailing_table_start = cursor

    body_end = trailing_table_start if trailing_table_start is not None else len(block_lines)
    resolved = _convert_body_lines(block_lines[:body_end])

    pending_table: list[str] | None = None
    if trailing_table_start is not None:
        pending_table = [line for line in block_lines[trailing_table_start:] if line != ""]

    return BlockConversion(lines=resolved, pending_table=pending_table)


def _convert_body_lines(block_lines: list[str]) -> list[str]:
    """Convert the non-trailing-table portion of a block into markdown lines.

    Each prose line is rendered with a fresh emphasis state (no state carried
    across lines). This is essential for streaming stability: a finalized line's
    markdown must depend only on its own ANSI, so it does not flip (e.g.
    plain->bold) between polls as a neighbouring line's emphasis streams in. Each
    row of a region starts with the escapes for the style it is drawn in (see
    ``_rows_in_their_own_style``), so per-line rendering reproduces the same emphasis.
    """
    out: list[str] = []
    index = 0
    length = len(block_lines)
    while index < length:
        line = block_lines[index]
        stripped = strip_ansi(line)

        if stripped.strip() == "":
            out.append("")
            index += 1
            continue

        # A non-trailing box-drawing region is complete; convert it inline.
        if _is_table_line(line):
            table_run: list[str] = []
            while index < length and (_is_table_line(block_lines[index]) or block_lines[index] == ""):
                if block_lines[index] != "":
                    table_run.append(block_lines[index])
                index += 1
            out.extend(convert_table(table_run))
            continue

        # A run of syntax-highlighted lines becomes a fenced code block.
        if _has_code_color(line):
            code_run: list[str] = []
            while index < length and _has_code_color(block_lines[index]):
                code_run.append(strip_ansi(block_lines[index]).rstrip())
                index += 1
            out.append("```")
            out.extend(code_run)
            out.append("```")
            continue

        # Blockquote: a dim left-bar glyph followed by the quoted text.
        bar_index = stripped.find(_BLOCKQUOTE_BAR)
        if bar_index != -1 and stripped[:bar_index].strip() == "":
            quote_text = stripped[bar_index + len(_BLOCKQUOTE_BAR) :].strip()
            out.append(f"> {quote_text}")
            index += 1
            continue

        out.append(render_inline_line(line, _InlineState()).rstrip())
        index += 1

    return out


# Stitching state


def compute_overlap(existing: list[str], incoming: list[str]) -> int:
    """Return the length of the longest suffix of ``existing`` equal to a prefix of ``incoming``."""
    max_overlap = min(len(existing), len(incoming))
    for overlap in range(max_overlap, 0, -1):
        if existing[-overlap:] == incoming[:overlap]:
            return overlap
    return 0


class StreamBufferState:
    """Accumulates the strict-append buffer body across successive snapshots.

    The prose body (``_prose_lines``) grows monotonically via overlap-stitching.
    A trailing table is tracked separately (``_resolved_table_lines``) so that as
    it streams in row-by-row the rendered body stays append-only: the table is
    deferred until its raw form is stable across two polls, then re-rendered. Each
    successive render is a superset (prefix-extension) of the previous one, so the
    combined body never shrinks and downstream consumers only ever see appends.
    """

    def __init__(self) -> None:
        self._prose_lines: list[str] = []
        self._pending_table_signature: list[str] | None = None
        self._resolved_table_lines: list[str] = []

    @property
    def body_lines(self) -> list[str]:
        """The full rendered body: prose followed by the resolved table (if any)."""
        return self._prose_lines + self._resolved_table_lines

    def reset(self) -> None:
        self._prose_lines = []
        self._pending_table_signature = None
        self._resolved_table_lines = []

    def ingest_block(self, conversion: BlockConversion, has_marker: bool) -> bool:
        """Merge a converted block into the body, handling table deferral and resets.

        ``has_marker`` is True when the captured region was anchored at the
        assistant ``●`` marker (the start of the message is visible), and False
        when it is a marker-less continuation (the message has scrolled the marker
        off the top, so only its tail is visible). A marker-less region is aligned
        onto the accumulated body by overlap (tolerating a few re-wrapped volatile
        trailing rows) and replaces the body from the alignment point; it never
        resets or shrinks the body, nor starts one from nothing, because without
        the marker we cannot be sure unrelated content is a new message.

        A marker-anchored region with other prose than the body's is another
        message, so the table rendered under the body is dropped with the prose:
        the prose above a message's trailing table does not change while the
        table streams.

        Returns False when a marker-less region had no place in the body, which is
        then left as it was and is not known to be what the region shows: the
        region may be a tool's output that fills the pane, under a message that
        has finished.
        """
        prose = list(conversion.lines)
        is_another_message = has_marker and prose != self._prose_lines
        if not self._merge_prose(prose, has_marker):
            return False
        if is_another_message:
            self._pending_table_signature = None
            self._resolved_table_lines = []

        # The table is kept out of the prose body until its raw form is stable
        # across two polls, then rendered. Keeping the last render while it is
        # still changing avoids the table flickering out of the buffer.
        if conversion.pending_table is None:
            self._pending_table_signature = None
            self._resolved_table_lines = []
        elif conversion.pending_table == self._pending_table_signature:
            self._resolved_table_lines = convert_table(conversion.pending_table)
        else:
            self._pending_table_signature = list(conversion.pending_table)
        return True

    def _merge_prose(self, incoming: list[str], has_marker: bool) -> bool:
        """Merge a region's prose into the body; False if a marker-less region had no place in it."""
        # A marker-anchored region starts at the message's first line, so it IS
        # the full current message: take it directly, even when it has no prose
        # (a message that is only a table). (Claude's TUI re-wraps only
        # the last, still-streaming row, so earlier rows are stable; the rendered
        # message therefore grows monotonically and the consumer holds back the
        # volatile last line.)
        if has_marker:
            self._prose_lines = list(incoming)
            return True
        if not incoming:
            # Only rows of a table are visible. They continue a message whose trailing
            # table an earlier snapshot showed under its prose or its marker.
            return self._pending_table_signature is not None
        # Marker-less region: only the scrolled tail is visible. Align it onto the
        # accumulated body and replace from the alignment point. The body's last
        # few rows are volatile (the currently-streaming row re-wraps), so a strict
        # suffix==prefix overlap can fail; tolerate dropping a few volatile trailing
        # body rows when searching for the alignment (smallest drop first).
        if not self._prose_lines:
            # No anchor to start a marker-less region from.
            return False
        for drop in range(0, _MAX_VOLATILE_TAIL_LINES + 1):
            kept = self._prose_lines[: len(self._prose_lines) - drop]
            if not kept:
                break
            overlap = compute_overlap(kept, incoming)
            if overlap == 0:
                continue
            candidate = kept[: len(kept) - overlap] + list(incoming)
            # Only accept an alignment that continues the message forward; a
            # candidate shorter than the current body is a stale/partial snapshot
            # mis-aligning, so keep what we have rather than dropping content.
            if len(candidate) >= len(self._prose_lines):
                self._prose_lines = candidate
            return True
        # No alignment found: lost continuity (scrolled too fast) or unrelated
        # content. Keep the accumulated body rather than dropping or replacing it.
        return False


def format_buffer(last_complete_id: str, body_lines: list[str]) -> str:
    """Build the stream_buffer file contents: id line followed by the body.

    Trailing blank lines in the body are dropped for presentation; the stored
    body is left untouched so overlap-stitching across polls stays stable.
    """
    trimmed = list(body_lines)
    while trimmed and trimmed[-1] == "":
        trimmed.pop()
    return "\n".join([last_complete_id, *trimmed])


# Runtime (host side)


def _log(message: str) -> None:
    print(f"stream_snapshot: {message}", file=sys.stderr, flush=True)


def _read_last_complete_assistant_id(transcript_path: Path) -> str:
    """Return the uuid of the last assistant entry in the raw transcript, or ''."""
    try:
        content = transcript_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    last_uuid = ""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped == "":
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "assistant":
            uuid = event.get("uuid")
            if isinstance(uuid, str) and uuid != "":
                last_uuid = uuid
    return last_uuid


def _agent_pane_target(session_id: str, window_name: str) -> str:
    """Build the tmux target for the agent's primary window/pane.

    A session id (``$N``) is always an exact match, so no ``=`` prefix is needed.
    The window is addressed by name (not the literal ``:0`` index) so the target
    is correct regardless of the user's tmux ``base-index``, matching how mngr
    creates and targets the window everywhere else.
    """
    return f"{session_id}:{window_name}"


def _capture_pane(session_id: str, window_name: str) -> str | None:
    """Capture the agent's visible tmux pane with ANSI codes and rejoined wrapped lines.

    Only the visible pane is captured: Claude's TUI redraws within the viewport
    rather than scrolling content into tmux's scrollback, so capturing scrollback
    yields no extra message content. Continuation past the point where the marker
    scrolls off is handled by overlap-stitching successive visible captures.
    """
    target = _agent_pane_target(session_id, window_name)
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-e", "-J", "-p", "-t", target],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        _log(f"capture-pane failed: {exc}")
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _write_buffer_atomically(buffer_path: Path, contents: str) -> None:
    """Write the buffer via a temp file + rename so readers never see a torn write."""
    tmp_path = buffer_path.with_suffix(buffer_path.suffix + ".tmp")
    try:
        tmp_path.write_text(contents, encoding="utf-8")
        os.replace(tmp_path, buffer_path)
    except OSError as exc:
        _log(f"failed to write buffer: {exc}")


def _session_is_alive(session_id: str) -> bool:
    try:
        result = subprocess.run(
            ["tmux", "has-session", "-t", session_id],
            capture_output=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return result.returncode == 0


def _body_lines_for_pane(pane: str, state: StreamBufferState) -> list[str]:
    """Stitch the running turn's last message on ``pane`` onto ``state`` and return the body to write.

    The body is empty while the turn has written no message, and while the pane shows only rows
    that do not continue what was stitched. ``state`` keeps what it stitched, so a message whose
    first row has scrolled off is still continued after such a capture.
    """
    # The region is marker-anchored when the message's start is visible, or its scrolled tail otherwise.
    region_result = extract_running_turn_message_region(pane)
    if region_result is None:
        return []
    region_lines, has_marker = region_result
    if not state.ingest_block(convert_block_to_markdown(region_lines), has_marker):
        return []
    return state.body_lines


def _run_one_poll(
    session_id: str,
    window_name: str,
    state: StreamBufferState,
    active_path: Path,
    transcript_path: Path,
    buffer_path: Path,
) -> None:
    """Perform a single capture/convert/stitch/write cycle."""
    last_id = _read_last_complete_assistant_id(transcript_path)

    # Agent idle: empty the body, keep refreshing the id line.
    if not active_path.exists():
        state.reset()
        _write_buffer_atomically(buffer_path, format_buffer(last_id, state.body_lines))
        return

    pane = _capture_pane(session_id, window_name)
    if pane is None:
        return

    _write_buffer_atomically(buffer_path, format_buffer(last_id, _body_lines_for_pane(pane, state)))


def main(argv: list[str]) -> int:
    # An empty target would make tmux fall back to its current/most recent session.
    if len(argv) < 2 or not argv[1]:
        _log("usage: stream_snapshot.py <tmux_session_id> [primary_window_name]")
        return 1
    session_id = argv[1]
    # The agent's primary window name (default "agent"); the pane is targeted by
    # this name, not the literal :0 index, so capture is base-index agnostic.
    window_name = argv[2] if len(argv) >= 3 and argv[2] else "agent"

    state_dir_str = os.environ.get("MNGR_AGENT_STATE_DIR")
    if not state_dir_str:
        _log("MNGR_AGENT_STATE_DIR must be set")
        return 1
    state_dir = Path(state_dir_str)

    buffer_dir = state_dir / "plugin" / "claude"
    buffer_path = buffer_dir / "stream_buffer"
    interval_path = buffer_dir / "stream_interval"
    active_path = state_dir / "active"
    transcript_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"

    # The poll interval is written to a file at provision time (this avoids
    # depending on env-var propagation into the background-tasks subshell).
    try:
        interval_str = interval_path.read_text(encoding="utf-8").strip()
    except OSError:
        _log(f"no interval file at {interval_path}, exiting")
        return 0
    try:
        interval_seconds = float(interval_str)
    except ValueError:
        _log(f"invalid interval {interval_str!r}")
        return 1
    if interval_seconds <= 0:
        return 0

    # Prevent duplicate instances for the same agent.
    pid_path = Path(f"/tmp/mngr_stream_snapshot_{os.environ.get('MNGR_AGENT_ID') or session_id}.pid")
    if pid_path.exists():
        try:
            existing_pid = int(pid_path.read_text().strip())
            os.kill(existing_pid, 0)
            return 0
        except (ValueError, OSError):
            pass
    try:
        buffer_dir.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()))
    except OSError as exc:
        _log(f"startup failed: {exc}")
        return 1

    # Clear any stale buffer from a previous run.
    state = StreamBufferState()
    _write_buffer_atomically(buffer_path, format_buffer("", []))

    try:
        while _session_is_alive(session_id):
            _run_one_poll(session_id, window_name, state, active_path, transcript_path, buffer_path)
            time.sleep(interval_seconds)
    finally:
        try:
            pid_path.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
