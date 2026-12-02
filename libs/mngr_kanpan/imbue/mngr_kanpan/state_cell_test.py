import itertools
import re
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone

import pytest

from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import CellRun
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.state_cell import STATE_COLUMN
from imbue.mngr_kanpan.state_cell import compute_state_cell
from imbue.mngr_kanpan.state_cell import with_state_cells
from imbue.mngr_kanpan.state_cell_config import StateCellConfig
from imbue.mngr_kanpan.state_cell_config import compile_state_cell_config
from imbue.mngr_kanpan.testing import EXAMPLE_STATE_AGE_COLORS
from imbue.mngr_kanpan.testing import EXAMPLE_STATE_COLORS
from imbue.mngr_kanpan.testing import make_background_tasks
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_board_snapshot
from imbue.mngr_kanpan.testing import make_state_cell_config

_NOW = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)

_RUNNING = AgentLifecycleState.RUNNING
_RUNNING_BACKGROUND = AgentLifecycleState.RUNNING_BACKGROUND
_WAITING = AgentLifecycleState.WAITING
_DONE = AgentLifecycleState.DONE
_STOPPED = AgentLifecycleState.STOPPED
_PERMISSIONS = WaitingReason.PERMISSIONS
_FAILED = TurnEndKind.FAILED

_EVERY_PART: tuple[str, ...] = ("age", "waiting_reason", "turn_end", "background_tasks", "host_state")


def _config(
    state_cell_parts: Sequence[str] = _EVERY_PART,
    state_colors: Mapping[str, str] | None = None,
    state_age_colors: Mapping[str, str] | None = None,
) -> StateCellConfig:
    """The STATE cell's config showing every part unless told otherwise, in these colors alone."""
    plugin_config = KanpanPluginConfig(
        state_cell_parts=list(state_cell_parts),
        state_colors=dict(state_colors or {}),
        state_age_colors=dict(state_age_colors or {}),
    )
    return compile_state_cell_config(plugin_config)


_NO_COLORS = _config()
_STATE_COLORS_ALONE = _config(state_colors=EXAMPLE_STATE_COLORS)
_AGE_COLORS_ALONE = _config(state_age_colors=EXAMPLE_STATE_AGE_COLORS)
_EXAMPLE_COLORS = _config(state_colors=EXAMPLE_STATE_COLORS, state_age_colors=EXAMPLE_STATE_AGE_COLORS)

_PublishedValue = AgentLifecycleState | WaitingReason | TurnEndKind
_EXAMPLE_COLOR: dict[_PublishedValue | None, str | None] = {
    _PERMISSIONS: "h220",
    _FAILED: "h160",
    _DONE: "h160",
    _RUNNING: "h40",
    _RUNNING_BACKGROUND: "h37",
    _STOPPED: "h244",
    None: None,
}

_SHELL = BackgroundTaskKind.SHELL
_SUBAGENT = BackgroundTaskKind.SUBAGENT
_MONITOR = BackgroundTaskKind.MONITOR
_SCHEDULE = BackgroundTaskKind.SCHEDULE
_OTHER = BackgroundTaskKind.OTHER

_NATIVE_TYPE_OF_24_CHARACTERS = "anthropic_overloaded_529"
_NATIVE_TYPE_OF_25_CHARACTERS = "anthropic_overloaded_5290"


def _completed(age: timedelta, native_type: str = "") -> TurnEnd:
    return TurnEnd(kind=TurnEndKind.COMPLETED, native_type=native_type, ended_at=_NOW - age)


def _failed(age: timedelta, native_type: str = "") -> TurnEnd:
    return TurnEnd(kind=TurnEndKind.FAILED, native_type=native_type, ended_at=_NOW - age)


def _interrupted(age: timedelta, native_type: str = "") -> TurnEnd:
    return TurnEnd(kind=TurnEndKind.INTERRUPTED, native_type=native_type, ended_at=_NOW - age)


