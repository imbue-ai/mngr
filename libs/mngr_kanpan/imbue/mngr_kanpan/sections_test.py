from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Any

import pytest

from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_kanpan.data_source import FIELD_CI
from imbue.mngr_kanpan.data_source import FIELD_PR
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_sources.github import CiField
from imbue.mngr_kanpan.data_sources.github import CiStatus
from imbue.mngr_kanpan.data_sources.github import CreatePrUrlField
from imbue.mngr_kanpan.data_sources.github import PrFetchFailedField
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import KanpanConfigError
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.data_types import OTHER_SECTION_ID
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.sections import arrange_board_entries
from imbue.mngr_kanpan.sections import default_board_sections
from imbue.mngr_kanpan.sections import resolve_board_sections
from imbue.mngr_kanpan.testing import make_background_tasks
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_board_sections
from imbue.mngr_kanpan.testing import make_board_snapshot
from imbue.mngr_kanpan.testing import make_pr_field

_WORKING_SECTION: dict[str, Any] = {"id": "WORKING", "title": "Working", "when": 'state == "RUNNING"'}
_MNGR_SECTION: dict[str, Any] = {"id": "MNGR", "title": "mngr", "when": 'labels.project == "mngr"', "color": "h40"}
_SHIPPED_MUTED_SECTION: dict[str, Any] = {"id": "MUTED", "title": "Muted", "when": "is_muted"}
_SHIPPED_MERGED_SECTION: dict[str, Any] = {"id": "PR_MERGED", "title": "Done", "when": 'fields.pr.state == "MERGED"'}
_SHIPPED_MATCHING_ORDER: tuple[str, ...] = (
    "MUTED",
    "PRS_FAILED",
    "PR_MERGED",
    "PR_CLOSED",
    "PR_DRAFT",
    "PR_BEING_REVIEWED",
    "STILL_COOKING",
)
_SORT_EPOCH = datetime(2026, 3, 1, tzinfo=timezone.utc)


def _arranged(sections: BoardSections, *entries: AgentBoardEntry) -> tuple[AgentBoardEntry, ...]:
    return arrange_board_entries(make_board_snapshot(entries), sections).entries


def _section_of(entry: AgentBoardEntry, sections: BoardSections) -> SectionId:
    return _arranged(sections, entry)[0].section


def _open_pr_with_ci(ci_status: CiStatus) -> dict[str, FieldValue]:
    return {
        FIELD_PR: make_pr_field(created=datetime(2026, 1, 1, 0, 0, 5, tzinfo=timezone.utc)),
        FIELD_CI: CiField(status=ci_status, created=datetime(2026, 1, 1, 0, 0, 6, tzinfo=timezone.utc)),
    }


