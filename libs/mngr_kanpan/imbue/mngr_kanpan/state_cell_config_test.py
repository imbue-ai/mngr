from datetime import timedelta
from typing import Any

import pytest

from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.color_settings import KanpanColorSettingError
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.state_cell_config import KanpanStateCellConfigError
from imbue.mngr_kanpan.state_cell_config import StateAgeBand
from imbue.mngr_kanpan.state_cell_config import StateCellColors
from imbue.mngr_kanpan.state_cell_config import StateCellConfig
from imbue.mngr_kanpan.state_cell_config import StateCellPart
from imbue.mngr_kanpan.state_cell_config import compile_state_cell_config
from imbue.mngr_kanpan.testing import make_state_cell_config


def _compile_colors(state_colors: dict[str, Any], state_age_colors: dict[str, Any]) -> StateCellColors:
    plugin_config = KanpanPluginConfig.model_construct(state_colors=state_colors, state_age_colors=state_age_colors)
    return compile_state_cell_config(plugin_config).colors


def test_settings_left_unset_compile_to_no_parts_and_no_colors() -> None:
    assert compile_state_cell_config(KanpanPluginConfig()) == StateCellConfig(parts=(), colors=StateCellColors())


@pytest.mark.parametrize(
    ("raw_parts", "expected_parts"),
    (
        pytest.param(
            ["age", "waiting_reason", "turn_end", "host_state", "background_tasks"],
            (
                StateCellPart.AGE,
                StateCellPart.WAITING_REASON,
                StateCellPart.TURN_END,
                StateCellPart.HOST_STATE,
                StateCellPart.BACKGROUND_TASKS,
            ),
            id="every-part",
        ),
        pytest.param(
            ["age", "background_tasks", "turn_end", "waiting_reason"],
            (StateCellPart.AGE, StateCellPart.BACKGROUND_TASKS, StateCellPart.TURN_END, StateCellPart.WAITING_REASON),
            id="reordered",
        ),
        pytest.param(["turn_end"], (StateCellPart.TURN_END,), id="one-part-and-no-age"),
        pytest.param([], (), id="state-word-alone"),
    ),
)
def test_state_cell_parts_are_the_parts_listed_in_the_order_listed(
    raw_parts: list[str], expected_parts: tuple[StateCellPart, ...]
) -> None:
    assert make_state_cell_config(state_cell_parts=raw_parts).parts == expected_parts


@pytest.mark.parametrize(
    ("raw_parts", "expected_message"),
    (
        pytest.param(
            ["age", "reason"],
            "plugins.kanpan.state_cell_parts lists 'reason', which is not a part; "
            "use one of age, waiting_reason, turn_end, host_state, background_tasks",
            id="unknown-name",
        ),
        pytest.param(
            ["AGE"], "plugins.kanpan.state_cell_parts lists 'AGE', which is not a part;", id="uppercase-name"
        ),
        pytest.param(
            ["background_task"],
            "plugins.kanpan.state_cell_parts lists 'background_task', which is not a part;",
            id="singular-name",
        ),
        pytest.param([1], "plugins.kanpan.state_cell_parts lists 1, which is not a part;", id="not-a-string"),
        pytest.param(
            ["age", "turn_end", "turn_end"],
            "plugins.kanpan.state_cell_parts lists 'turn_end' twice",
            id="repeated-name",
        ),
        pytest.param(["age", "age"], "plugins.kanpan.state_cell_parts lists 'age' twice", id="repeated-age"),
        pytest.param(
            ["waiting_reason", "turn_end", "age"],
            "plugins.kanpan.state_cell_parts lists 'age' after 'turn_end'; "
            "the age is the word right after the state, so list it first",
            id="age-after-another-part",
        ),
        pytest.param("age", "plugins.kanpan.state_cell_parts must be a list, got str", id="string-not-list"),
        pytest.param({"age": True}, "plugins.kanpan.state_cell_parts must be a list, got dict", id="table-not-list"),
    ),
)
def test_compile_rejects_misconfigured_state_cell_parts_in_one_line(raw_parts: Any, expected_message: str) -> None:
    with pytest.raises(KanpanStateCellConfigError) as raised:
        make_state_cell_config(state_cell_parts=raw_parts)

    assert str(raised.value).startswith(expected_message)
    assert "\n" not in str(raised.value)