_STATE_CELL_CASES = (
    # Each state with nothing else published.
    pytest.param(make_board_entry(state=_RUNNING), "RUNNING", _RUNNING, id="running"),
    pytest.param(make_board_entry(state=_WAITING), "WAITING", None, id="waiting"),
    pytest.param(
        make_board_entry(state=_RUNNING_BACKGROUND), "RUNNING_BACKGROUND", _RUNNING_BACKGROUND, id="running-background"
    ),
    pytest.param(make_board_entry(state=_DONE), "DONE", _DONE, id="done"),
    pytest.param(make_board_entry(state=_STOPPED), "STOPPED", _STOPPED, id="stopped"),
    pytest.param(make_board_entry(state=AgentLifecycleState.UNKNOWN), "UNKNOWN", None, id="unknown"),
    pytest.param(make_board_entry(state=AgentLifecycleState.REPLACED), "REPLACED", None, id="replaced"),
    pytest.param(
        make_board_entry(state=AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE),
        "RUNNING_UNKNOWN_AGENT_TYPE",
        None,
        id="running-unknown-agent-type",
    ),
    # WAITING, by how the last turn ended.
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(hours=2))),
        "WAITING 2h",
        None,
        id="waiting-completed",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(hours=2), "NO_TOOL_CALL")),
        "WAITING 2h",
        None,
        id="waiting-completed-native-type",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=6))),
        "WAITING 6h · FAILED",
        _FAILED,
        id="waiting-failed",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=6), "rate_limit")),
        "WAITING 6h · FAILED rate_limit",
        _FAILED,
        id="waiting-failed-native-type",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_interrupted(timedelta(minutes=5))),
        "WAITING 5m · INTERRUPTED",
        None,
        id="waiting-interrupted",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_interrupted(timedelta(minutes=5), "user_interrupt")),
        "WAITING 5m · INTERRUPTED user_interrupt",
        None,
        id="waiting-interrupted-native-type",
    ),
    # RUNNING_BACKGROUND, by how the last turn ended.
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            turn_end=_completed(timedelta(minutes=40)),
            background_tasks=make_background_tasks(_SHELL),
        ),
        "RUNNING_BACKGROUND 40m · 1 SHELL",
        _RUNNING_BACKGROUND,
        id="running-background-completed",
    ),
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            turn_end=_failed(timedelta(minutes=40)),
            background_tasks=make_background_tasks(_SHELL),
        ),
        "RUNNING_BACKGROUND 40m · FAILED · 1 SHELL",
        _FAILED,
        id="running-background-failed",
    ),
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            turn_end=_failed(timedelta(minutes=40), "overloaded_error"),
            background_tasks=make_background_tasks(_SHELL),
        ),
        "RUNNING_BACKGROUND 40m · FAILED overloaded_error · 1 SHELL",
        _FAILED,
        id="running-background-failed-native-type",
    ),
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            turn_end=_interrupted(timedelta(minutes=40)),
            background_tasks=make_background_tasks(_SHELL),
        ),
        "RUNNING_BACKGROUND 40m · INTERRUPTED · 1 SHELL",
        _RUNNING_BACKGROUND,
        id="running-background-interrupted",
    ),
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            turn_end=_interrupted(timedelta(minutes=40), "user_interrupt"),
            background_tasks=make_background_tasks(_SHELL),
        ),
        "RUNNING_BACKGROUND 40m · INTERRUPTED user_interrupt · 1 SHELL",
        _RUNNING_BACKGROUND,
        id="running-background-interrupted-native-type",
    ),
    # DONE, by how the last turn ended.
    pytest.param(
        make_board_entry(state=_DONE, turn_end=_completed(timedelta(hours=3))),
        "DONE 3h",
        _DONE,
        id="done-completed",
    ),
    pytest.param(
        make_board_entry(state=_DONE, turn_end=_failed(timedelta(hours=3))),
        "DONE 3h · FAILED",
        _FAILED,
        id="done-failed",
    ),
    pytest.param(
        make_board_entry(state=_DONE, turn_end=_failed(timedelta(hours=3), "model_not_found")),
        "DONE 3h · FAILED model_not_found",
        _FAILED,
        id="done-failed-native-type",
    ),
    pytest.param(
        make_board_entry(state=_DONE, turn_end=_interrupted(timedelta(hours=3))),
        "DONE 3h · INTERRUPTED",
        _DONE,
        id="done-interrupted",
    ),
    pytest.param(
        make_board_entry(state=_DONE, turn_end=_interrupted(timedelta(hours=3), "user_interrupt")),
        "DONE 3h · INTERRUPTED user_interrupt",
        _DONE,
        id="done-interrupted-native-type",
    ),
    # STOPPED, by how the last turn ended.
    pytest.param(
        make_board_entry(state=_STOPPED, turn_end=_completed(timedelta(hours=9))),
        "STOPPED 9h",
        _STOPPED,
        id="stopped-completed",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, turn_end=_failed(timedelta(hours=9))),
        "STOPPED 9h · FAILED",
        _FAILED,
        id="stopped-failed",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, turn_end=_failed(timedelta(hours=9), "overloaded_error")),
        "STOPPED 9h · FAILED overloaded_error",
        _FAILED,
        id="stopped-failed-native-type",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, turn_end=_interrupted(timedelta(hours=9))),
        "STOPPED 9h · INTERRUPTED",
        _STOPPED,
        id="stopped-interrupted",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, turn_end=_interrupted(timedelta(hours=9), "MAX_STEPS")),
        "STOPPED 9h · INTERRUPTED MAX_STEPS",
        _STOPPED,
        id="stopped-interrupted-native-type",
    ),
    # waiting_reason.
    pytest.param(
        make_board_entry(state=_WAITING, waiting_reason=WaitingReason.PERMISSIONS),
        "WAITING · PERMISSIONS",
        _PERMISSIONS,
        id="waiting-on-permissions",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, waiting_reason=WaitingReason.END_OF_TURN),
        "WAITING",
        None,
        id="waiting-at-end-of-turn",
    ),
    pytest.param(
        make_board_entry(
            state=_WAITING,
            waiting_reason=WaitingReason.PERMISSIONS,
            turn_end=_failed(timedelta(minutes=5), "rate_limit"),
        ),
        "WAITING 5m · PERMISSIONS · FAILED rate_limit",
        _PERMISSIONS,
        id="permissions-leads-a-failed-turn",
    ),
    pytest.param(
        make_board_entry(state=_RUNNING, waiting_reason=WaitingReason.PERMISSIONS),
        "RUNNING",
        _RUNNING,
        id="permissions-on-a-running-agent",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, waiting_reason=WaitingReason.PERMISSIONS),
        "STOPPED",
        _STOPPED,
        id="permissions-on-a-stopped-agent",
    ),
    # Background task kinds.
    pytest.param(
        make_board_entry(state=_RUNNING_BACKGROUND, background_tasks=make_background_tasks(_SHELL, _SHELL)),
        "RUNNING_BACKGROUND · 2 SHELL",
        _RUNNING_BACKGROUND,
        id="two-tasks-of-one-kind",
    ),
    pytest.param(
        make_board_entry(state=_RUNNING_BACKGROUND, background_tasks=make_background_tasks(_SUBAGENT, _SHELL)),
        "RUNNING_BACKGROUND · 1 SHELL, 1 SUBAGENT",
        _RUNNING_BACKGROUND,
        id="kinds-in-mngr-order-not-listing-order",
    ),
    pytest.param(
        make_board_entry(
            state=_RUNNING_BACKGROUND,
            background_tasks=make_background_tasks(_OTHER, _MONITOR, _SCHEDULE, _SUBAGENT, _MONITOR, _SHELL),
        ),
        "RUNNING_BACKGROUND · 1 SHELL, 1 SUBAGENT, 2 MONITOR, 1 SCHEDULE, 1 OTHER",
        _RUNNING_BACKGROUND,
        id="every-kind",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, background_tasks=make_background_tasks(_SHELL)),
        "WAITING",
        None,
        id="kinds-on-an-agent-that-is-not-running-background",
    ),
    # Host state.
    pytest.param(
        make_board_entry(state=_STOPPED, host_state=HostState.PAUSED),
        "STOPPED · host PAUSED",
        _STOPPED,
        id="stopped-host-paused",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, host_state=HostState.CRASHED),
        "STOPPED · host CRASHED",
        _STOPPED,
        id="stopped-host-crashed",
    ),
    pytest.param(
        make_board_entry(state=_STOPPED, host_state=HostState.RUNNING),
        "STOPPED",
        _STOPPED,
        id="stopped-host-running",
    ),
    pytest.param(
        make_board_entry(
            state=_STOPPED, turn_end=_failed(timedelta(hours=9), "overloaded_error"), host_state=HostState.STOPPED
        ),
        "STOPPED 9h · FAILED overloaded_error · host STOPPED",
        _FAILED,
        id="stopped-failed-host-stopped",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, host_state=HostState.UNKNOWN),
        "WAITING",
        None,
        id="host-state-on-an-agent-that-is-not-stopped",
    ),
    # A long native_type.
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=1), _NATIVE_TYPE_OF_24_CHARACTERS)),
        "WAITING 1h · FAILED anthropic_overloaded_529",
        _FAILED,
        id="native-type-at-the-limit",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=1), _NATIVE_TYPE_OF_25_CHARACTERS)),
        "WAITING 1h · FAILED anthropic_overloaded_52…",
        _FAILED,
        id="native-type-one-over-the-limit",
    ),
    pytest.param(
        make_board_entry(
            state=_WAITING,
            turn_end=_interrupted(timedelta(hours=1), "context_window_exceeded_by_the_prompt_and_its_tools"),
        ),
        "WAITING 1h · INTERRUPTED context_window_exceeded…",
        None,
        id="native-type-far-over-the-limit",
    ),
    # Ages.
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(seconds=-30))),
        "WAITING now",
        None,
        id="age-negative",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(0))), "WAITING now", None, id="age-zero"
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(seconds=59))),
        "WAITING now",
        None,
        id="age-just-under-a-minute",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(seconds=60))),
        "WAITING 1m",
        None,
        id="age-one-minute",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(minutes=59, seconds=59))),
        "WAITING 59m",
        None,
        id="age-just-under-an-hour",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(hours=1))),
        "WAITING 1h",
        None,
        id="age-one-hour",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(hours=23, minutes=59, seconds=59))),
        "WAITING 23h",
        None,
        id="age-just-under-a-day",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(days=1))),
        "WAITING 1d",
        None,
        id="age-one-day",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(days=1, hours=23, minutes=59))),
        "WAITING 1d",
        None,
        id="age-just-under-two-days",
    ),
    pytest.param(
        make_board_entry(state=_WAITING, turn_end=_completed(timedelta(days=400))),
        "WAITING 400d",
        None,
        id="age-many-days",
    ),
)


