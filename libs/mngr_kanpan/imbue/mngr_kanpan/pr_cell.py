from collections.abc import Mapping
from typing import Final

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr_kanpan.color_settings import parse_colors_by_key
from imbue.mngr_kanpan.data_source import FIELD_PR
from imbue.mngr_kanpan.data_sources.github import PrColorKey
from imbue.mngr_kanpan.data_sources.github import PrColumnField
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.terminal_colors import TerminalColor

_PR_COLORS_PATH: Final[str] = "plugins.kanpan.pr_colors"


@pure
def compile_pr_colors(plugin_config: KanpanPluginConfig) -> dict[PrColorKey, TerminalColor]:
    """The PRS cell's colors as `pr_colors` sets them, by the state each colors."""
    color_by_key = parse_colors_by_key(
        {} if plugin_config.pr_colors is None else plugin_config.pr_colors,
        _PR_COLORS_PATH,
        "a PR state",
        tuple(key.value for key in PrColorKey),
    )
    return {PrColorKey(key): color for key, color in color_by_key.items()}


@pure
def _with_pr_cell(entry: AgentBoardEntry, color_by_key: Mapping[PrColorKey, TerminalColor]) -> AgentBoardEntry:
    field = entry.fields.get(FIELD_PR)
    if not isinstance(field, PrColumnField):
        return entry
    return entry.model_copy_update(
        to_update(entry.field_ref().cells, {**entry.cells, FIELD_PR: field.display_in_colors(color_by_key)})
    )


@pure
def with_pr_cells(snapshot: BoardSnapshot, color_by_key: Mapping[PrColorKey, TerminalColor]) -> BoardSnapshot:
    """`snapshot` with each entry's PRS cell drawn in the colors `color_by_key` gives each PR's state."""
    entries = tuple(_with_pr_cell(entry, color_by_key) for entry in snapshot.entries)
    return snapshot.model_copy_update(to_update(snapshot.field_ref().entries, entries))
