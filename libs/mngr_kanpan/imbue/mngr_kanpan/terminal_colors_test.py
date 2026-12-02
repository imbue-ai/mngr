import subprocess
import sys

import pytest

from imbue.mngr_kanpan.terminal_colors import InvalidTerminalColorError
from imbue.mngr_kanpan.terminal_colors import TerminalColor
from imbue.mngr_kanpan.terminal_colors import is_256_color_gray
from imbue.mngr_kanpan.terminal_colors import needs_256_colors
from imbue.mngr_kanpan.terminal_colors import supports_256_colors


@pytest.mark.parametrize(
    ("terminfo_color_count", "term", "colorterm", "expected"),
    (
        pytest.param(256, "xterm", "", True, id="terminfo-256"),
        pytest.param(16777216, "xterm", "", True, id="terminfo-true-color"),
        pytest.param(None, "xterm-256color", "", True, id="no-terminfo-xterm-256color"),
        pytest.param(None, "tmux-256color", "", True, id="no-terminfo-tmux-256color"),
        pytest.param(None, "screen-256color", "truecolor", True, id="no-terminfo-screen-256color"),
        pytest.param(None, "xterm", "truecolor", True, id="no-terminfo-colorterm-truecolor"),
        pytest.param(None, "xterm", "24bit", True, id="no-terminfo-colorterm-24bit"),
        pytest.param(None, "xterm", "", False, id="no-terminfo-xterm"),
        pytest.param(None, "", "", False, id="nothing-set"),
        pytest.param(None, "vt100", "", False, id="no-terminfo-vt100"),
        pytest.param(None, "xterm", "16", False, id="colorterm-16"),
        pytest.param(8, "xterm", "truecolor", True, id="terminfo-understates-truecolor"),
        pytest.param(8, "xterm-256color", "", True, id="terminfo-understates-256color"),
        pytest.param(8, "xterm", "", False, id="terminfo-8"),
        pytest.param(255, "xterm", "", False, id="terminfo-just-under"),
    ),
)
def test_supports_256_colors_reads_terminfo_then_term_and_colorterm(
    terminfo_color_count: int | None, term: str, colorterm: str, expected: bool
) -> None:
    assert supports_256_colors(terminfo_color_count, term, colorterm) is expected


def _terminfo_color_count_in_a_child_process(term: str) -> str:
    """What `read_terminfo_color_count` prints under `term`, in a child, since curses binds TERM once per process."""
    finished = subprocess.run(
        [
            sys.executable,
            "-c",
            "from imbue.mngr_kanpan.terminal_colors import read_terminfo_color_count;"
            "print(read_terminfo_color_count())",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env={"TERM": term, "PATH": ""},
    )
    assert finished.returncode == 0, finished.stderr
    return finished.stdout.strip()


def test_read_terminfo_color_count_is_none_for_a_terminal_with_no_terminfo_entry() -> None:
    assert _terminfo_color_count_in_a_child_process("mngr-kanpan-terminal-with-no-terminfo-entry") == "None"


def test_read_terminfo_color_count_is_none_for_a_terminal_that_declares_no_colors() -> None:
    assert _terminfo_color_count_in_a_child_process("dumb") == "None"


@pytest.mark.parametrize(
    ("foreground", "expected"),
    (
        pytest.param("h40", True, id="palette-index"),
        pytest.param("#f80", True, id="rgb"),
        pytest.param("g50", True, id="gray-percentage"),
        pytest.param("h40,standout", True, id="palette-index-with-setting"),
        pytest.param("dark green", False, id="basic-half-name"),
        pytest.param("light red", False, id="bright-half-name"),
        pytest.param("light red,standout", False, id="name-with-setting"),
        pytest.param("standout", False, id="setting-alone"),
        pytest.param("default", False, id="default"),
        pytest.param("", False, id="empty"),
    ),
)
def test_needs_256_colors_holds_for_values_sixteen_colors_cannot_name(foreground: str, expected: bool) -> None:
    assert needs_256_colors(foreground) is expected


@pytest.mark.parametrize(
    ("foreground", "expected"),
    (
        pytest.param("h244", True, id="gray-ramp"),
        pytest.param("h240", True, id="dim-gray-ramp"),
        pytest.param("g50", True, id="gray-percentage"),
        pytest.param("h16", True, id="cube-black"),
        pytest.param("#888", True, id="rgb-gray"),
        pytest.param("h40", False, id="green"),
        pytest.param("h196", False, id="red"),
        pytest.param("dark gray", False, id="ansi-dark-gray"),
        pytest.param("light gray", False, id="ansi-light-gray"),
        pytest.param("default", False, id="default"),
    ),
)
def test_is_256_color_gray_holds_for_256_color_values_with_no_hue(foreground: str, expected: bool) -> None:
    assert is_256_color_gray(foreground) is expected


@pytest.mark.parametrize("value", ("h40", "h255", "#f80", "#ff8800", "g50", "light red", "yellow,bold", "default", ""))
def test_terminal_color_is_any_foreground_urwid_draws(value: str) -> None:
    assert TerminalColor(value) == value


@pytest.mark.parametrize("value", ("grean", "h256", "h40,dark red", "dim", "light_red"))
def test_terminal_color_rejects_a_foreground_urwid_cannot_draw(value: str) -> None:
    with pytest.raises(InvalidTerminalColorError):
        TerminalColor(value)