@pytest.mark.parametrize(("entry", "expected_text", "coloring_value"), _STATE_CELL_CASES)
def test_state_cell_reads_the_state_then_the_age_then_each_reason_in_the_color_configured_for_one_value(
    entry: AgentBoardEntry, expected_text: str, coloring_value: _PublishedValue | None
) -> None:
    assert compute_state_cell(entry, _NOW, _NO_COLORS) == CellDisplay(text=expected_text)
    assert compute_state_cell(entry, _NOW, _STATE_COLORS_ALONE) == CellDisplay(
        text=expected_text, color=_EXAMPLE_COLOR[coloring_value]
    )


_EVERY_VALUE_COLORS = _config(
    state_colors={
        "PERMISSIONS": "h201",
        "END_OF_TURN": "h202",
        "COMPLETED": "h203",
        "FAILED": "h204",
        "INTERRUPTED": "h205",
        "WAITING": "h206",
        "RUNNING": "h207",
        "RUNNING_BACKGROUND": "h208",
        "DONE": "h209",
        "STOPPED": "h210",
    },
)


@pytest.mark.parametrize(
    ("entry", "expected_color"),
    (
        pytest.param(
            make_board_entry(state=_WAITING, waiting_reason=_PERMISSIONS, turn_end=_failed(timedelta(hours=1))),
            "h201",
            id="permissions-over-failed-over-waiting",
        ),
        pytest.param(
            make_board_entry(
                state=_WAITING, waiting_reason=WaitingReason.END_OF_TURN, turn_end=_failed(timedelta(hours=1))
            ),
            "h202",
            id="end-of-turn-over-failed",
        ),
        pytest.param(
            make_board_entry(state=_WAITING, turn_end=_interrupted(timedelta(hours=1))),
            "h205",
            id="interrupted-over-waiting",
        ),
        pytest.param(make_board_entry(state=_WAITING), "h206", id="waiting-alone"),
        pytest.param(
            make_board_entry(state=_DONE, turn_end=_completed(timedelta(hours=1))),
            "h203",
            id="completed-over-done",
        ),
        pytest.param(
            make_board_entry(state=_RUNNING_BACKGROUND, turn_end=_failed(timedelta(hours=1))),
            "h204",
            id="failed-over-running-background",
        ),
        pytest.param(
            make_board_entry(state=_RUNNING, waiting_reason=_PERMISSIONS),
            "h207",
            id="waiting-reason-ignored-off-waiting",
        ),
        pytest.param(
            make_board_entry(state=_STOPPED, waiting_reason=_PERMISSIONS, turn_end=_failed(timedelta(hours=1))),
            "h204",
            id="failed-over-a-stopped-agents-waiting-reason",
        ),
        pytest.param(make_board_entry(state=AgentLifecycleState.UNKNOWN), None, id="unconfigured-state"),
    ),
)
def test_state_cell_takes_the_waiting_reason_then_the_turn_end_kind_then_the_state_color(
    entry: AgentBoardEntry, expected_color: str | None
) -> None:
    assert compute_state_cell(entry, _NOW, _EVERY_VALUE_COLORS).color == expected_color