@pytest.mark.parametrize(
    ("fields", "is_muted", "expected"),
    [
        pytest.param({}, False, "STILL_COOKING", id="no-pr"),
        pytest.param(
            {
                FIELD_PR: CreatePrUrlField(
                    url="https://github.com/org/repo/compare/b",
                    created=datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
                )
            },
            False,
            "STILL_COOKING",
            id="pushable-branch-without-pr",
        ),
        pytest.param(
            {FIELD_PR: make_pr_field(is_draft=True, created=datetime(2026, 1, 1, 0, 0, 2, tzinfo=timezone.utc))},
            False,
            "PR_DRAFT",
            id="draft-pr",
        ),
        pytest.param(
            {
                FIELD_PR: make_pr_field(
                    state=PrState.MERGED, created=datetime(2026, 1, 1, 0, 0, 3, tzinfo=timezone.utc)
                )
            },
            False,
            "PR_MERGED",
            id="merged-pr",
        ),
        pytest.param(
            {
                FIELD_PR: make_pr_field(
                    state=PrState.CLOSED, is_draft=True, created=datetime(2026, 1, 1, 0, 0, 4, tzinfo=timezone.utc)
                )
            },
            False,
            "PR_CLOSED",
            id="closed-draft-pr",
        ),
        *(
            pytest.param(_open_pr_with_ci(ci_status), False, "PR_BEING_REVIEWED", id=f"open-pr-ci-{ci_status}")
            for ci_status in (CiStatus.SUCCESS, CiStatus.FAILURE, CiStatus.PENDING, CiStatus.UNKNOWN)
        ),
        pytest.param(
            {
                FIELD_PR: PrFetchFailedField(
                    repo="org/repo", created=datetime(2026, 1, 1, 0, 0, 7, tzinfo=timezone.utc)
                )
            },
            False,
            "PRS_FAILED",
            id="pr-fetch-failed",
        ),
        pytest.param(
            {
                FIELD_PR: make_pr_field(
                    state=PrState.MERGED, created=datetime(2026, 1, 1, 0, 0, 8, tzinfo=timezone.utc)
                )
            },
            True,
            "MUTED",
            id="muted-ahead-of-its-pr",
        ),
        pytest.param({}, True, "MUTED", id="muted-without-pr"),
    ],
)
def test_default_sections_place_every_pr_field_shape_without_warning(
    fields: dict[str, FieldValue], is_muted: bool, expected: str
) -> None:
    entry = make_board_entry(fields=fields, is_muted=is_muted)
    with capture_loguru(level="WARNING") as log_output:
        section = _section_of(entry, default_board_sections())
    assert section == SectionId(expected)
    assert log_output.getvalue() == ""


def test_without_user_settings_the_shipped_sections_pass_the_startup_checks_and_display_in_the_shipped_order() -> None:
    sections = make_board_sections()
    assert tuple(rule.section_id for rule in sections.rules) == _SHIPPED_MATCHING_ORDER
    assert [(section_id, sections.section_by_id[section_id].label) for section_id in sections.display_order] == [
        ("PR_MERGED", "Done - PR merged"),
        ("PR_CLOSED", "Cancelled - PR closed"),
        ("PR_BEING_REVIEWED", "In review - PR pending"),
        ("PR_DRAFT", "In progress - draft PR"),
        ("STILL_COOKING", "In progress - no PR yet"),
        ("PRS_FAILED", "In progress - PRs not loaded"),
        ("MUTED", "Muted"),
        ("OTHER", "Other - no section matched"),
    ]


def test_settings_not_layered_over_the_default_settings_have_no_sections_but_other() -> None:
    sections = resolve_board_sections(KanpanPluginConfig())
    assert sections.rules == ()
    assert sections.display_order == (OTHER_SECTION_ID,)
    assert list(sections.section_by_id) == [OTHER_SECTION_ID]


def test_configured_sections_replace_the_shipped_sections() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION, _MNGR_SECTION])
    assert tuple(rule.section_id for rule in sections.rules) == (SectionId("WORKING"), SectionId("MNGR"))
    assert SectionId("PR_MERGED") not in sections.section_by_id


def test_an_agent_matching_two_sections_goes_into_the_first_listed() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION, _MNGR_SECTION])
    entry = make_board_entry(state=AgentLifecycleState.RUNNING, labels={"project": "mngr"})
    assert _section_of(entry, sections) == SectionId("WORKING")


def test_an_agent_matching_no_section_goes_into_other() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION, _MNGR_SECTION])
    entry = make_board_entry(state=AgentLifecycleState.STOPPED, labels={"project": "minds"})
    assert _section_of(entry, sections) == OTHER_SECTION_ID


def test_an_empty_section_list_puts_every_agent_into_other() -> None:
    sections = make_board_sections(sections=[])
    arranged = _arranged(
        sections,
        make_board_entry(name="empty-a", is_muted=True),
        make_board_entry(name="empty-b", fields={FIELD_PR: make_pr_field(created=_SORT_EPOCH)}),
    )
    assert sections.display_order == (OTHER_SECTION_ID,)
    assert [entry.section for entry in arranged] == [OTHER_SECTION_ID, OTHER_SECTION_ID]


