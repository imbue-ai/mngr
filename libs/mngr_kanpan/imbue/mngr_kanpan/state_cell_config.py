import re
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import timedelta
from enum import auto
from typing import Final

from pydantic import Field

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.terminal_colors import InvalidTerminalColorError
from imbue.mngr_kanpan.terminal_colors import TerminalColor

_STATE_CELL_PARTS_PATH: Final[str] = "plugins.kanpan.state_cell_parts"
_STATE_COLORS_PATH: Final[str] = "plugins.kanpan.state_colors"
_STATE_AGE_COLORS_PATH: Final[str] = "plugins.kanpan.state_age_colors"
# `state_age_colors` key whose color an age past every bound takes.
_OLDER_KEY: Final[str] = "older"
_AGE_BOUND_PATTERN: Final[re.Pattern[str]] = re.compile(r"([1-9][0-9]*)([mhd])")
_AGE_BOUND_UNITS: Final[Mapping[str, timedelta]] = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
}
_COLOR_FORMS: Final[str] = (
    "a 16-color name such as 'light red', 'h0' to 'h255', '#rgb', 'g0' to 'g100', or '' for the default text color"
)


class StateCellPart(LowerCaseStrEnum):
    """A part the STATE cell may show after the state word, named by the published field it comes from."""

    AGE = auto()
    WAITING_REASON = auto()
    TURN_END = auto()
    HOST_STATE = auto()
    BACKGROUND_TASKS = auto()


class KanpanStateCellConfigError(KanpanConfigError):
    """Raised when `state_cell_parts`, `state_colors` or `state_age_colors` is misconfigured."""

    ...


class StateAgeBand(FrozenModel):
    """One step of the STATE cell's age ramp."""

    upper_bound: timedelta = Field(
        description="Ages under this, and not under an earlier band's bound, take the color"
    )
    color: TerminalColor = Field(description="Foreground of an age in the band")


class StateCellColors(FrozenModel):
    """The STATE cell's configured foregrounds."""

    color_by_waiting_reason: dict[WaitingReason, TerminalColor] = Field(
        default_factory=dict, description="Foreground of a WAITING agent's cell, by its waiting_reason"
    )
    color_by_turn_end_kind: dict[TurnEndKind, TerminalColor] = Field(
        default_factory=dict, description="Foreground of an agent's cell, by how its last turn ended"
    )
    color_by_state: dict[AgentLifecycleState, TerminalColor] = Field(
        default_factory=dict, description="Foreground of an agent's cell, by its state"
    )
    age_bands: tuple[StateAgeBand, ...] = Field(
        default=(), description="Foreground of the age, by band, in increasing order of upper bound"
    )
    older_age_color: TerminalColor | None = Field(
        default=None, description="Foreground of an age past every band; None leaves it in the cell's color"
    )


class StateCellConfig(FrozenModel):
    """How the STATE cell is drawn: which parts it shows after the state word, and in what colors."""

    parts: tuple[StateCellPart, ...] = Field(description="Parts shown after the state word, in cell order")
    colors: StateCellColors = Field(default_factory=StateCellColors, description="Configured foregrounds")


@pure
def _compile_parts(raw_parts: Sequence[str] | None) -> tuple[StateCellPart, ...]:
    """The cell's parts in the order `state_cell_parts` lists them; none when it is unset."""
    if raw_parts is None:
        return ()
    if not isinstance(raw_parts, Sequence) or isinstance(raw_parts, str):
        raise KanpanStateCellConfigError(f"{_STATE_CELL_PARTS_PATH} must be a list, got {type(raw_parts).__name__}")
    part_by_name = {part.value: part for part in StateCellPart}
    parts: list[StateCellPart] = []
    for raw_part in raw_parts:
        if not isinstance(raw_part, str) or raw_part not in part_by_name:
            raise KanpanStateCellConfigError(
                f"{_STATE_CELL_PARTS_PATH} lists {raw_part!r}, which is not a part; "
                f"use one of {', '.join(part_by_name)}"
            )
        part = part_by_name[raw_part]
        if part in parts:
            raise KanpanStateCellConfigError(f"{_STATE_CELL_PARTS_PATH} lists {raw_part!r} twice")
        if part == StateCellPart.AGE and parts:
            raise KanpanStateCellConfigError(
                f"{_STATE_CELL_PARTS_PATH} lists {raw_part!r} after {parts[-1].value!r}; "
                "the age is the word right after the state, so list it first"
            )
        parts.append(part)
    return tuple(parts)