def test_a_value_configured_as_default_text_still_wins_over_the_values_after_it() -> None:
    colors = _config(state_colors={"FAILED": "", "STOPPED": "h244"})
    entry = make_board_entry(state=_STOPPED, turn_end=_failed(timedelta(hours=9), "rate_limit"))

    assert compute_state_cell(entry, _NOW, colors) == CellDisplay(text="STOPPED 9h · FAILED rate_limit")


def test_state_cell_with_no_turn_end_is_one_color_with_no_runs() -> None:
    entry = make_board_entry(state=_STOPPED, host_state=HostState.PAUSED)

    assert compute_state_cell(entry, _NOW, _EXAMPLE_COLORS) == CellDisplay(text="STOPPED · host PAUSED", color="h244")


@pytest.mark.parametrize(
    ("age", "expected_age", "age_color"),
    (
        pytest.param(timedelta(seconds=-30), "now", "h46", id="negative"),
        pytest.param(timedelta(seconds=0), "now", "h46", id="0-seconds"),
        pytest.param(timedelta(seconds=59), "now", "h46", id="59-seconds"),
        pytest.param(timedelta(seconds=60), "1m", "h34", id="60-seconds"),
        pytest.param(timedelta(minutes=59, seconds=59), "59m", "h34", id="59-minutes-59-seconds"),
        pytest.param(timedelta(minutes=60), "1h", "h214", id="60-minutes"),
        pytest.param(timedelta(hours=23, minutes=59, seconds=59), "23h", "h214", id="23-hours-59-minutes"),
        pytest.param(timedelta(hours=24), "1d", "h250", id="24-hours"),
        pytest.param(timedelta(days=6, hours=23, minutes=59), "6d", "h250", id="6-days-23-hours"),
        pytest.param(timedelta(days=7), "7d", "h240", id="7-days"),
        pytest.param(timedelta(days=400), "400d", "h240", id="400-days"),
    ),
)
def test_state_cell_colors_the_age_alone_by_its_band_and_keeps_the_rest_in_the_cells_color(
    age: timedelta, expected_age: str, age_color: str
) -> None:
    entry = make_board_entry(state=_STOPPED, turn_end=_failed(age, "rate_limit"))

    assert compute_state_cell(entry, _NOW, _EXAMPLE_COLORS) == CellDisplay(
        text=f"STOPPED {expected_age} · FAILED rate_limit",
        color="h160",
        runs=(
            CellRun(text="STOPPED ", color="h160"),
            CellRun(text=expected_age, color=age_color),
            CellRun(text=" · FAILED rate_limit", color="h160"),
        ),
    )