def test_configured_sections_display_in_the_order_listed_with_other_last() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION, _MNGR_SECTION])
    assert sections.display_order == (SectionId("WORKING"), SectionId("MNGR"), OTHER_SECTION_ID)


def test_configured_sections_reusing_shipped_ids_display_in_the_order_listed_not_the_shipped_order() -> None:
    sections = make_board_sections(sections=[_SHIPPED_MUTED_SECTION, _WORKING_SECTION, _SHIPPED_MERGED_SECTION])
    assert sections.display_order == (
        SectionId("MUTED"),
        SectionId("WORKING"),
        SectionId("PR_MERGED"),
        OTHER_SECTION_ID,
    )


def test_section_order_sets_display_order_without_changing_matching_priority() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION, _MNGR_SECTION], section_order=["MNGR", "WORKING"])
    entry = make_board_entry(state=AgentLifecycleState.RUNNING, labels={"project": "mngr"})
    assert sections.display_order == (SectionId("MNGR"), SectionId("WORKING"), OTHER_SECTION_ID)
    assert _section_of(entry, sections) == SectionId("WORKING")


def test_section_order_alone_reorders_and_hides_the_shipped_sections_but_never_other() -> None:
    sections = make_board_sections(section_order=["STILL_COOKING", "PR_MERGED"])
    assert sections.display_order == (SectionId("STILL_COOKING"), SectionId("PR_MERGED"), OTHER_SECTION_ID)
    assert tuple(rule.section_id for rule in sections.rules) == _SHIPPED_MATCHING_ORDER
    assert sections.section_by_id == default_board_sections().section_by_id


def test_section_order_can_place_other() -> None:
    sections = make_board_sections(sections=[_WORKING_SECTION], section_order=["OTHER", "WORKING"])
    assert sections.display_order == (OTHER_SECTION_ID, SectionId("WORKING"))


def test_a_section_color_may_be_a_256_color_value() -> None:
    sections = make_board_sections(sections=[_MNGR_SECTION])
    assert sections.section_by_id[SectionId("MNGR")].color == "h40"


_FAILED_TURN = TurnEnd(kind=TurnEndKind.FAILED, native_type="rate_limit", ended_at=_SORT_EPOCH)
_OPEN_PR = make_pr_field(created=_SORT_EPOCH)


@pytest.mark.parametrize(
    ("when", "matching", "not_matching"),
    [
        pytest.param(
            'labels.project == "mngr"',
            {"labels": {"project": "mngr"}},
            {"labels": {"project": "minds"}},
            id="labels-project",
        ),
        pytest.param('project == "mngr"', {"labels": {"project": "mngr"}}, {}, id="project-alias"),
        pytest.param('host.provider == "modal"', {"provider_name": "modal"}, {"provider_name": "local"}, id="host"),
        pytest.param(
            'state == "WAITING"', {"state": AgentLifecycleState.WAITING}, {"state": AgentLifecycleState.RUNNING}
        ),
        pytest.param(
            'has(turn_end.kind) && turn_end.kind == "FAILED"',
            {"turn_end": _FAILED_TURN},
            {"turn_end": None},
            id="turn-end-kind",
        ),
        pytest.param(
            'has(plugin.claude.waiting_reason) && plugin.claude.waiting_reason == "PERMISSIONS"',
            {"waiting_reason": WaitingReason.PERMISSIONS},
            {"waiting_reason": None},
            id="waiting-reason",
        ),
        pytest.param(
            'background_tasks.exists(task, task.kind == "SHELL")',
            {"background_tasks": make_background_tasks(BackgroundTaskKind.SUBAGENT, BackgroundTaskKind.SHELL)},
            {"background_tasks": make_background_tasks(BackgroundTaskKind.SUBAGENT)},
            id="background-tasks",
        ),
        pytest.param(
            'fields.pr.state == "OPEN"',
            {"fields": {FIELD_PR: _OPEN_PR}},
            {"fields": {FIELD_PR: PrFetchFailedField(repo="org/repo", created=_SORT_EPOCH)}},
            id="fields-pr",
        ),
        pytest.param('cells.pr.text == "#1"', {"cells": {FIELD_PR: _OPEN_PR.display()}}, {}, id="cells-pr"),
        pytest.param("is_muted", {"is_muted": True}, {"is_muted": False}, id="is-muted"),
        pytest.param(
            "age > 86400.0",
            {"create_time": datetime.now(timezone.utc) - timedelta(days=2)},
            {"create_time": datetime.now(timezone.utc)},
            id="age",
        ),
    ],
)
def test_a_rule_reads_what_mngr_list_include_reads_plus_the_board_columns(
    when: str, matching: dict[str, Any], not_matching: dict[str, Any]
) -> None:
    sections = make_board_sections(sections=[{"id": "RULE", "title": "Rule", "when": when}])
    with capture_loguru(level="WARNING") as log_output:
        arranged = _arranged(
            sections, make_board_entry(name="matching", **matching), make_board_entry(name="other", **not_matching)
        )
    assert [(entry.name, entry.section) for entry in arranged] == [
        ("matching", SectionId("RULE")),
        ("other", OTHER_SECTION_ID),
    ]
    assert log_output.getvalue() == ""


