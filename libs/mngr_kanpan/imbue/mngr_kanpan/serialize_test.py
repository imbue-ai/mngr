from datetime import datetime
from datetime import timedelta
from datetime import timezone

import pytest

from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import CellRun
from imbue.mngr_kanpan.data_sources.github import CreatePrUrlField
from imbue.mngr_kanpan.data_sources.github import PrColumnField
from imbue.mngr_kanpan.data_sources.github import PrField
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.pr_cell import with_pr_cells
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.serialize import board_snapshot_to_json
from imbue.mngr_kanpan.serialize import board_snapshot_to_jsonl_entries
from imbue.mngr_kanpan.state_cell import with_state_cells
from imbue.mngr_kanpan.testing import EXAMPLE_PR_COLORS
from imbue.mngr_kanpan.testing import make_additional_pr
from imbue.mngr_kanpan.testing import make_agent_details
from imbue.mngr_kanpan.testing import make_board_entry
from imbue.mngr_kanpan.testing import make_board_sections
from imbue.mngr_kanpan.testing import make_board_snapshot
from imbue.mngr_kanpan.testing import make_pr_colors
from imbue.mngr_kanpan.testing import make_pr_field
from imbue.mngr_kanpan.testing import make_state_cell_config

_NOW = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

# Column layout in display order, as tui.resolve_board_layout would produce it.
_COLUMNS: tuple[tuple[str, str], ...] = (("name", "NAME"), ("state", "STATE"), ("pr", "PR"))

_SECTIONS: BoardSections = make_board_sections(section_order=["PR_MERGED", "STILL_COOKING", "MUTED"])


def test_board_snapshot_to_json_top_level_shape() -> None:
    snapshot = make_board_snapshot(
        entries=(make_board_entry("a", section=SectionId("STILL_COOKING")),),
        errors=("boom",),
        fetch_time_seconds=2.5,
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    assert result["columns"] == [
        {"key": "name", "header": "NAME"},
        {"key": "state", "header": "STATE"},
        {"key": "pr", "header": "PR"},
    ]
    assert result["errors"] == ["boom"]
    assert result["fetch_time_seconds"] == 2.5


def test_board_snapshot_to_json_groups_by_section_in_order() -> None:
    # Entries given out of section_order; output must follow section_order.
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("cooking", section=SectionId("STILL_COOKING")),
            make_board_entry("merged", section=SectionId("PR_MERGED")),
        )
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    section_keys = [s["section"] for s in result["sections"]]
    assert section_keys == ["PR_MERGED", "STILL_COOKING"]


def test_board_snapshot_to_json_omits_empty_sections() -> None:
    snapshot = make_board_snapshot(entries=(make_board_entry("only", section=SectionId("PR_MERGED")),))
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    assert [s["section"] for s in result["sections"]] == ["PR_MERGED"]


def test_board_snapshot_to_json_drops_sections_not_in_order() -> None:
    # PR_CLOSED is absent from _SECTIONS' display order, so its entry is dropped.
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("kept", section=SectionId("MUTED")),
            make_board_entry("dropped", section=SectionId("PR_CLOSED")),
        )
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    names = [e["name"] for s in result["sections"] for e in s["entries"]]
    assert names == ["kept"]


def test_board_snapshot_to_json_section_labels() -> None:
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("m", section=SectionId("PR_MERGED")),
            make_board_entry("mute", section=SectionId("MUTED")),
        )
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    labels = {s["section"]: s["label"] for s in result["sections"]}
    assert labels["PR_MERGED"] == "Done - PR merged"
    assert labels["MUTED"] == "Muted"


def test_board_snapshot_to_json_carries_a_configured_section_id_and_heading() -> None:
    sections = make_board_sections(
        sections=[{"id": "WORKING", "title": "Working", "subtitle": "mid-turn", "when": "true"}]
    )
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("working", section=SectionId("WORKING")),
            make_board_entry("unmatched", section=SectionId("OTHER")),
        )
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, sections)
    assert [(s["section"], s["label"], [e["section"] for e in s["entries"]]) for s in result["sections"]] == [
        ("WORKING", "Working - mid-turn", ["WORKING"]),
        ("OTHER", "Other - no section matched", ["OTHER"]),
    ]


def test_board_snapshot_to_json_preserves_order_within_section() -> None:
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("first", section=SectionId("STILL_COOKING")),
            make_board_entry("second", section=SectionId("STILL_COOKING")),
        )
    )
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    entries = result["sections"][0]["entries"]
    assert [e["name"] for e in entries] == ["first", "second"]