def test_state_cell_with_an_age_and_no_reason_ends_at_the_age() -> None:
    entry = make_board_entry(state=_WAITING, turn_end=_completed(timedelta(hours=2)))

    assert compute_state_cell(entry, _NOW, _AGE_COLORS_ALONE) == CellDisplay(
        text="WAITING 2h", runs=(CellRun(text="WAITING "), CellRun(text="2h", color="h214"))
    )


def test_state_cell_age_configured_as_default_text_is_a_run_in_the_default_text() -> None:
    colors = _config(state_colors={"FAILED": "h160"}, state_age_colors={"1d": ""})
    entry = make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=3)))

    assert compute_state_cell(entry, _NOW, colors) == CellDisplay(
        text="WAITING 3h · FAILED",
        color="h160",
        runs=(CellRun(text="WAITING ", color="h160"), CellRun(text="3h"), CellRun(text=" · FAILED", color="h160")),
    )


@pytest.mark.parametrize(
    ("state_age_colors", "age"),
    (
        pytest.param({"1h": "h34"}, timedelta(hours=3), id="past-every-bound-with-no-older"),
        pytest.param({"1d": "h160"}, timedelta(hours=3), id="band-in-the-cells-color"),
        pytest.param({"older": "h160"}, timedelta(hours=3), id="older-in-the-cells-color"),
    ),
)
def test_state_cell_whose_age_takes_the_cells_color_is_one_color_with_no_runs(
    state_age_colors: dict[str, str], age: timedelta
) -> None:
    colors = _config(state_colors={"FAILED": "h160"}, state_age_colors=state_age_colors)
    entry = make_board_entry(state=_WAITING, turn_end=_failed(age))

    assert compute_state_cell(entry, _NOW, colors) == CellDisplay(text="WAITING 3h · FAILED", color="h160")