def test_a_rule_that_cannot_be_evaluated_for_some_agents_does_not_hold_for_them_and_warns_once() -> None:
    sections = make_board_sections(sections=[{"id": "FAILED", "title": "Failed", "when": 'turn_end.kind == "FAILED"'}])
    with capture_loguru(level="WARNING") as log_output:
        arranged = _arranged(
            sections,
            make_board_entry(name="failed", turn_end=_FAILED_TURN),
            make_board_entry(name="mid-turn-a"),
            make_board_entry(name="mid-turn-b"),
        )
    assert [(entry.name, entry.section) for entry in arranged] == [
        ("failed", SectionId("FAILED")),
        ("mid-turn-a", OTHER_SECTION_ID),
        ("mid-turn-b", OTHER_SECTION_ID),
    ]
    warnings = log_output.getvalue().splitlines()
    assert len(warnings) == 1
    assert "Section 'FAILED'" in warnings[0]
    assert "2 agent(s)" in warnings[0]


@pytest.mark.parametrize(
    ("raw_config", "message"),
    [
        pytest.param(
            {"sections": [{"title": "Working", "when": "true"}]},
            "plugins.kanpan.sections[0].id is missing",
            id="missing-id",
        ),
        pytest.param(
            {"sections": [_WORKING_SECTION, {"id": "IDLE", "when": "true"}]},
            "plugins.kanpan.sections[1].title is missing",
            id="missing-title",
        ),
        pytest.param(
            {"sections": [{"id": "IDLE", "title": "Idle"}]},
            "plugins.kanpan.sections[0].when is missing",
            id="missing-when",
        ),
        pytest.param(
            {"sections": [{**_WORKING_SECTION, "colour": "h40"}]},
            "plugins.kanpan.sections[0] has unknown key 'colour'",
            id="unknown-key",
        ),
        pytest.param(
            {"sections": [_WORKING_SECTION, _WORKING_SECTION]},
            "plugins.kanpan.sections[1].id is 'WORKING', which an earlier section has",
            id="duplicate-id",
        ),
        pytest.param(
            {"sections": [{"id": "OTHER", "title": "Rest", "when": "true"}]},
            "plugins.kanpan.sections[0].id is 'OTHER', the section for agents no rule matches",
            id="id-other",
        ),
        pytest.param(
            {"sections": [{"id": "BAD", "title": "Bad", "when": "state =="}]},
            "plugins.kanpan.sections[0].when is 'state ==', which is not valid CEL",
            id="invalid-cel",
        ),
        pytest.param(
            {"sections": [{**_WORKING_SECTION, "color": "lightcyan"}]},
            "plugins.kanpan.sections[0].color is 'lightcyan', which is not a color",
            id="undrawable-color",
        ),
        pytest.param(
            {"sections": "WORKING"},
            "plugins.kanpan.sections is 'WORKING': Input should be a valid list",
            id="sections-not-a-list",
        ),
        pytest.param(
            {"section_order": ["PR_MERGED", "PR_MERGD"]},
            "plugins.kanpan.section_order names 'PR_MERGD', which is not a section",
            id="section-order-unknown-id",
        ),
        pytest.param(
            {"sections": [_WORKING_SECTION], "section_order": ["WORKING", "MUTED"]},
            "plugins.kanpan.section_order names 'MUTED', which is not a section",
            id="section-order-names-a-shipped-section-the-configured-sections-replaced",
        ),
        pytest.param(
            {"section_order": ["MUTED", "MUTED"]},
            "plugins.kanpan.section_order lists 'MUTED' twice",
            id="section-order-repeated-id",
        ),
        pytest.param(
            {"section_order": "MUTED"},
            "plugins.kanpan.section_order is 'MUTED': Input should be a valid list",
            id="section-order-not-a-list",
        ),
        pytest.param(
            {"sort": "name, ("},
            "plugins.kanpan.sort is 'name, (', which is not a valid sort: Invalid sort expression '('",
            id="invalid-sort",
        ),
        pytest.param(
            {"sort": ["name"]},
            "plugins.kanpan.sort is ['name']: Input should be a valid string",
            id="sort-not-a-string",
        ),
    ],
)
def test_resolve_board_sections_rejects_a_misconfiguration_on_one_line(
    raw_config: dict[str, Any], message: str
) -> None:
    with pytest.raises(KanpanConfigError) as raised:
        make_board_sections(**raw_config)
    assert str(raised.value).startswith(message)
    assert "\n" not in str(raised.value)