def test_board_snapshot_to_json_entry_includes_cells_and_metadata() -> None:
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    entry = AgentBoardEntry(
        agent_id=agent_id,
        host_id=host_id,
        name=AgentName("agent-x"),
        agent=make_agent_details(name="agent-x", state=AgentLifecycleState.WAITING),
        state=AgentLifecycleState.WAITING,
        provider_name=ProviderInstanceName("local"),
        branch="mngr/agent-x",
        section=SectionId("PR_MERGED"),
        cells={"pr": CellDisplay(text="#7", url="https://example/pr/7", color="light green")},
    )
    snapshot = make_board_snapshot(entries=(entry,))
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    dumped = result["sections"][0]["entries"][0]
    # The id and host id ride in the JSON so consumers can tell same-named agents apart
    # (and, since agent ids are only unique per host, same-id instances on different hosts).
    assert dumped["agent_id"] == str(agent_id)
    assert dumped["host_id"] == str(host_id)
    assert dumped["name"] == "agent-x"
    assert dumped["state"] == "WAITING"
    assert dumped["branch"] == "mngr/agent-x"
    assert dumped["section"] == "PR_MERGED"
    assert dumped["cells"]["pr"] == {
        "text": "#7",
        "url": "https://example/pr/7",
        "color": "light green",
        "runs": [],
    }


def test_board_snapshot_to_json_entry_includes_per_run_cell_urls() -> None:
    """A multi-link cell dumps each run's own text and url, so JSON consumers can
    reach every linked PR without re-parsing the joined display text.
    """
    entry = AgentBoardEntry(
        agent_id=AgentId.generate(),
        host_id=HostId.generate(),
        name=AgentName("agent-x"),
        agent=make_agent_details(name="agent-x", state=AgentLifecycleState.WAITING),
        state=AgentLifecycleState.WAITING,
        provider_name=ProviderInstanceName("local"),
        section=SectionId("STILL_COOKING"),
        cells={
            "pr": CellDisplay(
                text="#7, #9",
                runs=(
                    CellRun(text="#7", url="https://example/pr/7"),
                    CellRun(text=", "),
                    CellRun(text="#9", url="https://example/pr/9", color="light magenta"),
                ),
            )
        },
    )
    snapshot = make_board_snapshot(entries=(entry,))
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    dumped_cell = result["sections"][0]["entries"][0]["cells"]["pr"]
    assert dumped_cell["text"] == "#7, #9"
    assert dumped_cell["runs"] == [
        {"text": "#7", "url": "https://example/pr/7", "color": None},
        {"text": ", ", "url": None, "color": None},
        {"text": "#9", "url": "https://example/pr/9", "color": "light magenta"},
    ]


def test_board_snapshot_to_json_serializes_full_field_payload() -> None:
    # SerializeAsAny: the concrete PrField subclass fields must survive the dump,
    # not just the FieldValue base `created`.
    pr = PrField(
        number=99,
        title="My PR",
        state=PrState.MERGED,
        url="https://github.com/org/repo/pull/99",
        head_branch="mngr/agent-x",
        is_draft=False,
        created=_NOW,
    )
    entry = AgentBoardEntry(
        agent_id=AgentId.generate(),
        host_id=HostId.generate(),
        name=AgentName("agent-x"),
        agent=make_agent_details(name="agent-x", state=AgentLifecycleState.DONE),
        state=AgentLifecycleState.DONE,
        provider_name=ProviderInstanceName("local"),
        section=SectionId("PR_MERGED"),
        fields={"pr": pr},
    )
    snapshot = make_board_snapshot(entries=(entry,))
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    pr_field = result["sections"][0]["entries"][0]["fields"]["pr"]
    assert pr_field["kind"] == "pr"
    assert pr_field["number"] == 99
    assert pr_field["state"] == "MERGED"
    assert pr_field["created"] == "2025-01-01T00:00:00Z"


_NESTED_REPO = "imbue-ai/default-workspace-template"
_NESTED_REPO_PR_URL = "https://github.com/imbue-ai/default-workspace-template/pull/1264"


