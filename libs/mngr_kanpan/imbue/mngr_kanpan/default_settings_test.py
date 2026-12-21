from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Any

import pytest

from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr_kanpan.data_sources.github import PrColorKey
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.default_settings import KanpanDefaultSettingsError
from imbue.mngr_kanpan.default_settings import _layer_setting
from imbue.mngr_kanpan.default_settings import apply_default_settings
from imbue.mngr_kanpan.default_settings import parse_default_settings
from imbue.mngr_kanpan.sections import resolve_board_sections
from imbue.mngr_kanpan.state_cell import compute_state_cell
from imbue.mngr_kanpan.state_cell_config import StateAgeBand
from imbue.mngr_kanpan.state_cell_config import StateCellColors
from imbue.mngr_kanpan.state_cell_config import StateCellConfig
from imbue.mngr_kanpan.state_cell_config import StateCellPart
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_pr_colors
from imbue.mngr_kanpan.testing import make_pr_field
from imbue.mngr_kanpan.testing import make_state_cell_config

_SHIPPED_PARTS = (StateCellPart.AGE, StateCellPart.WAITING_REASON, StateCellPart.TURN_END, StateCellPart.HOST_STATE)
_NOW = datetime(2026, 11, 24, 9, 41, 0, tzinfo=timezone.utc)


def test_without_user_settings_the_state_cell_takes_the_shipped_parts_and_todays_colors() -> None:
    assert make_state_cell_config() == StateCellConfig(
        parts=_SHIPPED_PARTS,
        colors=StateCellColors(
            color_by_state={AgentLifecycleState.RUNNING: "light green", AgentLifecycleState.WAITING: "light magenta"}
        ),
    )


def test_a_user_color_replaces_the_shipped_color_for_its_key_and_keeps_the_others() -> None:
    config = make_state_cell_config(state_colors={"RUNNING": "h40", "FAILED": "h160"})

    assert config.colors.color_by_state == {
        AgentLifecycleState.RUNNING: "h40",
        AgentLifecycleState.WAITING: "light magenta",
    }
    assert config.colors.color_by_turn_end_kind == {TurnEndKind.FAILED: "h160"}
    assert config.parts == _SHIPPED_PARTS


def test_an_empty_user_color_clears_the_shipped_color() -> None:
    config = make_state_cell_config(state_colors={"WAITING": ""})

    assert compute_state_cell(make_board_entry(state=AgentLifecycleState.WAITING), _NOW, config).color is None
    assert compute_state_cell(make_board_entry(state=AgentLifecycleState.RUNNING), _NOW, config).color == (
        "light green"
    )


@pytest.mark.parametrize(
    ("state_cell_parts", "expected_parts"),
    (
        pytest.param(["background_tasks"], (StateCellPart.BACKGROUND_TASKS,), id="other-parts"),
        pytest.param([], (), id="empty"),
    ),
)
def test_a_user_state_cell_parts_list_replaces_the_shipped_list_whole(
    state_cell_parts: list[str], expected_parts: tuple[StateCellPart, ...]
) -> None:
    assert make_state_cell_config(state_cell_parts=state_cell_parts).parts == expected_parts


def test_user_state_age_colors_apply_as_set_alongside_the_shipped_state_colors() -> None:
    config = make_state_cell_config(state_age_colors={"1h": "h34", "older": "h240"})

    assert config.colors == StateCellColors(
        color_by_state={AgentLifecycleState.RUNNING: "light green", AgentLifecycleState.WAITING: "light magenta"},
        age_bands=(StateAgeBand(upper_bound=timedelta(hours=1), color="h34"),),
        older_age_color="h240",
    )


def test_without_user_settings_open_merged_and_closed_prs_take_their_shipped_colors() -> None:
    assert make_pr_colors() == {PrColorKey.OPEN: "h71", PrColorKey.MERGED: "h135", PrColorKey.CLOSED: "h167"}


def test_a_user_pr_color_replaces_the_shipped_color_for_its_key_and_keeps_the_others() -> None:
    assert make_pr_colors(pr_colors={"DRAFT": "h244", "CLOSED": "dark red"}) == {
        PrColorKey.OPEN: "h71",
        PrColorKey.DRAFT: "h244",
        PrColorKey.MERGED: "h135",
        PrColorKey.CLOSED: "dark red",
    }


def test_an_empty_user_pr_color_clears_the_shipped_color() -> None:
    color_by_key = make_pr_colors(pr_colors={"MERGED": ""})

    merged_pr = make_pr_field(number=7, state=PrState.MERGED, created=_NOW)
    closed_pr = make_pr_field(number=8, state=PrState.CLOSED, created=_NOW)
    assert merged_pr.display_in_colors(color_by_key).color is None
    assert closed_pr.display_in_colors(color_by_key).color == "h167"