def test_rows_sort_by_create_time_by_default() -> None:
    arranged = _arranged(
        default_board_sections(),
        make_board_entry(name="newest", create_time=_SORT_EPOCH + timedelta(hours=2)),
        make_board_entry(name="oldest", create_time=_SORT_EPOCH),
        make_board_entry(name="middle", create_time=_SORT_EPOCH + timedelta(hours=1)),
    )
    assert [entry.name for entry in arranged] == ["oldest", "middle", "newest"]


def test_rows_sort_by_several_keys_each_in_its_own_direction() -> None:
    sections = make_board_sections(sort="state, create_time desc")
    arranged = _arranged(
        sections,
        make_board_entry(name="waiting-old", state=AgentLifecycleState.WAITING, create_time=_SORT_EPOCH),
        make_board_entry(name="running-old", state=AgentLifecycleState.RUNNING, create_time=_SORT_EPOCH),
        make_board_entry(
            name="running-new", state=AgentLifecycleState.RUNNING, create_time=_SORT_EPOCH + timedelta(hours=1)
        ),
    )
    assert [entry.name for entry in arranged] == ["running-new", "running-old", "waiting-old"]


def test_rows_the_sort_ranks_equal_stay_in_name_order_whatever_order_they_arrive_in() -> None:
    sections = make_board_sections(sort="state")
    entries = [
        make_board_entry(name=name, state=AgentLifecycleState.RUNNING, create_time=_SORT_EPOCH)
        for name in ("charlie", "alpha", "bravo")
    ]

    first_refresh = _arranged(sections, *entries)
    second_refresh = _arranged(sections, *reversed(entries))

    assert [entry.name for entry in first_refresh] == ["alpha", "bravo", "charlie"]
    assert [entry.name for entry in second_refresh] == ["alpha", "bravo", "charlie"]
    assert _arranged(sections, *first_refresh) == first_refresh


def test_a_sort_key_an_agent_has_no_value_for_puts_it_last() -> None:
    sections = make_board_sections(sort="labels.rank")
    arranged = _arranged(
        sections,
        make_board_entry(name="unranked"),
        make_board_entry(name="ranked-b", labels={"rank": "b"}),
        make_board_entry(name="ranked-a", labels={"rank": "a"}),
    )
    assert [entry.name for entry in arranged] == ["ranked-a", "ranked-b", "unranked"]
