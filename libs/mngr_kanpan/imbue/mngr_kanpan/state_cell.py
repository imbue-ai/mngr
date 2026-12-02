from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from typing import Final
from typing import assert_never

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import CellRun
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.state_cell_config import StateCellColors
from imbue.mngr_kanpan.state_cell_config import StateCellConfig
from imbue.mngr_kanpan.state_cell_config import StateCellPart

# Key of the board's STATE column, in `column_order` and in an entry's `cells`.
STATE_COLUMN: Final[str] = "state"

_SEGMENT_SEPARATOR: Final[str] = " · "
_TASK_KIND_SEPARATOR: Final[str] = ", "
_HOST_LABEL: Final[str] = "host"
_ELLIPSIS: Final[str] = "…"
# Longest native_type a cell shows whole, so one error name cannot widen the column for every row.
_NATIVE_TYPE_MAX_LENGTH: Final[int] = 24
_UNDER_ONE_MINUTE: Final[str] = "now"
_MINUTES_PER_HOUR: Final[int] = 60
_MINUTES_PER_DAY: Final[int] = 24 * _MINUTES_PER_HOUR


@pure
def _format_age(age: timedelta) -> str:
    """An age as one whole unit, rounded down: `now`, `5m`, `6h`, `2d`. A negative age reads `now`."""
    minutes = age // timedelta(minutes=1)
    if minutes < 1:
        return _UNDER_ONE_MINUTE
    elif minutes < _MINUTES_PER_HOUR:
        return f"{minutes}m"
    elif minutes < _MINUTES_PER_DAY:
        return f"{minutes // _MINUTES_PER_HOUR}h"
    else:
        return f"{minutes // _MINUTES_PER_DAY}d"


@pure
def _waiting_reason(entry: AgentBoardEntry) -> WaitingReason | None:
    """A WAITING agent's waiting_reason; None for an agent in any other state."""
    return entry.waiting_reason if entry.state == AgentLifecycleState.WAITING else None


@pure
def _permissions_segment(entry: AgentBoardEntry) -> str | None:
    """`PERMISSIONS` for an agent waiting on a permission dialog; None otherwise."""
    return WaitingReason.PERMISSIONS.value if _waiting_reason(entry) == WaitingReason.PERMISSIONS else None


@pure
def _shorten_native_type(native_type: str) -> str:
    if len(native_type) <= _NATIVE_TYPE_MAX_LENGTH:
        return native_type
    return f"{native_type[: _NATIVE_TYPE_MAX_LENGTH - len(_ELLIPSIS)]}{_ELLIPSIS}"


@pure
def _turn_end_segment(turn_end: TurnEnd | None) -> str | None:
    """`FAILED rate_limit` or `INTERRUPTED`; None for a completed turn or no recorded turn end."""
    if turn_end is None or turn_end.kind == TurnEndKind.COMPLETED:
        return None
    if not turn_end.native_type:
        return turn_end.kind.value
    return f"{turn_end.kind.value} {_shorten_native_type(turn_end.native_type)}"


@pure
def _background_tasks_segment(state: AgentLifecycleState, tasks: Sequence[BackgroundTask]) -> str | None:
    """A RUNNING_BACKGROUND agent's tasks counted per kind, e.g. `1 SHELL, 2 MONITOR`; None otherwise."""
    if state != AgentLifecycleState.RUNNING_BACKGROUND:
        return None
    kinds = [task.kind for task in tasks]
    counts = [f"{kinds.count(kind)} {kind.value}" for kind in BackgroundTaskKind if kind in kinds]
    return _TASK_KIND_SEPARATOR.join(counts) if counts else None


@pure
def _host_segment(state: AgentLifecycleState, host_state: HostState | None) -> str | None:
    """`host PAUSED` for a STOPPED agent whose host is not RUNNING; None otherwise."""
    if state != AgentLifecycleState.STOPPED or host_state is None or host_state == HostState.RUNNING:
        return None
    return f"{_HOST_LABEL} {host_state.value}"


