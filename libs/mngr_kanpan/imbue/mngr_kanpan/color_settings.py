from collections.abc import Mapping
from collections.abc import Sequence

from imbue.imbue_common.pure import pure
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.terminal_colors import InvalidTerminalColorError
from imbue.mngr_kanpan.terminal_colors import TERMINAL_COLOR_FORMS
from imbue.mngr_kanpan.terminal_colors import TerminalColor


class KanpanColorSettingError(KanpanConfigError):
    """Raised when a table of colors in kanpan's settings is not a table, has an unknown key, or sets a non-color."""

    ...


@pure
def check_colors_table_type(table: Mapping[str, str], path: str) -> None:
    """Check that a colors table holds the type it is declared with, which `model_construct` does not."""
    if not isinstance(table, Mapping):
        raise KanpanColorSettingError(f"{path} must be a table, got {type(table).__name__}")


@pure
def parse_color_setting(value: str, location: str) -> TerminalColor:
    """The color a setting at `location`, such as `plugins.kanpan.state_colors.RUNNING`, sets."""
    if not isinstance(value, str):
        raise KanpanColorSettingError(f"{location} must be a string, got {type(value).__name__}")
    try:
        return TerminalColor(value)
    except InvalidTerminalColorError as e:
        raise KanpanColorSettingError(
            f"{location} is {value!r}, which is not a color ({e}); use {TERMINAL_COLOR_FORMS}"
        ) from e


@pure
def parse_colors_by_key(
    table: Mapping[str, str],
    path: str,
    # What a key names, for the message rejecting an unknown one, e.g. `a PR state`.
    key_description: str,
    keys: Sequence[str],
) -> dict[str, TerminalColor]:
    """The colors a table sets, checked to be a table whose every key is one of `keys` and every value a color."""
    check_colors_table_type(table, path)
    color_by_key: dict[str, TerminalColor] = {}
    for key, value in table.items():
        if key not in keys:
            raise KanpanColorSettingError(
                f"{path} has key {key!r}, which is not {key_description}; use one of {', '.join(keys)}"
            )
        color_by_key[key] = parse_color_setting(value, f"{path}.{key}")
    return color_by_key