def test_each_state_colors_key_colors_the_published_value_it_names() -> None:
    colors = _compile_colors(
        {
            "PERMISSIONS": "h220",
            "END_OF_TURN": "",
            "FAILED": "h160",
            "COMPLETED": "dark green",
            "DONE": "h160",
            "RUNNING": "h40",
            "STOPPED": "h244",
        },
        {},
    )

    assert colors == StateCellColors(
        color_by_waiting_reason={WaitingReason.PERMISSIONS: "h220", WaitingReason.END_OF_TURN: ""},
        color_by_turn_end_kind={TurnEndKind.FAILED: "h160", TurnEndKind.COMPLETED: "dark green"},
        color_by_state={
            AgentLifecycleState.DONE: "h160",
            AgentLifecycleState.RUNNING: "h40",
            AgentLifecycleState.STOPPED: "h244",
        },
    )


def test_state_age_colors_bounds_read_as_minutes_hours_and_days_with_older_past_the_last() -> None:
    colors = _compile_colors({}, {"1m": "h46", "1h": "h34", "90m": "h40", "1d": "h214", "7d": "h250", "older": "h240"})

    assert colors == StateCellColors(
        age_bands=(
            StateAgeBand(upper_bound=timedelta(minutes=1), color="h46"),
            StateAgeBand(upper_bound=timedelta(hours=1), color="h34"),
            StateAgeBand(upper_bound=timedelta(minutes=90), color="h40"),
            StateAgeBand(upper_bound=timedelta(days=1), color="h214"),
            StateAgeBand(upper_bound=timedelta(days=7), color="h250"),
        ),
        older_age_color="h240",
    )


def test_older_may_come_first_and_stand_alone() -> None:
    assert _compile_colors({}, {"older": "h240"}) == StateCellColors(older_age_color="h240")


@pytest.mark.parametrize(
    "color",
    (
        pytest.param("h40", id="palette-index"),
        pytest.param("h255", id="last-palette-index"),
        pytest.param("#f80", id="rgb"),
        pytest.param("#ff8800", id="rgb-six-digits"),
        pytest.param("g50", id="gray-percentage"),
        pytest.param("light red", id="sixteen-color-name"),
        pytest.param("yellow,bold", id="name-with-setting"),
        pytest.param("", id="default-text"),
    ),
)
def test_a_color_may_be_anything_urwid_draws(color: str) -> None:
    colors = _compile_colors({"RUNNING": color}, {"1h": color})

    assert colors.color_by_state == {AgentLifecycleState.RUNNING: color}
    assert colors.age_bands == (StateAgeBand(upper_bound=timedelta(hours=1), color=color),)