@pure
def _reason(entry: AgentBoardEntry, part: StateCellPart) -> str | None:
    """The reason `part` shows for the agent, e.g. `FAILED rate_limit`; None when it shows none, as for the age."""
    match part:
        case StateCellPart.AGE:
            return None
        case StateCellPart.WAITING_REASON:
            return _permissions_segment(entry)
        case StateCellPart.TURN_END:
            return _turn_end_segment(entry.turn_end)
        case StateCellPart.HOST_STATE:
            return _host_segment(entry.state, entry.host_state)
        case StateCellPart.BACKGROUND_TASKS:
            return _background_tasks_segment(entry.state, entry.background_tasks)
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _reasons_text(entry: AgentBoardEntry, parts: Sequence[StateCellPart]) -> str:
    """The cell's reasons, each led by the separator, e.g. ` · FAILED rate_limit · host PAUSED`; empty when none."""
    reasons = (_reason(entry, part) for part in parts)
    return "".join(f"{_SEGMENT_SEPARATOR}{reason}" for reason in reasons if reason is not None)


@pure
def _cell_color(foreground: str) -> str | None:
    """A configured foreground as a cell's color, where None is the default text color."""
    return foreground or None


@pure
def _state_cell_color(entry: AgentBoardEntry, colors: StateCellColors) -> str | None:
    """Color of the first of the agent's waiting_reason, turn_end kind and state that has one configured."""
    waiting_reason = _waiting_reason(entry)
    if waiting_reason is not None and waiting_reason in colors.color_by_waiting_reason:
        return _cell_color(colors.color_by_waiting_reason[waiting_reason])
    if entry.turn_end is not None and entry.turn_end.kind in colors.color_by_turn_end_kind:
        return _cell_color(colors.color_by_turn_end_kind[entry.turn_end.kind])
    if entry.state in colors.color_by_state:
        return _cell_color(colors.color_by_state[entry.state])
    return None


@pure
def _age_color(age: timedelta, colors: StateCellColors, state_cell_color: str | None) -> str | None:
    """Color of an age: its band's, else past every band `older`'s, else the rest of the cell's."""
    foreground = next((band.color for band in colors.age_bands if age < band.upper_bound), colors.older_age_color)
    return state_cell_color if foreground is None else _cell_color(foreground)


@pure
def compute_state_cell(entry: AgentBoardEntry, now: datetime, config: StateCellConfig) -> CellDisplay:
    """One agent's STATE cell as of `now`, e.g. `WAITING 6h · FAILED rate_limit`.

    The age is a run of its own when its color differs from the rest of the cell's.
    """
    color = _state_cell_color(entry, config.colors)
    reasons_text = _reasons_text(entry, config.parts)
    if entry.turn_end is None or StateCellPart.AGE not in config.parts:
        return CellDisplay(text=f"{entry.state.value}{reasons_text}", color=color)
    age = now - entry.turn_end.ended_at
    age_text = _format_age(age)
    text = f"{entry.state.value} {age_text}{reasons_text}"
    age_color = _age_color(age, config.colors, color)
    if age_color == color:
        return CellDisplay(text=text, color=color)
    runs = (
        CellRun(text=f"{entry.state.value} ", color=color),
        CellRun(text=age_text, color=age_color),
        *((CellRun(text=reasons_text, color=color),) if reasons_text else ()),
    )
    return CellDisplay(text=text, color=color, runs=runs)


@pure
def with_state_cells(snapshot: BoardSnapshot, now: datetime, config: StateCellConfig) -> BoardSnapshot:
    """`snapshot` with every entry's STATE cell, as of `now`, among its cells."""
    entries = tuple(
        entry.model_copy_update(
            to_update(entry.field_ref().cells, {**entry.cells, STATE_COLUMN: compute_state_cell(entry, now, config)})
        )
        for entry in snapshot.entries
    )
    return snapshot.model_copy_update(to_update(snapshot.field_ref().entries, entries))