@pure
def _check_table_type(table: Mapping[str, str], path: str) -> None:
    """Check that a colors table holds the type it is declared with, which `model_construct` does not."""
    if not isinstance(table, Mapping):
        raise KanpanStateCellConfigError(f"{path} must be a table, got {type(table).__name__}")


@pure
def _parse_color(value: str, location: str) -> TerminalColor:
    if not isinstance(value, str):
        raise KanpanStateCellConfigError(f"{location} must be a string, got {type(value).__name__}")
    try:
        return TerminalColor(value)
    except InvalidTerminalColorError as e:
        raise KanpanStateCellConfigError(
            f"{location} is {value!r}, which is not a color ({e}); use {_COLOR_FORMS}"
        ) from e


@pure
def _parse_age_bound(key: str) -> timedelta:
    """An age bound such as `30m`, `6h` or `7d`."""
    match = _AGE_BOUND_PATTERN.fullmatch(key)
    if match is None:
        raise KanpanStateCellConfigError(
            f"{_STATE_AGE_COLORS_PATH} has key {key!r}, which is neither a positive age bound "
            f"such as '30m', '6h' or '7d' nor {_OLDER_KEY!r}"
        )
    count, unit = match.groups()
    return int(count) * _AGE_BOUND_UNITS[unit]


@pure
def _compile_age_colors(state_age_colors: Mapping[str, str]) -> tuple[tuple[StateAgeBand, ...], TerminalColor | None]:
    """The age ramp's bands, and the color of an age past all of them."""
    _check_table_type(state_age_colors, _STATE_AGE_COLORS_PATH)
    bands: list[StateAgeBand] = []
    previous_key: str | None = None
    older_age_color: TerminalColor | None = None
    for key, value in state_age_colors.items():
        location = f"{_STATE_AGE_COLORS_PATH}.{key}"
        if key == _OLDER_KEY:
            older_age_color = _parse_color(value, location)
        else:
            upper_bound = _parse_age_bound(key)
            if bands and upper_bound <= bands[-1].upper_bound:
                raise KanpanStateCellConfigError(
                    f"{_STATE_AGE_COLORS_PATH} lists {key!r} after {previous_key!r}; "
                    "list the bounds in increasing order"
                )
            bands.append(StateAgeBand(upper_bound=upper_bound, color=_parse_color(value, location)))
            previous_key = key
    return tuple(bands), older_age_color


@pure
def _compile_colors(state_colors: Mapping[str, str], state_age_colors: Mapping[str, str]) -> StateCellColors:
    _check_table_type(state_colors, _STATE_COLORS_PATH)
    waiting_reasons = {reason.value: reason for reason in WaitingReason}
    turn_end_kinds = {kind.value: kind for kind in TurnEndKind}
    states = {state.value: state for state in AgentLifecycleState}
    color_by_waiting_reason: dict[WaitingReason, TerminalColor] = {}
    color_by_turn_end_kind: dict[TurnEndKind, TerminalColor] = {}
    color_by_state: dict[AgentLifecycleState, TerminalColor] = {}
    for key, value in state_colors.items():
        location = f"{_STATE_COLORS_PATH}.{key}"
        if key in waiting_reasons:
            color_by_waiting_reason[waiting_reasons[key]] = _parse_color(value, location)
        elif key in turn_end_kinds:
            color_by_turn_end_kind[turn_end_kinds[key]] = _parse_color(value, location)
        elif key in states:
            color_by_state[states[key]] = _parse_color(value, location)
        else:
            raise KanpanStateCellConfigError(
                f"{_STATE_COLORS_PATH} has key {key!r}, which is not a waiting_reason, turn_end kind or state; "
                f"use one of {', '.join((*waiting_reasons, *turn_end_kinds, *states))}"
            )
    age_bands, older_age_color = _compile_age_colors(state_age_colors)
    return StateCellColors(
        color_by_waiting_reason=color_by_waiting_reason,
        color_by_turn_end_kind=color_by_turn_end_kind,
        color_by_state=color_by_state,
        age_bands=age_bands,
        older_age_color=older_age_color,
    )


@pure
def compile_state_cell_config(plugin_config: KanpanPluginConfig) -> StateCellConfig:
    """The STATE cell's parts and colors as `state_cell_parts`, `state_colors` and `state_age_colors` set them."""
    return StateCellConfig(
        parts=_compile_parts(plugin_config.state_cell_parts),
        colors=_compile_colors(
            {} if plugin_config.state_colors is None else plugin_config.state_colors,
            {} if plugin_config.state_age_colors is None else plugin_config.state_age_colors,
        ),
    )