_DEFAULT_CONFIG = make_state_cell_config()


@pytest.mark.parametrize(
    ("entry", "expected_text"),
    (
        pytest.param(
            make_board_entry(
                state=_RUNNING_BACKGROUND,
                turn_end=_completed(timedelta(minutes=40)),
                background_tasks=make_background_tasks(_SHELL, _SUBAGENT, _SHELL),
            ),
            "RUNNING_BACKGROUND 40m",
            id="no-background-task-kinds",
        ),
        pytest.param(
            make_board_entry(
                state=_WAITING, waiting_reason=_PERMISSIONS, turn_end=_failed(timedelta(minutes=5), "rate_limit")
            ),
            "WAITING 5m · PERMISSIONS · FAILED rate_limit",
            id="waiting-reason-then-turn-end",
        ),
        pytest.param(
            make_board_entry(
                state=_STOPPED, turn_end=_failed(timedelta(hours=9), "overloaded_error"), host_state=HostState.PAUSED
            ),
            "STOPPED 9h · FAILED overloaded_error · host PAUSED",
            id="turn-end-then-host-state",
        ),
    ),
)
def test_state_cell_by_default_shows_every_part_but_the_background_task_kinds(
    entry: AgentBoardEntry, expected_text: str
) -> None:
    assert compute_state_cell(entry, _NOW, _DEFAULT_CONFIG).text == expected_text


def test_state_cell_listing_background_tasks_counts_each_kind() -> None:
    entry = make_board_entry(
        state=_RUNNING_BACKGROUND,
        turn_end=_completed(timedelta(minutes=40)),
        background_tasks=make_background_tasks(_SCHEDULE, _SHELL, _SCHEDULE, _SUBAGENT, _SHELL, _SCHEDULE),
    )
    config = _config(state_cell_parts=("age", "waiting_reason", "turn_end", "host_state", "background_tasks"))

    assert compute_state_cell(entry, _NOW, config).text == "RUNNING_BACKGROUND 40m · 2 SHELL, 1 SUBAGENT, 3 SCHEDULE"


def test_state_cell_shows_its_reasons_in_the_order_listed() -> None:
    entry = make_board_entry(
        state=_WAITING, waiting_reason=_PERMISSIONS, turn_end=_failed(timedelta(minutes=5), "rate_limit")
    )
    config = _config(state_cell_parts=("age", "turn_end", "waiting_reason"))

    assert compute_state_cell(entry, _NOW, config).text == "WAITING 5m · FAILED rate_limit · PERMISSIONS"


@pytest.mark.parametrize(
    ("state_cell_parts", "expected_text"),
    (
        pytest.param(
            ("waiting_reason", "turn_end", "host_state"),
            "STOPPED · FAILED overloaded_error · host PAUSED",
            id="no-age",
        ),
        pytest.param(("age", "host_state"), "STOPPED 9h · host PAUSED", id="no-turn-end"),
        pytest.param(("age", "turn_end"), "STOPPED 9h · FAILED overloaded_error", id="no-host-state"),
        pytest.param((), "STOPPED", id="state-word-alone"),
    ),
)
def test_state_cell_never_shows_a_part_not_listed(state_cell_parts: tuple[str, ...], expected_text: str) -> None:
    entry = make_board_entry(
        state=_STOPPED, turn_end=_failed(timedelta(hours=9), "overloaded_error"), host_state=HostState.PAUSED
    )

    assert compute_state_cell(entry, _NOW, _config(state_cell_parts=state_cell_parts)).text == expected_text


def test_state_cell_without_its_age_is_one_color_whatever_the_age_colors() -> None:
    config = _config(
        state_cell_parts=("turn_end",), state_colors=EXAMPLE_STATE_COLORS, state_age_colors=EXAMPLE_STATE_AGE_COLORS
    )
    entry = make_board_entry(state=_WAITING, turn_end=_failed(timedelta(hours=3), "rate_limit"))

    assert compute_state_cell(entry, _NOW, config) == CellDisplay(text="WAITING · FAILED rate_limit", color="h160")