@pytest.mark.parametrize(
    ("state_colors", "state_age_colors", "expected_message"),
    (
        pytest.param(
            {"RUNNNING": "h40"},
            {},
            "plugins.kanpan.state_colors has key 'RUNNNING', which is not a waiting_reason, turn_end kind or state; "
            "use one of PERMISSIONS, END_OF_TURN, COMPLETED, FAILED, INTERRUPTED, STOPPED, RUNNING, "
            "RUNNING_BACKGROUND, WAITING, REPLACED, RUNNING_UNKNOWN_AGENT_TYPE, DONE, UNKNOWN",
            id="unknown-key",
        ),
        pytest.param(
            {"running": "h40"},
            {},
            "plugins.kanpan.state_colors has key 'running', which is not",
            id="lowercase-key",
        ),
        pytest.param(
            {"SHELL": "h40"},
            {},
            "plugins.kanpan.state_colors has key 'SHELL', which is not",
            id="background-task-kind",
        ),
        pytest.param(
            {"RUNNING": "grean"},
            {},
            "plugins.kanpan.state_colors.RUNNING is 'grean', which is not a color "
            "(Unrecognised color specification 'grean' in foreground ('grean')); use a 16-color name such as "
            "'light red', 'h0' to 'h255', '#rgb', 'g0' to 'g100', or '' for the default text color",
            id="unknown-color",
        ),
        pytest.param(
            {"RUNNING": "h256"},
            {},
            "plugins.kanpan.state_colors.RUNNING is 'h256', which is not a color",
            id="palette-index-past-255",
        ),
        pytest.param(
            {"RUNNING": "h40,dark red"},
            {},
            "plugins.kanpan.state_colors.RUNNING is 'h40,dark red', which is not a color",
            id="two-colors",
        ),
        pytest.param(
            {"RUNNING": 40},
            {},
            "plugins.kanpan.state_colors.RUNNING must be a string, got int",
            id="color-not-a-string",
        ),
        pytest.param(
            {},
            {"1w": "h46"},
            "plugins.kanpan.state_age_colors has key '1w', which is neither a positive age bound such as "
            "'30m', '6h' or '7d' nor 'older'",
            id="unknown-unit",
        ),
        pytest.param(
            {}, {"0m": "h46"}, "plugins.kanpan.state_age_colors has key '0m', which is neither", id="zero-bound"
        ),
        pytest.param(
            {},
            {"1.5h": "h46"},
            "plugins.kanpan.state_age_colors has key '1.5h', which is neither",
            id="fractional-bound",
        ),
        pytest.param(
            {}, {"h": "h46"}, "plugins.kanpan.state_age_colors has key 'h', which is neither", id="unit-alone"
        ),
        pytest.param(
            {},
            {"OLDER": "h46"},
            "plugins.kanpan.state_age_colors has key 'OLDER', which is neither",
            id="uppercase-older",
        ),
        pytest.param(
            {},
            {"1d": "h214", "1h": "h34"},
            "plugins.kanpan.state_age_colors lists '1h' after '1d'; list the bounds in increasing order",
            id="bounds-decreasing",
        ),
        pytest.param(
            {},
            {"1h": "h34", "60m": "h40"},
            "plugins.kanpan.state_age_colors lists '60m' after '1h'; list the bounds in increasing order",
            id="bounds-equal",
        ),
        pytest.param(
            {},
            {"1h": "h34", "older": "h240", "30m": "h46"},
            "plugins.kanpan.state_age_colors lists '30m' after '1h'",
            id="bounds-decreasing-across-older",
        ),
        pytest.param(
            {},
            {"older": "dim"},
            "plugins.kanpan.state_age_colors.older is 'dim', which is not a color",
            id="older-not-a-color",
        ),
        pytest.param(
            {},
            {"1h": True},
            "plugins.kanpan.state_age_colors.1h must be a string, got bool",
            id="age-color-not-a-string",
        ),
    ),
)
def test_compile_rejects_a_misconfigured_table_in_one_line(
    state_colors: dict[str, Any], state_age_colors: dict[str, Any], expected_message: str
) -> None:
    with pytest.raises(KanpanConfigError) as raised:
        _compile_colors(state_colors, state_age_colors)

    assert str(raised.value).startswith(expected_message)
    assert "\n" not in str(raised.value)


@pytest.mark.parametrize(
    ("raw_config", "expected_message"),
    (
        pytest.param({"state_colors": "h40"}, "plugins.kanpan.state_colors must be a table, got str", id="colors"),
        pytest.param(
            {"state_age_colors": ["h46"]}, "plugins.kanpan.state_age_colors must be a table, got list", id="ages"
        ),
    ),
)
def test_compile_rejects_a_colors_table_that_is_not_a_table(raw_config: dict[str, Any], expected_message: str) -> None:
    with pytest.raises(KanpanColorSettingError, match=f"^{expected_message}$"):
        make_state_cell_config(**raw_config)
