from collections.abc import Sequence
from functools import cache
from typing import Any
from typing import Final

from celpy.evaluation import CELEvalError
from loguru import logger
from pydantic import Field
from pydantic import TypeAdapter
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import AgentName
from imbue.mngr.utils.cel_utils import compile_cel_filters
from imbue.mngr.utils.cel_utils import compile_cel_sort_keys
from imbue.mngr.utils.cel_utils import is_tolerant_miss
from imbue.mngr.utils.cel_utils import sort_by_cel_keys
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSectionConfig
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.data_types import OTHER_SECTION_ID
from imbue.mngr_kanpan.data_types import SectionRule
from imbue.mngr_kanpan.default_settings import layer_over_default_settings
from imbue.mngr_kanpan.entry_cel import build_section_rule_cel_context
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.terminal_colors import InvalidTerminalColorError
from imbue.mngr_kanpan.terminal_colors import TERMINAL_COLOR_FORMS

_SECTIONS_PATH: Final[str] = "plugins.kanpan.sections"
_SECTION_ORDER_PATH: Final[str] = "plugins.kanpan.section_order"
_SORT_PATH: Final[str] = "plugins.kanpan.sort"

# The row sort when `sort` is unset: `mngr list --sort`'s default.
DEFAULT_SORT: Final[str] = "create_time"

OTHER_SECTION: Final[BoardSectionConfig] = BoardSectionConfig(
    id=OTHER_SECTION_ID, title="Other", subtitle="no section matched", when="true"
)

_SECTIONS_ADAPTER: Final[TypeAdapter[list[BoardSectionConfig]]] = TypeAdapter(list[BoardSectionConfig])
_SECTION_ORDER_ADAPTER: Final[TypeAdapter[list[SectionId]]] = TypeAdapter(list[SectionId])
_SORT_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(str)


class _RuleFailure(FrozenModel):
    """A section rule that could not be evaluated for one agent."""

    section_id: SectionId = Field(description="Section whose rule failed")
    agent_name: AgentName = Field(description="Agent it failed for")
    error: str = Field(description="The evaluation error")


class _SectionPlacement(FrozenModel):
    """The section an agent goes into, and the rules that failed for it on the way."""

    section_id: SectionId = Field(description="The first section whose rule holds for the agent, or OTHER")
    failures: tuple[_RuleFailure, ...] = Field(description="Rules ahead of that section that could not be evaluated")


@pure
def _setting_location(path: str, location: Sequence[int | str]) -> str:
    """A setting's path with a pydantic error location appended, e.g. ``plugins.kanpan.sections[1].title``."""
    return path + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in location)


@pure
def _describe_validation_error(path: str, error: ValidationError) -> str:
    """The first problem pydantic found in the setting at `path`, on one line."""
    details = error.errors()[0]
    location = details["loc"]
    cause = details.get("ctx", {}).get("error")
    if details["type"] == "missing":
        return f"{_setting_location(path, location)} is missing"
    elif details["type"] == "extra_forbidden":
        return f"{_setting_location(path, location[:-1])} has unknown key {location[-1]!r}"
    elif isinstance(cause, InvalidTerminalColorError):
        return (
            f"{_setting_location(path, location)} is {details['input']!r}, which is not a color ({cause}); "
            f"use {TERMINAL_COLOR_FORMS}"
        )
    else:
        reason = details["msg"] if cause is None else str(cause)
        return f"{_setting_location(path, location)} is {details['input']!r}: {reason}"


@pure
def _parse_sections(raw_sections: Any) -> tuple[BoardSectionConfig, ...]:
    """Validate the `sections` config, which arrives unvalidated from the TOML loader."""
    try:
        sections = tuple(_SECTIONS_ADAPTER.validate_python(raw_sections))
    except ValidationError as e:
        raise KanpanConfigError(_describe_validation_error(_SECTIONS_PATH, e)) from e
    for index, section in enumerate(sections):
        if section.id == OTHER_SECTION_ID:
            raise KanpanConfigError(
                f"{_SECTIONS_PATH}[{index}].id is {OTHER_SECTION_ID!r}, the section for agents no rule matches; "
                'give a catch-all section (when = "true") another id to title them yourself'
            )
        if section.id in (earlier.id for earlier in sections[:index]):
            raise KanpanConfigError(f"{_SECTIONS_PATH}[{index}].id is {section.id!r}, which an earlier section has")
    return sections


@pure
def _compile_section_rule(index: int, section: BoardSectionConfig) -> SectionRule:
    try:
        compiled_includes, _unused_excludes = compile_cel_filters([section.when], [])
    except MngrError as e:
        raise KanpanConfigError(f"{_SECTIONS_PATH}[{index}].when is {section.when!r}, which is not valid CEL") from e
    return SectionRule(section_id=section.id, program=compiled_includes[0])