@pytest.mark.parametrize(
    ("pr_field", "expected_kind", "expected_cell_text"),
    (
        pytest.param(
            make_pr_field(
                number=2392,
                additional_prs=(make_additional_pr(2482), make_additional_pr(1264, PrState.MERGED, _NESTED_REPO)),
                created=_NOW,
            ),
            "pr",
            "#2392, #2482 · default-workspace-template #1264",
            id="own-pr-then-nested-repo-pr",
        ),
        pytest.param(
            CreatePrUrlField(
                url="https://github.com/org/repo/compare/mngr/fresh?expand=1",
                additional_prs=(make_additional_pr(2482), make_additional_pr(1264, PrState.MERGED, _NESTED_REPO)),
                created=_NOW,
            ),
            "create_pr_url",
            "+PR, #2482 · default-workspace-template #1264",
            id="create-link-then-nested-repo-pr",
        ),
    ),
)
def test_board_snapshot_to_json_names_the_repo_of_a_nested_repo_pr(
    pr_field: PrColumnField, expected_kind: str, expected_cell_text: str
) -> None:
    """An additional PR in a repository nested in the agent's work dir names that
    repository; one on the agent's own repository names none.
    """
    entry = make_board_entry(fields={"pr": pr_field}, cells={"pr": pr_field.display()})
    shown = with_pr_cells(make_board_snapshot(entries=(entry,)), make_pr_colors())

    result = board_snapshot_to_json(shown, _COLUMNS, _SECTIONS)

    dumped = result["sections"][0]["entries"][0]
    assert dumped["fields"]["pr"]["kind"] == expected_kind
    assert dumped["fields"]["pr"]["additional_prs"] == [
        {
            "number": 2482,
            "url": "https://github.com/org/repo/pull/2482",
            "state": "OPEN",
            "is_draft": False,
            "repo": None,
        },
        {"number": 1264, "url": _NESTED_REPO_PR_URL, "state": "MERGED", "is_draft": False, "repo": _NESTED_REPO},
    ]
    assert dumped["cells"]["pr"]["text"] == expected_cell_text
    assert dumped["cells"]["pr"]["runs"][-2:] == [
        {"text": " · default-workspace-template ", "url": None, "color": None},
        {"text": "#1264", "url": _NESTED_REPO_PR_URL, "color": "h135"},
    ]


def test_json_and_jsonl_print_the_pr_cell_in_the_configured_colors() -> None:
    pr_field = make_pr_field(
        number=2392,
        additional_prs=(make_additional_pr(2482, is_draft=True), make_additional_pr(2400, PrState.CLOSED)),
        created=_NOW,
    )
    entry = make_board_entry(fields={"pr": pr_field}, cells={"pr": pr_field.display()})
    shown = with_pr_cells(make_board_snapshot(entries=(entry,)), make_pr_colors(pr_colors=EXAMPLE_PR_COLORS))

    [json_entry] = board_snapshot_to_json(shown, _COLUMNS, _SECTIONS)["sections"][0]["entries"]
    [jsonl_entry] = board_snapshot_to_jsonl_entries(shown, _SECTIONS.display_order)

    assert json_entry == jsonl_entry
    assert json_entry["cells"]["pr"] == {
        "text": "#2392, #2482, #2400",
        "url": None,
        "color": "h71",
        "runs": [
            {"text": "#2392", "url": "https://github.com/org/repo/pull/2392", "color": "h71"},
            {"text": ", ", "url": None, "color": None},
            {"text": "#2482", "url": "https://github.com/org/repo/pull/2482", "color": None},
            {"text": ", ", "url": None, "color": None},
            {"text": "#2400", "url": "https://github.com/org/repo/pull/2400", "color": "dark red"},
        ],
    }


def _state_cell_snapshot() -> BoardSnapshot:
    return make_board_snapshot(
        entries=(
            make_board_entry(
                "failed",
                state=AgentLifecycleState.RUNNING_BACKGROUND,
                turn_end=TurnEnd(kind=TurnEndKind.FAILED, native_type="rate_limit", ended_at=_NOW),
                waiting_reason=WaitingReason.END_OF_TURN,
                background_tasks=(
                    BackgroundTask(
                        name="task-b09b409g6", kind=BackgroundTaskKind.SHELL, native_type="shell", last_seen_at=_NOW
                    ),
                    BackgroundTask(name="task-c18d2ee07", kind=BackgroundTaskKind.SHELL),
                ),
                host_state=HostState.RUNNING,
                section=SectionId("STILL_COOKING"),
                cells={"pr": CellDisplay(text="#7")},
            ),
            make_board_entry("offline", state=AgentLifecycleState.STOPPED, section=SectionId("STILL_COOKING")),
        )
    )