@pytest.mark.parametrize(
    ("user_value", "expected_value"),
    (
        pytest.param(None, "{total} agents", id="unset-takes-the-default"),
        pytest.param("{total} here", "{total} here", id="set-replaces-the-default"),
    ),
)
def test_any_setting_the_default_settings_set_is_layered_under_the_users(
    user_value: str | None, expected_value: str
) -> None:
    user_config = KanpanPluginConfig.model_construct(header_status=user_value, refresh_interval_seconds=37.0)

    layered = apply_default_settings(user_config, {"header_status": "{total} agents"})

    assert layered.header_status == expected_value
    assert layered.refresh_interval_seconds == 37.0


_DEFAULT_DONE_SECTION: dict[str, Any] = {"id": "DONE", "title": "Done", "when": "true"}
_USER_WORKING_SECTION: dict[str, Any] = {"id": "WORKING", "title": "Working", "when": 'state == "RUNNING"'}


@pytest.mark.parametrize(
    ("user_sections", "user_section_order", "expected_sections", "expected_section_order"),
    (
        pytest.param(None, None, [_DEFAULT_DONE_SECTION], ["DONE"], id="neither-set-takes-both-defaults"),
        pytest.param([_USER_WORKING_SECTION], None, [_USER_WORKING_SECTION], None, id="sections-set-drops-the-order"),
        pytest.param([], None, [], None, id="empty-sections-set-drops-the-order"),
        pytest.param(
            [_USER_WORKING_SECTION],
            ["OTHER", "WORKING"],
            [_USER_WORKING_SECTION],
            ["OTHER", "WORKING"],
            id="both-set-keeps-both",
        ),
        pytest.param(
            None, ["OTHER", "DONE"], [_DEFAULT_DONE_SECTION], ["OTHER", "DONE"], id="order-set-keeps-sections"
        ),
    ),
)
def test_the_default_section_order_travels_with_the_default_sections(
    user_sections: list[dict[str, Any]] | None,
    user_section_order: list[str] | None,
    expected_sections: list[dict[str, Any]],
    expected_section_order: list[str] | None,
) -> None:
    user_config = KanpanPluginConfig.model_construct(sections=user_sections, section_order=user_section_order)

    layered = apply_default_settings(user_config, {"sections": [_DEFAULT_DONE_SECTION], "section_order": ["DONE"]})

    assert layered.sections == expected_sections
    assert layered.section_order == expected_section_order


def test_default_settings_whose_section_order_names_an_unknown_section_fail_with_a_one_line_error() -> None:
    default_settings = parse_default_settings(
        "[plugins.kanpan]\n"
        'section_order = ["DONE", "DOEN"]\n'
        "[[plugins.kanpan.sections]]\n"
        'id = "DONE"\n'
        'title = "Done"\n'
        'when = "true"\n'
    )

    with pytest.raises(KanpanConfigError) as raised:
        resolve_board_sections(apply_default_settings(KanpanPluginConfig(), default_settings))

    assert str(raised.value).startswith("plugins.kanpan.section_order names 'DOEN', which is not a section")
    assert "\n" not in str(raised.value)


def test_tables_merge_key_by_key_at_every_depth() -> None:
    default_value = {"a": {"x": "1", "y": "2"}, "b": "3"}
    user_value = {"a": {"y": "20", "z": "30"}, "c": "4"}

    assert _layer_setting(default_value, user_value) == {"a": {"x": "1", "y": "20", "z": "30"}, "b": "3", "c": "4"}


@pytest.mark.parametrize(
    ("default_settings_text", "expected_message"),
    (
        pytest.param(
            "[plugins.kanpan\n",
            "kanpan's default settings (default_settings.toml) are not valid TOML: ",
            id="not-toml",
        ),
        pytest.param(
            "[plugins.other]\nenabled = true\n",
            "kanpan's default settings (default_settings.toml) must hold a [plugins.kanpan] table alone",
            id="no-kanpan-table",
        ),
        pytest.param(
            "prefix = 'x-'\n[plugins.kanpan]\nheader_status = '{total}'\n",
            "kanpan's default settings (default_settings.toml) must hold a [plugins.kanpan] table alone",
            id="mngr-setting-beside-it",
        ),
        pytest.param(
            "[plugins]\nkanpan = 'h40'\n",
            "kanpan's default settings (default_settings.toml) must hold a [plugins.kanpan] table alone",
            id="kanpan-not-a-table",
        ),
        pytest.param(
            "[plugins.kanpan]\nstate_colours = {RUNNING = 'h40'}\n",
            "kanpan's default settings (default_settings.toml) set plugins.kanpan.state_colours, "
            "which is not a kanpan setting",
            id="unknown-setting",
        ),
        pytest.param(
            "[plugins.kanpan]\nrefresh_interval_seconds = 120.0\n",
            "kanpan's default settings (default_settings.toml) set plugins.kanpan.refresh_interval_seconds, "
            "which has a default in code; a setting the file sets must default to None there",
            id="setting-with-a-code-default",
        ),
    ),
)
def test_a_corrupt_default_settings_file_fails_with_a_one_line_error(
    default_settings_text: str, expected_message: str
) -> None:
    with pytest.raises(KanpanDefaultSettingsError) as raised:
        parse_default_settings(default_settings_text)

    assert str(raised.value).startswith(expected_message)
    assert "\n" not in str(raised.value)
