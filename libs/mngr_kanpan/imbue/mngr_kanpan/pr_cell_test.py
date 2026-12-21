from datetime import datetime
from datetime import timezone
from typing import Any

import pytest

from imbue.mngr_kanpan.color_settings import KanpanColorSettingError
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import FIELD_CI
from imbue.mngr_kanpan.data_source import FIELD_PR
from imbue.mngr_kanpan.data_sources.github import CiField
from imbue.mngr_kanpan.data_sources.github import CiStatus
from imbue.mngr_kanpan.data_sources.github import PrColorKey
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.pr_cell import compile_pr_colors
from imbue.mngr_kanpan.pr_cell import with_pr_cells
from imbue.mngr_kanpan.testing import EXAMPLE_PR_COLORS
from imbue.mngr_kanpan.testing import make_additional_pr
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_board_snapshot
from imbue.mngr_kanpan.testing import make_pr_colors
from imbue.mngr_kanpan.testing import make_pr_field

_CREATED = datetime(2026, 12, 21, 9, 41, 0, tzinfo=timezone.utc)


def test_pr_colors_left_unset_compile_to_no_colors() -> None:
    assert compile_pr_colors(KanpanPluginConfig()) == {}


def test_each_pr_colors_key_colors_the_state_it_names() -> None:
    plugin_config = KanpanPluginConfig.model_construct(pr_colors=dict(EXAMPLE_PR_COLORS))

    assert compile_pr_colors(plugin_config) == {
        PrColorKey.OPEN: "h71",
        PrColorKey.DRAFT: "",
        PrColorKey.MERGED: "light magenta",
        PrColorKey.CLOSED: "dark red",
    }


@pytest.mark.parametrize(
    ("pr_colors", "expected_message"),
    (
        pytest.param(
            {"DRAFTED": "h71"},
            "plugins.kanpan.pr_colors has key 'DRAFTED', which is not a PR state; "
            "use one of OPEN, DRAFT, MERGED, CLOSED",
            id="unknown-key",
        ),
        pytest.param(
            {"merged": "h71"},
            "plugins.kanpan.pr_colors has key 'merged', which is not a PR state;",
            id="lowercase-key",
        ),
        pytest.param(
            {"MERGED": "purpel"},
            "plugins.kanpan.pr_colors.MERGED is 'purpel', which is not a color "
            "(Unrecognised color specification 'purpel' in foreground ('purpel')); use a 16-color name such as "
            "'light red', 'h0' to 'h255', '#rgb', 'g0' to 'g100', or '' for the default text color",
            id="unknown-color",
        ),
        pytest.param(
            {"OPEN": "h256"},
            "plugins.kanpan.pr_colors.OPEN is 'h256', which is not a color",
            id="palette-index-past-255",
        ),
        pytest.param({"CLOSED": 1}, "plugins.kanpan.pr_colors.CLOSED must be a string, got int", id="not-a-string"),
    ),
)
def test_compile_rejects_a_misconfigured_pr_colors_table_in_one_line(
    pr_colors: dict[str, Any], expected_message: str
) -> None:
    with pytest.raises(KanpanColorSettingError) as raised:
        make_pr_colors(pr_colors=pr_colors)

    assert str(raised.value).startswith(expected_message)
    assert "\n" not in str(raised.value)


def test_compile_rejects_a_pr_colors_value_that_is_not_a_table() -> None:
    with pytest.raises(KanpanColorSettingError, match="^plugins.kanpan.pr_colors must be a table, got str$"):
        make_pr_colors(pr_colors="h71")


def test_with_pr_cells_draws_each_entrys_prs_cell_in_the_configured_colors() -> None:
    pr = make_pr_field(
        number=100,
        state=PrState.MERGED,
        additional_prs=(make_additional_pr(101, is_draft=True), make_additional_pr(102, PrState.CLOSED)),
        created=_CREATED,
    )
    ci = CiField(status=CiStatus.SUCCESS, created=_CREATED)
    with_pr = make_board_entry(
        "with-pr", fields={FIELD_PR: pr, FIELD_CI: ci}, cells={FIELD_PR: pr.display(), FIELD_CI: ci.display()}
    )
    without_pr = make_board_entry("without-pr", cells={FIELD_CI: CellDisplay(text="success")})
    color_by_key = make_pr_colors(pr_colors=EXAMPLE_PR_COLORS)

    shown = with_pr_cells(make_board_snapshot(entries=(with_pr, without_pr)), color_by_key)

    shown_with_pr, shown_without_pr = shown.entries
    assert shown_with_pr.cells == {FIELD_PR: pr.display_in_colors(color_by_key), FIELD_CI: ci.display()}
    assert [run.color for run in shown_with_pr.cells[FIELD_PR].runs if run.url is not None] == [
        "light magenta",
        None,
        "dark red",
    ]
    assert shown_without_pr == without_pr