def test_json_and_jsonl_entries_carry_the_state_cell_and_the_published_signals_behind_it() -> None:
    config = make_state_cell_config(
        state_cell_parts=["age", "waiting_reason", "turn_end", "host_state", "background_tasks"],
        state_colors={"FAILED": "h160", "STOPPED": "h244"},
        state_age_colors={"1h": "h34"},
    )
    shown = with_state_cells(_state_cell_snapshot(), _NOW + timedelta(minutes=40), config)

    json_entries = board_snapshot_to_json(shown, _COLUMNS, _SECTIONS)["sections"][0]["entries"]
    jsonl_entries = board_snapshot_to_jsonl_entries(shown, _SECTIONS.display_order)

    assert json_entries == jsonl_entries
    failed, offline = json_entries
    assert failed["cells"] == {
        "pr": {"text": "#7", "url": None, "color": None, "runs": []},
        "state": {
            "text": "RUNNING_BACKGROUND 40m · FAILED rate_limit · 2 SHELL",
            "url": None,
            "color": "h160",
            "runs": [
                {"text": "RUNNING_BACKGROUND ", "url": None, "color": "h160"},
                {"text": "40m", "url": None, "color": "h34"},
                {"text": " · FAILED rate_limit · 2 SHELL", "url": None, "color": "h160"},
            ],
        },
    }
    assert {key: failed[key] for key in ("turn_end", "waiting_reason", "background_tasks", "host_state")} == {
        "turn_end": {"kind": "FAILED", "native_type": "rate_limit", "ended_at": "2025-01-01T00:00:00Z"},
        "waiting_reason": "END_OF_TURN",
        "background_tasks": [
            {
                "name": "task-b09b409g6",
                "kind": "SHELL",
                "native_type": "shell",
                "started_at": None,
                "last_seen_at": "2025-01-01T00:00:00Z",
            },
            {"name": "task-c18d2ee07", "kind": "SHELL", "native_type": "", "started_at": None, "last_seen_at": None},
        ],
        "host_state": "RUNNING",
    }
    assert offline["cells"] == {"state": {"text": "STOPPED", "url": None, "color": "h244", "runs": []}}
    assert {key: offline[key] for key in ("turn_end", "waiting_reason", "background_tasks", "host_state")} == {
        "turn_end": None,
        "waiting_reason": None,
        "background_tasks": [],
        "host_state": None,
    }


def test_json_state_cell_follows_the_default_config_and_keeps_the_raw_fields() -> None:
    shown = with_state_cells(_state_cell_snapshot(), _NOW + timedelta(minutes=40), make_state_cell_config())

    failed, offline = board_snapshot_to_json(shown, _COLUMNS, _SECTIONS)["sections"][0]["entries"]

    assert failed["cells"]["state"] == {
        "text": "RUNNING_BACKGROUND 40m · FAILED rate_limit",
        "url": None,
        "color": None,
        "runs": [],
    }
    assert [task["kind"] for task in failed["background_tasks"]] == ["SHELL", "SHELL"]
    assert offline["cells"]["state"] == {"text": "STOPPED", "url": None, "color": None, "runs": []}


def test_jsonl_entries_flat_and_ordered() -> None:
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("cooking", section=SectionId("STILL_COOKING")),
            make_board_entry("merged", section=SectionId("PR_MERGED")),
            make_board_entry("muted", section=SectionId("MUTED")),
        )
    )
    entries = board_snapshot_to_jsonl_entries(snapshot, _SECTIONS.display_order)
    # Flattened in section_order, not snapshot order.
    assert [e["name"] for e in entries] == ["merged", "cooking", "muted"]


def test_jsonl_entries_drops_sections_not_in_order() -> None:
    snapshot = make_board_snapshot(
        entries=(
            make_board_entry("kept", section=SectionId("PR_MERGED")),
            make_board_entry("dropped", section=SectionId("PR_CLOSED")),
        )
    )
    entries = board_snapshot_to_jsonl_entries(snapshot, _SECTIONS.display_order)
    assert [e["name"] for e in entries] == ["kept"]


def test_empty_snapshot_yields_no_sections() -> None:
    snapshot = make_board_snapshot()
    result = board_snapshot_to_json(snapshot, _COLUMNS, _SECTIONS)
    assert result["sections"] == []
    assert board_snapshot_to_jsonl_entries(snapshot, _SECTIONS.display_order) == []