_PUBLISHED_NATIVE_TYPE = "rate_limit"
_PUBLISHED_VALUES: frozenset[str] = frozenset(
    member.value
    for published_enum in (AgentLifecycleState, WaitingReason, TurnEndKind, BackgroundTaskKind, HostState)
    for member in published_enum
)
_AGE_PATTERN = re.compile(r"now|[1-9][0-9]*[mhd]")
_COUNT_PATTERN = re.compile(r"[1-9][0-9]*")
# What the board itself adds to a cell around the published values.
_BOARD_WORDS: frozenset[str] = frozenset({"·", "host"})


def _every_published_combination() -> tuple[AgentBoardEntry, ...]:
    """One entry per combination of the values mngr can publish for an agent."""
    turn_ends = (
        None,
        *(
            TurnEnd(kind=kind, native_type=native_type, ended_at=_NOW - timedelta(hours=3))
            for kind in TurnEndKind
            for native_type in ("", _PUBLISHED_NATIVE_TYPE)
        ),
    )
    kind_mixes = ((), (_SHELL, _SHELL), tuple(BackgroundTaskKind))
    return tuple(
        make_board_entry(
            state=state,
            waiting_reason=waiting_reason,
            turn_end=turn_end,
            background_tasks=make_background_tasks(*kinds),
            host_state=host_state,
        )
        for state, waiting_reason, turn_end, kinds, host_state in itertools.product(
            AgentLifecycleState, (None, *WaitingReason), turn_ends, kind_mixes, (None, *HostState)
        )
    )


def _cell_words(cell: CellDisplay) -> list[str]:
    return cell.text.replace(",", " ").split()


def _is_published_or_added_by_the_board(word: str) -> bool:
    return (
        word in _PUBLISHED_VALUES
        or word == _PUBLISHED_NATIVE_TYPE
        or word in _BOARD_WORDS
        or _AGE_PATTERN.fullmatch(word) is not None
        or _COUNT_PATTERN.fullmatch(word) is not None
    )


def test_state_cell_holds_no_word_that_mngr_did_not_publish() -> None:
    for entry in _every_published_combination():
        cell = compute_state_cell(entry, _NOW, _EXAMPLE_COLORS)
        invented_words = [word for word in _cell_words(cell) if not _is_published_or_added_by_the_board(word)]
        assert invented_words == [], cell.text


def test_state_cell_reads_the_same_whatever_its_colors() -> None:
    for entry in _every_published_combination():
        uncolored = compute_state_cell(entry, _NOW, _NO_COLORS)
        colored = compute_state_cell(entry, _NOW, _EXAMPLE_COLORS)
        assert colored.text == uncolored.text


def test_with_state_cells_puts_each_entrys_state_cell_beside_its_other_cells() -> None:
    pr_cell = CellDisplay(text="#2531", url="https://github.com/org/repo/pull/2531")
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry(
                name="failed",
                state=_WAITING,
                turn_end=_failed(timedelta(hours=6), "rate_limit"),
                cells={"pr": pr_cell},
            ),
            make_board_entry(name="working", state=_RUNNING),
        )
    )

    shown = with_state_cells(snapshot, _NOW, _EXAMPLE_COLORS)

    assert [entry.cells for entry in shown.entries] == [
        {
            "pr": pr_cell,
            STATE_COLUMN: CellDisplay(
                text="WAITING 6h · FAILED rate_limit",
                color="h160",
                runs=(
                    CellRun(text="WAITING ", color="h160"),
                    CellRun(text="6h", color="h214"),
                    CellRun(text=" · FAILED rate_limit", color="h160"),
                ),
            ),
        },
        {STATE_COLUMN: CellDisplay(text="RUNNING", color="h40")},
    ]
    assert snapshot.entries[0].cells == {"pr": pr_cell}


def test_with_state_cells_ages_the_same_snapshot_with_the_clock() -> None:
    snapshot = make_board_snapshot(
        entries=(make_board_entry(state=_WAITING, turn_end=_completed(timedelta(minutes=59))),)
    )

    cell_texts = [
        with_state_cells(snapshot, now, _NO_COLORS).entries[0].cells[STATE_COLUMN].text
        for now in (_NOW, _NOW + timedelta(minutes=1), _NOW + timedelta(days=2))
    ]

    assert cell_texts == ["WAITING 59m", "WAITING 1h", "WAITING 2d"]
