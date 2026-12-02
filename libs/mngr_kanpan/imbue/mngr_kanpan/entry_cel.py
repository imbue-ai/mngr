from collections.abc import Mapping
from typing import Any
from typing import Final

from imbue.imbue_common.pure import pure
from imbue.mngr.api.list import build_agent_cel_context
from imbue.mngr.utils.cel_utils import build_cel_context
from imbue.mngr.utils.cel_utils import with_tolerant_paths
from imbue.mngr_kanpan.data_types import AgentBoardEntry

# Board-entry keys holding one map per column: which columns exist depends on the
# configured data sources, and a column's payload shape depends on its kind.
_BOARD_COLUMN_ROOTS: Final[tuple[str, ...]] = ("fields", "cells")

# What the board adds to the agent's `--include` context for section rules and the row sort.
_BOARD_RULE_KEYS: Final[frozenset[str]] = frozenset({*_BOARD_COLUMN_ROOTS, "is_muted"})


@pure
def _board_column_tolerant_paths(cel_context: Mapping[str, Any]) -> tuple[tuple[str, ...], ...]:
    """Paths in `cel_context` under which a missing key evaluates False rather than raising.

    Each column root and, beneath it, every column the entry carries, so that an
    expression naming a member the column's payload does not have -- `fields.pr.state` on
    an agent whose PR fetch failed -- is false for that agent rather than an error.
    A root comes before its columns so the wrapped root is the one descended into.
    """
    return tuple(
        path
        for root in _BOARD_COLUMN_ROOTS
        for path in ((root,), *((root, str(column)) for column in cel_context[root]))
    )


@pure
def _with_tolerant_board_columns(entry_data: Mapping[str, Any]) -> dict[str, Any]:
    cel_context = build_cel_context(dict(entry_data))
    return with_tolerant_paths(cel_context, _board_column_tolerant_paths(cel_context))


@pure
def build_board_entry_cel_context(entry: AgentBoardEntry) -> dict[str, Any]:
    """CEL evaluation context for a header count: the entry's `--format json` shape."""
    return _with_tolerant_board_columns(entry.model_dump(mode="json"))


@pure
def build_section_rule_cel_context(entry: AgentBoardEntry) -> dict[str, Any]:
    """CEL evaluation context for section rules and the row sort.

    The agent as `mngr list --include` reads it, plus the board's `_BOARD_RULE_KEYS`.
    """
    return {
        **build_agent_cel_context(entry.agent),
        **_with_tolerant_board_columns(entry.model_dump(mode="json", include=set(_BOARD_RULE_KEYS))),
    }