@pure
def _parse_section_order(raw_section_order: Any, known_ids: Sequence[SectionId]) -> tuple[SectionId, ...]:
    """Validate `section_order` against the sections that exist."""
    try:
        section_order = tuple(_SECTION_ORDER_ADAPTER.validate_python(raw_section_order))
    except ValidationError as e:
        raise KanpanConfigError(_describe_validation_error(_SECTION_ORDER_PATH, e)) from e
    for index, section_id in enumerate(section_order):
        if section_id not in known_ids:
            raise KanpanConfigError(
                f"{_SECTION_ORDER_PATH} names {section_id!r}, which is not a section; "
                f"the sections are {', '.join(known_ids)}"
            )
        if section_id in section_order[:index]:
            raise KanpanConfigError(f"{_SECTION_ORDER_PATH} lists {section_id!r} twice")
    return section_order


@pure
def _compile_sort(raw_sort: Any) -> tuple[tuple[Any, bool], ...]:
    """The row sort's compiled keys, from a `mngr list --sort` expression."""
    try:
        sort = _SORT_ADAPTER.validate_python(raw_sort)
    except ValidationError as e:
        raise KanpanConfigError(_describe_validation_error(_SORT_PATH, e)) from e
    try:
        return tuple(compile_cel_sort_keys(sort))
    except MngrError as e:
        raise KanpanConfigError(
            f"{_SORT_PATH} is {sort!r}, which is not a valid sort: {str(e).splitlines()[0]}"
        ) from e


@pure
def resolve_board_sections(plugin_config: KanpanPluginConfig) -> BoardSections:
    """The board's sections, their matching priority and display order, and the row sort, as config sets them.

    Raises KanpanConfigError on a misconfigured `sections`, `section_order` or `sort`.
    """
    defined = () if plugin_config.sections is None else _parse_sections(plugin_config.sections)
    rules = tuple(_compile_section_rule(index, section) for index, section in enumerate(defined))
    written_order = tuple(rule.section_id for rule in rules)
    listed = (
        written_order
        if plugin_config.section_order is None
        else _parse_section_order(plugin_config.section_order, (*written_order, OTHER_SECTION_ID))
    )
    return BoardSections(
        rules=rules,
        display_order=listed if OTHER_SECTION_ID in listed else (*listed, OTHER_SECTION_ID),
        section_by_id={section.id: section for section in (*defined, OTHER_SECTION)},
        sort_keys=_compile_sort(DEFAULT_SORT if plugin_config.sort is None else plugin_config.sort),
    )


@cache
def default_board_sections() -> BoardSections:
    """The sections and sort the board uses when the user sets none of `sections`, `section_order` and `sort`."""
    return resolve_board_sections(layer_over_default_settings(KanpanPluginConfig()))


def _place_in_section(
    entry: AgentBoardEntry, cel_context: dict[str, Any], rules: Sequence[SectionRule]
) -> _SectionPlacement:
    """The first section whose rule holds for `entry`; a rule that cannot be evaluated for it does not hold."""
    failures: list[_RuleFailure] = []
    for rule in rules:
        try:
            is_holding = bool(rule.program.evaluate(cel_context))
        except (CELEvalError, TypeError) as e:
            if not is_tolerant_miss(e):
                failures.append(_RuleFailure(section_id=rule.section_id, agent_name=entry.name, error=str(e)))
            continue
        if is_holding:
            return _SectionPlacement(section_id=rule.section_id, failures=tuple(failures))
    return _SectionPlacement(section_id=OTHER_SECTION_ID, failures=tuple(failures))


def _warn_once_per_failing_rule(failures: Sequence[_RuleFailure]) -> None:
    failures_by_section_id: dict[SectionId, list[_RuleFailure]] = {}
    for failure in failures:
        failures_by_section_id.setdefault(failure.section_id, []).append(failure)
    for section_id, section_failures in failures_by_section_id.items():
        logger.warning(
            "Section {!r} could not evaluate its `when` for {} agent(s), which are not in it; for {}: {}",
            section_id,
            len(section_failures),
            section_failures[0].agent_name,
            section_failures[0].error,
        )


@pure
def _name_order_key(entry: AgentBoardEntry) -> tuple[str, str, str]:
    return (entry.name, entry.host_id, entry.agent_id)


def arrange_board_entries(snapshot: BoardSnapshot, sections: BoardSections) -> BoardSnapshot:
    """`snapshot` with each entry in its section and the entries in sort order, rows it ranks equal in name order.

    A rule that cannot be evaluated for an agent does not hold for it, and is logged once per pass.
    """
    entries_in_name_order = sorted(snapshot.entries, key=_name_order_key)
    cel_contexts = [build_section_rule_cel_context(entry) for entry in entries_in_name_order]
    placements = [
        _place_in_section(entry, cel_context, sections.rules)
        for entry, cel_context in zip(entries_in_name_order, cel_contexts, strict=True)
    ]
    _warn_once_per_failing_rule([failure for placement in placements for failure in placement.failures])
    placed_entries = [
        entry.model_copy_update(to_update(entry.field_ref().section, placement.section_id))
        for entry, placement in zip(entries_in_name_order, placements, strict=True)
    ]
    sorted_entries = sort_by_cel_keys(placed_entries, cel_contexts, sections.sort_keys)
    return snapshot.model_copy_update(to_update(snapshot.field_ref().entries, tuple(sorted_entries)))
