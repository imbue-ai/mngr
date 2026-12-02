from collections.abc import Sequence
from typing import Any

from imbue.imbue_common.pure import pure
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.data_types import entries_shown_on_board
from imbue.mngr_kanpan.data_types import group_entries_by_section
from imbue.mngr_kanpan.primitives import SectionId


@pure
def board_snapshot_to_json(
    snapshot: BoardSnapshot,
    columns: Sequence[tuple[str, str]],
    sections: BoardSections,
) -> dict[str, Any]:
    """Build the structured JSON representation of a board snapshot.

    ``columns`` is the ordered ``(field_key, header)`` layout and ``sections``
    the resolved sections (both from ``tui.resolve_board_layout``). Each entry
    is dumped with ``model_dump(mode="json")``; its ``fields`` are ``SerializeAsAny``
    so the full typed payload (PR number, CI status, etc.) is preserved alongside
    the pre-rendered ``cells``.
    """
    sections_data = [
        {
            "section": section_id,
            "label": sections.section_by_id[section_id].label,
            "entries": [entry.model_dump(mode="json") for entry in entries],
        }
        for section_id, entries in group_entries_by_section(snapshot, sections.display_order)
    ]
    return {
        "columns": [{"key": key, "header": header} for key, header in columns],
        "sections": sections_data,
        "errors": list(snapshot.errors),
        "fetch_time_seconds": snapshot.fetch_time_seconds,
    }


@pure
def board_snapshot_to_jsonl_entries(
    snapshot: BoardSnapshot,
    section_order: Sequence[SectionId],
) -> list[dict[str, Any]]:
    """Flatten a board snapshot into one JSON object per agent entry.

    Entries are in board order: by section, then by the row sort within a section.
    Used for ``--format jsonl``, where each line is a self-contained agent record
    (it carries its own ``section``); the column and section-order metadata that
    JSON carries has no place in a flat stream.
    """
    return [entry.model_dump(mode="json") for entry in entries_shown_on_board(snapshot, section_order)]
