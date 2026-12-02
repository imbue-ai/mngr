import curses
from typing import Any
from typing import Final
from typing import Literal
from typing import Self

from loguru import logger
from pydantic import GetCoreSchemaHandler
from pydantic_core import CoreSchema
from pydantic_core import core_schema
from urwid.display.common import AttrSpec
from urwid.display.common import AttrSpecError

from imbue.imbue_common.pure import pure
from imbue.mngr_kanpan.errors import KanpanError

HIGH_COLOR_COUNT: Final[Literal[256]] = 256
_HIGH_COLOR_TERM_MARKER: Final[str] = "256color"
_TRUE_COLOR_COLORTERMS: Final[frozenset[str]] = frozenset({"truecolor", "24bit"})
# The forms a configured color can take, for messages rejecting one.
TERMINAL_COLOR_FORMS: Final[str] = (
    "a 16-color name such as 'light red', 'h0' to 'h255', '#rgb', 'g0' to 'g100', or '' for the default text color"
)


class InvalidTerminalColorError(KanpanError, ValueError):
    """Raised for a foreground urwid cannot draw."""

    ...


class TerminalColor(str):
    """A foreground urwid can draw: a 16-color name, `h<n>`, `#rgb` or `g<n>`, optionally with settings such as `bold`.

    The empty string is the terminal's default text color.
    """

    def __new__(cls, value: str) -> Self:
        try:
            AttrSpec(value, "", HIGH_COLOR_COUNT)
        except AttrSpecError as e:
            raise InvalidTerminalColorError(str(e)) from e
        return super().__new__(cls, value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls,
            core_schema.str_schema(),
            serialization=core_schema.to_string_ser_schema(),
        )


def read_terminfo_color_count() -> int | None:
    """The color count the terminal's terminfo entry declares; None when TERM is unset or has no entry."""
    try:
        curses.setupterm()
    except curses.error as e:
        logger.debug("Found no terminfo entry for the terminal: {}", e)
        return None
    color_count = curses.tigetnum("colors")
    return color_count if color_count >= 0 else None


@pure
def supports_256_colors(terminfo_color_count: int | None, term: str, colorterm: str) -> bool:
    """Whether the terminal draws 256-color values: its terminfo entry says so, or else TERM or COLORTERM does."""
    if terminfo_color_count is not None and terminfo_color_count >= HIGH_COLOR_COUNT:
        return True
    return _HIGH_COLOR_TERM_MARKER in term or colorterm in _TRUE_COLOR_COLORTERMS


@pure
def needs_256_colors(foreground: str) -> bool:
    """Whether a valid urwid foreground is a 256-color value such as `h40`, which 16 colors cannot name."""
    return AttrSpec(foreground, "", HIGH_COLOR_COUNT).foreground_high


@pure
def is_256_color_gray(foreground: str) -> bool:
    """Whether a valid urwid foreground is a 256-color value with no hue, e.g. `h244` or `g50`."""
    spec = AttrSpec(foreground, "", HIGH_COLOR_COUNT)
    red, green, blue = spec.get_rgb_values()[:3]
    return spec.foreground_high and red == green == blue
