"""Tests for CLI list command helpers."""

import json
import os
import threading
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from io import StringIO
from pathlib import Path
from typing import Any

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.api.address_parsers import parse_agent_address
from imbue.mngr.api.find import find_one_agent
from imbue.mngr.api.list import ErrorInfo
from imbue.mngr.api.list import ListResult
from imbue.mngr.api.list import ProviderErrorInfo
from imbue.mngr.api.list import build_agent_cel_context
from imbue.mngr.cli.exit_codes import EXIT_CODE_ERROR
from imbue.mngr.cli.exit_codes import EXIT_CODE_PROVIDER_INACCESSIBLE
from imbue.mngr.cli.exit_codes import EXIT_CODE_SUCCESS
from imbue.mngr.cli.list import _StreamingHumanRenderer
from imbue.mngr.cli.list import _StreamingTemplateEmitter
from imbue.mngr.cli.list import _compute_column_widths
from imbue.mngr.cli.list import _emit_human_output
from imbue.mngr.cli.list import _emit_template_output
from imbue.mngr.cli.list import _exit_code_for_list_errors
from imbue.mngr.cli.list import _format_list_error_line
from imbue.mngr.cli.list import _format_provider_error_line
from imbue.mngr.cli.list import _format_streaming_agent_row
from imbue.mngr.cli.list import _format_streaming_header_row
from imbue.mngr.cli.list import _format_value_as_string
from imbue.mngr.cli.list import _get_field_value
from imbue.mngr.cli.list import _get_header_label
from imbue.mngr.cli.list import _is_streaming_eligible
from imbue.mngr.cli.list import _parse_slice_spec
from imbue.mngr.cli.list import _render_format_template
from imbue.mngr.cli.list import _render_list_errors_block
from imbue.mngr.cli.list import _should_use_streaming_mode
from imbue.mngr.cli.list import _sort_agents_by_cel
from imbue.mngr.cli.list import _truncate_to_width
from imbue.mngr.cli.list import list_command
from imbue.mngr.cli.testing import create_agent_with_events_dir
from imbue.mngr.cli.testing import create_agent_with_rotated_sample_transcript
from imbue.mngr.cli.testing import create_agent_with_sample_transcript
from imbue.mngr.colors import ERROR_COLOR
from imbue.mngr.colors import RESET_COLOR
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.utils.cel_utils import compile_cel_sort_keys
from imbue.mngr.utils.testing import make_test_agent_details
from imbue.mngr.utils.testing import record_host_name


def _create_test_snapshot(name: str, idx: int) -> SnapshotInfo:
    """Create a test SnapshotInfo for testing."""
    return SnapshotInfo(
        id=SnapshotId(f"snap-test-{idx}"),
        name=SnapshotName(name),
        created_at=datetime.now(timezone.utc),
        recency_idx=idx,
    )


# Tests for _parse_slice_spec


def test_parse_slice_spec_single_index_zero() -> None:
    """_parse_slice_spec should parse single index 0."""
    result = _parse_slice_spec("0")
    assert result == 0


def test_parse_slice_spec_single_index_positive() -> None:
    """_parse_slice_spec should parse positive index."""
    result = _parse_slice_spec("5")
    assert result == 5


def test_parse_slice_spec_single_index_negative() -> None:
    """_parse_slice_spec should parse negative index."""
    result = _parse_slice_spec("-1")
    assert result == -1


def test_parse_slice_spec_slice_start_only() -> None:
    """_parse_slice_spec should parse slice with start only."""
    result = _parse_slice_spec("2:")
    assert result == slice(2, None)


def test_parse_slice_spec_slice_stop_only() -> None:
    """_parse_slice_spec should parse slice with stop only."""
    result = _parse_slice_spec(":3")
    assert result == slice(None, 3)


def test_parse_slice_spec_slice_start_and_stop() -> None:
    """_parse_slice_spec should parse slice with start and stop."""
    result = _parse_slice_spec("1:4")
    assert result == slice(1, 4)


def test_parse_slice_spec_slice_with_step() -> None:
    """_parse_slice_spec should parse slice with step."""
    result = _parse_slice_spec("0:10:2")
    assert result == slice(0, 10, 2)


def test_parse_slice_spec_full_slice() -> None:
    """_parse_slice_spec should parse full slice (::)."""
    result = _parse_slice_spec("::")
    assert result == slice(None, None, None)


def test_parse_slice_spec_with_whitespace() -> None:
    """_parse_slice_spec should handle whitespace."""
    result = _parse_slice_spec(" 3 ")
    assert result == 3


def test_parse_slice_spec_invalid_too_many_colons() -> None:
    """_parse_slice_spec should return None for invalid spec with too many colons."""
    result = _parse_slice_spec("1:2:3:4")
    assert result is None


def test_parse_slice_spec_invalid_non_integer() -> None:
    """_parse_slice_spec should return None for non-integer spec."""
    result = _parse_slice_spec("abc")
    assert result is None


def test_parse_slice_spec_invalid_non_integer_in_slice() -> None:
    """_parse_slice_spec should return None for non-integer in slice."""
    result = _parse_slice_spec("1:abc")
    assert result is None


# Tests for _format_value_as_string


def test_format_value_as_string_none_returns_empty() -> None:
    """_format_value_as_string should return empty string for None."""
    assert _format_value_as_string(None) == ""


def test_format_value_as_string_enum_returns_uppercase_value() -> None:
    """_format_value_as_string should return uppercase enum value."""
    result = _format_value_as_string(AgentLifecycleState.RUNNING)
    assert result == AgentLifecycleState.RUNNING.value


def test_format_value_as_string_string_returns_unchanged() -> None:
    """_format_value_as_string should return string unchanged."""
    assert _format_value_as_string("hello") == "hello"


def test_format_value_as_string_int_returns_string() -> None:
    """_format_value_as_string should convert int to string."""
    assert _format_value_as_string(42) == "42"


def test_format_value_as_string_snapshot_uses_name() -> None:
    """_format_value_as_string should use name for SnapshotInfo."""
    snapshot = _create_test_snapshot("my-snapshot", 0)
    result = _format_value_as_string(snapshot)
    assert result == "my-snapshot"


def test_get_field_value_names_the_background_tasks_of_an_agent() -> None:
    """``--fields background_tasks`` reads as the tasks' names."""
    last_seen_at = datetime.now(timezone.utc)
    started_at = last_seen_at - timedelta(hours=2)
    agent = make_test_agent_details(
        state=AgentLifecycleState.RUNNING_BACKGROUND,
        background_tasks=(
            BackgroundTask(
                name="task-abc",
                kind=BackgroundTaskKind.SUBAGENT,
                native_type="cloud session",
                started_at=started_at,
                last_seen_at=last_seen_at,
            ),
            BackgroundTask(name="task-def"),
        ),
    )

    assert _get_field_value(agent, "background_tasks") == "task-abc, task-def"
    assert _get_field_value(agent, "background_tasks[0]") == "task-abc"
    assert _get_field_value(agent, "background_tasks[0].kind") == "SUBAGENT"
    assert _get_field_value(agent, "background_tasks[0].native_type") == "cloud session"
    assert _get_field_value(agent, "background_tasks[0].started_at") == str(started_at)
    assert _get_field_value(agent, "background_tasks[0].last_seen_at") == str(last_seen_at)
    assert _get_field_value(agent, "background_tasks[1].started_at") == ""
    assert _get_field_value(agent, "background_tasks[1].last_seen_at") == ""


def test_get_field_value_reads_the_turn_end_as_its_kind_and_a_missing_one_as_empty() -> None:
    ended_at = datetime.now(timezone.utc)
    ended = make_test_agent_details(
        turn_end=TurnEnd(kind=TurnEndKind.FAILED, native_type="model_not_found", ended_at=ended_at)
    )
    never_ended = make_test_agent_details()

    assert [_get_field_value(ended, field) for field in ("turn_end", "turn_end.native_type", "turn_end.ended_at")] == [
        "FAILED",
        "model_not_found",
        str(ended_at),
    ]
    assert [_get_field_value(never_ended, field) for field in ("turn_end", "turn_end.kind", "turn_end.ended_at")] == [
        "",
        "",
        "",
    ]


# Tests for _get_field_value with bracket notation


def test_get_field_value_simple_field() -> None:
    """_get_field_value should extract simple field."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "name")
    assert result == "test-agent"


def test_get_field_value_nested_field() -> None:
    """_get_field_value should extract nested field."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.name")
    assert result == "test-host"


def test_get_field_value_provider_name() -> None:
    """_get_field_value should extract host.provider_name."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.provider_name")
    assert result == "local"


def test_get_field_value_provider_alias() -> None:
    """host.provider should resolve via the alias to the same value as host.provider_name."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.provider")
    assert result == "local"


def test_get_header_label_resolves_alias() -> None:
    """The alias host.provider should produce the same header label as host.provider_name."""
    assert _get_header_label("host.provider") == _get_header_label("host.provider_name") == "PROVIDER"


def test_compute_column_widths_resolves_alias_for_min_widths() -> None:
    """Alias fields (host.provider) should pick up the same configured min width as the canonical name."""
    aliased = _compute_column_widths(["host.provider"], 120)
    canonical = _compute_column_widths(["host.provider_name"], 120)
    assert aliased["host.provider"] == canonical["host.provider_name"]


def test_get_field_value_list_index_first() -> None:
    """_get_field_value should extract first element with [0]."""
    snapshots = [
        _create_test_snapshot("snap-first", 0),
        _create_test_snapshot("snap-second", 1),
        _create_test_snapshot("snap-third", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[0]")
    assert result == "snap-first"


def test_get_field_value_list_index_last() -> None:
    """_get_field_value should extract last element with [-1]."""
    snapshots = [
        _create_test_snapshot("snap-first", 0),
        _create_test_snapshot("snap-second", 1),
        _create_test_snapshot("snap-third", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[-1]")
    assert result == "snap-third"


def test_get_field_value_list_index_middle() -> None:
    """_get_field_value should extract middle element with index."""
    snapshots = [
        _create_test_snapshot("snap-first", 0),
        _create_test_snapshot("snap-second", 1),
        _create_test_snapshot("snap-third", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[1]")
    assert result == "snap-second"


def test_get_field_value_list_slice_first_n() -> None:
    """_get_field_value should extract first N elements with [:N]."""
    snapshots = [
        _create_test_snapshot("snap-first", 0),
        _create_test_snapshot("snap-second", 1),
        _create_test_snapshot("snap-third", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[:2]")
    assert result == "snap-first, snap-second"


def test_get_field_value_list_slice_last_n() -> None:
    """_get_field_value should extract last N elements with [-N:]."""
    snapshots = [
        _create_test_snapshot("snap-first", 0),
        _create_test_snapshot("snap-second", 1),
        _create_test_snapshot("snap-third", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[-2:]")
    assert result == "snap-second, snap-third"


def test_get_field_value_list_slice_range() -> None:
    """_get_field_value should extract range with [start:stop]."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
        _create_test_snapshot("snap-2", 2),
        _create_test_snapshot("snap-3", 3),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[1:3]")
    assert result == "snap-1, snap-2"


def test_get_field_value_list_index_out_of_bounds() -> None:
    """_get_field_value should return empty string for out of bounds index."""
    snapshots = [_create_test_snapshot("snap-only", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[5]")
    assert result == ""


def test_get_field_value_list_empty() -> None:
    """_get_field_value should return empty string for empty list with index."""
    agent = make_test_agent_details(snapshots=[])
    result = _get_field_value(agent, "host.snapshots[0]")
    assert result == ""


def test_get_field_value_list_empty_slice() -> None:
    """_get_field_value should return empty string for empty list with slice."""
    agent = make_test_agent_details(snapshots=[])
    result = _get_field_value(agent, "host.snapshots[:3]")
    assert result == ""


def test_get_field_value_bracket_on_non_list() -> None:
    """_get_field_value should return empty string for bracket on non-list field."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.name[0]")
    # host.name is a string, but we explicitly exclude strings from bracket indexing
    # for clearer behavior (strings would return single characters which is confusing)
    assert result == ""


def test_get_field_value_invalid_field() -> None:
    """_get_field_value should return empty string for invalid field."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "nonexistent")
    assert result == ""


def test_get_field_value_invalid_nested_field() -> None:
    """_get_field_value should return empty string for invalid nested field."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.nonexistent")
    assert result == ""


def test_get_field_value_invalid_slice_syntax() -> None:
    """_get_field_value should return empty string for invalid slice syntax."""
    snapshots = [_create_test_snapshot("snap-only", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[abc]")
    assert result == ""


def test_get_field_value_too_many_colons_in_slice() -> None:
    """_get_field_value should return empty string for too many colons in slice."""
    snapshots = [_create_test_snapshot("snap-only", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[1:2:3:4]")
    assert result == ""


# Edge case tests for slicing


def test_get_field_value_step_zero_returns_empty() -> None:
    """_get_field_value should return empty string for step=0 (invalid slice)."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    # [::0] is invalid in Python - slice step cannot be zero
    result = _get_field_value(agent, "host.snapshots[::0]")
    assert result == ""


def test_get_field_value_empty_brackets_returns_empty() -> None:
    """_get_field_value should return empty string for empty brackets []."""
    snapshots = [_create_test_snapshot("snap-0", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[]")
    assert result == ""


def test_get_field_value_multiple_brackets_returns_empty() -> None:
    """_get_field_value should return empty string for multiple brackets [0][1]."""
    snapshots = [_create_test_snapshot("snap-0", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[0][0]")
    assert result == ""


def test_get_field_value_reverse_slice() -> None:
    """_get_field_value should support reverse slice [::-1]."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
        _create_test_snapshot("snap-2", 2),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[::-1]")
    assert result == "snap-2, snap-1, snap-0"


def test_get_field_value_negative_slice_bounds() -> None:
    """_get_field_value should support negative slice bounds [-3:-1]."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
        _create_test_snapshot("snap-2", 2),
        _create_test_snapshot("snap-3", 3),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[-3:-1]")
    assert result == "snap-1, snap-2"


def test_get_field_value_slice_with_step() -> None:
    """_get_field_value should support slice with step [::2]."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
        _create_test_snapshot("snap-2", 2),
        _create_test_snapshot("snap-3", 3),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[::2]")
    assert result == "snap-0, snap-2"


def test_get_field_value_whitespace_in_brackets() -> None:
    """_get_field_value should handle whitespace inside brackets."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[ 0 ]")
    assert result == "snap-0"


def test_get_field_value_float_index_returns_empty() -> None:
    """_get_field_value should return empty string for float index [1.5]."""
    snapshots = [_create_test_snapshot("snap-0", 0)]
    agent = make_test_agent_details(snapshots=snapshots)
    result = _get_field_value(agent, "host.snapshots[1.5]")
    assert result == ""


def test_get_field_value_slice_beyond_list_length() -> None:
    """_get_field_value should return available elements for slice beyond list."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    # Slice [0:100] on a 2-element list should return both elements
    result = _get_field_value(agent, "host.snapshots[0:100]")
    assert result == "snap-0, snap-1"


def test_get_field_value_slice_no_match_returns_empty() -> None:
    """_get_field_value should return empty string for slice with no matching elements."""
    snapshots = [
        _create_test_snapshot("snap-0", 0),
        _create_test_snapshot("snap-1", 1),
    ]
    agent = make_test_agent_details(snapshots=snapshots)
    # Slice [10:20] on a 2-element list should return empty
    result = _get_field_value(agent, "host.snapshots[10:20]")
    assert result == ""


def test_parse_slice_spec_negative_step() -> None:
    """_parse_slice_spec should parse negative step."""
    result = _parse_slice_spec("::-1")
    assert result == slice(None, None, -1)


def test_parse_slice_spec_negative_start_and_stop() -> None:
    """_parse_slice_spec should parse negative start and stop."""
    result = _parse_slice_spec("-3:-1")
    assert result == slice(-3, -1)


# Tests for _get_field_value with host plugin dict access


def test_get_field_value_host_plugin_top_level() -> None:
    """_get_field_value should access host plugin data via dict key traversal."""
    agent = make_test_agent_details(host_plugin={"aws": {"iam_user": "admin"}})
    result = _get_field_value(agent, "host.plugin.aws.iam_user")
    assert result == "admin"


def test_get_field_value_host_plugin_nested() -> None:
    """_get_field_value should access nested host plugin data."""
    agent = make_test_agent_details(host_plugin={"monitoring": {"endpoint": "https://example.com", "enabled": True}})
    result = _get_field_value(agent, "host.plugin.monitoring.endpoint")
    assert result == "https://example.com"


def test_get_field_value_host_plugin_missing_plugin_name() -> None:
    """_get_field_value should return empty for nonexistent plugin name."""
    agent = make_test_agent_details(host_plugin={})
    result = _get_field_value(agent, "host.plugin.nonexistent.field")
    assert result == ""


def test_get_field_value_host_plugin_missing_field() -> None:
    """_get_field_value should return empty for nonexistent field within plugin."""
    agent = make_test_agent_details(host_plugin={"aws": {"iam_user": "admin"}})
    result = _get_field_value(agent, "host.plugin.aws.nonexistent")
    assert result == ""


def test_get_field_value_host_plugin_whole_dict() -> None:
    """_get_field_value should format a dict value when accessing a plugin namespace."""
    agent = make_test_agent_details(host_plugin={"aws": {"iam_user": "admin"}})
    result = _get_field_value(agent, "host.plugin.aws")
    assert result == "iam_user=admin"


# Tests for _sort_agents_by_cel


def test_sort_agents_by_cel_ascending() -> None:
    """_sort_agents_by_cel should sort by name ascending."""
    agents = [
        make_test_agent_details(name="charlie"),
        make_test_agent_details(name="alpha"),
        make_test_agent_details(name="bravo"),
    ]
    compiled = compile_cel_sort_keys("name")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["alpha", "bravo", "charlie"]


def test_sort_agents_by_cel_descending() -> None:
    """_sort_agents_by_cel should sort by name descending."""
    agents = [
        make_test_agent_details(name="alpha"),
        make_test_agent_details(name="charlie"),
        make_test_agent_details(name="bravo"),
    ]
    compiled = compile_cel_sort_keys("name desc")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["charlie", "bravo", "alpha"]


def test_sort_agents_by_cel_multiple_keys() -> None:
    """_sort_agents_by_cel should sort by multiple keys with mixed directions."""
    agents = [
        make_test_agent_details(name="alpha", state=AgentLifecycleState.STOPPED),
        make_test_agent_details(name="bravo", state=AgentLifecycleState.RUNNING),
        make_test_agent_details(name="charlie", state=AgentLifecycleState.RUNNING),
    ]
    # Sort by state ascending (RUNNING before STOPPED), then name descending
    compiled = compile_cel_sort_keys("state, name desc")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["charlie", "bravo", "alpha"]


def test_sort_agents_by_cel_empty_list() -> None:
    """_sort_agents_by_cel should return empty list for empty input."""
    compiled = compile_cel_sort_keys("name")
    result = _sort_agents_by_cel([], compiled)
    assert result == []


def test_sort_agents_by_cel_no_keys() -> None:
    """_sort_agents_by_cel should return agents unchanged when no sort keys."""
    agents = [
        make_test_agent_details(name="bravo"),
        make_test_agent_details(name="alpha"),
    ]
    result = _sort_agents_by_cel(agents, [])
    assert [str(a.name) for a in result] == ["bravo", "alpha"]


def test_sort_agents_by_cel_nested_field() -> None:
    """_sort_agents_by_cel should sort by nested host fields via CEL."""
    agents = [
        make_test_agent_details(name="agent-b", provider_name=ProviderInstanceName("docker")),
        make_test_agent_details(name="agent-a", provider_name=ProviderInstanceName("aws")),
    ]
    compiled = compile_cel_sort_keys("host.provider")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["agent-a", "agent-b"]


def _agent_with_idle(name: str, idle_seconds: float) -> AgentDetails:
    """Build an agent whose computed `idle` field is approximately `idle_seconds`."""
    now = datetime.now(timezone.utc)
    return make_test_agent_details(name=name, user_activity_time=now - timedelta(seconds=idle_seconds))


def test_sort_agents_by_cel_numeric_idle_ascending() -> None:
    """Sorting by a numeric CEL field must order numerically, not lexicographically.

    Uses 2 / 10 / 100: numerically 2 < 10 < 100, but as strings "10" < "100" <
    "2", so a string comparator mis-orders them.
    """
    agents = [
        _agent_with_idle("large", 100),
        _agent_with_idle("medium", 10),
        _agent_with_idle("small", 2),
    ]
    compiled = compile_cel_sort_keys("idle asc")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["small", "medium", "large"]
    idle_values = [float(build_agent_cel_context(agent)["idle"]) for agent in result]
    assert idle_values == sorted(idle_values)


def test_sort_agents_by_cel_numeric_idle_descending() -> None:
    """Sorting a numeric CEL field descending must order numerically."""
    agents = [
        _agent_with_idle("small", 2),
        _agent_with_idle("medium", 10),
        _agent_with_idle("large", 100),
    ]
    compiled = compile_cel_sort_keys("idle desc")
    result = _sort_agents_by_cel(agents, compiled)
    assert [str(a.name) for a in result] == ["large", "medium", "small"]
    idle_values = [float(build_agent_cel_context(agent)["idle"]) for agent in result]
    assert idle_values == sorted(idle_values, reverse=True)


def test_sort_agents_by_cel_numeric_missing_sorts_last() -> None:
    """Agents whose numeric CEL field is absent sort to the end in either direction."""
    with_idle = _agent_with_idle("has-idle", 2)
    without_idle = make_test_agent_details(name="no-idle")

    ascending = _sort_agents_by_cel([without_idle, with_idle], compile_cel_sort_keys("idle asc"))
    assert [str(a.name) for a in ascending] == ["has-idle", "no-idle"]

    descending = _sort_agents_by_cel([without_idle, with_idle], compile_cel_sort_keys("idle desc"))
    assert [str(a.name) for a in descending] == ["has-idle", "no-idle"]


# Tests for _truncate_to_width


def test_truncate_to_width_pads_short_values() -> None:
    """Values shorter than the width should be left-justified with padding."""
    assert _truncate_to_width("abc", 10) == "abc       "


def test_truncate_to_width_exact_fit() -> None:
    """Values exactly matching the width should not be truncated."""
    assert _truncate_to_width("abcdefghij", 10) == "abcdefghij"


def test_truncate_to_width_truncates_long_values() -> None:
    """Values longer than the width should be truncated with a suffix."""
    result = _truncate_to_width("this-is-a-very-long-name", 15)
    assert len(result) == 15
    assert result.endswith("... ")
    assert result == "this-is-a-v... "


def test_truncate_to_width_very_narrow_column() -> None:
    """When column is too narrow for the suffix, just hard-truncate."""
    result = _truncate_to_width("abcdefgh", 3)
    assert result == "abc"
    assert len(result) == 3


# Tests for _format_streaming_header_row and _format_streaming_agent_row


def test_format_streaming_header_row_uses_custom_labels() -> None:
    """_format_streaming_header_row should produce custom header labels."""
    fields = ["name", "host.name", "state"]
    widths = _compute_column_widths(fields, 120)
    result = _format_streaming_header_row(fields, widths)
    assert "NAME" in result
    assert "HOST" in result
    assert "STATE" in result


def test_format_streaming_agent_row_extracts_field_values() -> None:
    """_format_streaming_agent_row should extract and format agent field values."""
    agent = make_test_agent_details()
    fields = ["name", "host.provider_name"]
    widths = _compute_column_widths(fields, 120)
    result = _format_streaming_agent_row(agent, fields, widths)
    assert "test-agent" in result
    assert "local" in result


def test_format_streaming_agent_row_truncates_long_values() -> None:
    """_format_streaming_agent_row should truncate values that exceed column width when is_truncate is True."""
    long_name = "this-is-a-very-long-agent-name-that-exceeds-column-width"
    agent = make_test_agent_details(name=long_name)
    fields = ["name"]
    widths = {"name": 20}
    result_truncated = _format_streaming_agent_row(agent, fields, widths, is_truncate=True)
    assert result_truncated.endswith("... ")
    assert len(result_truncated) == 20

    result_full = _format_streaming_agent_row(agent, fields, widths, is_truncate=False)
    assert long_name in result_full


def test_compute_column_widths_respects_minimums() -> None:
    """_compute_column_widths should never go below minimum widths."""
    fields = ["name", "state"]
    widths = _compute_column_widths(fields, 120)
    assert widths["name"] >= 20
    assert widths["state"] >= 10


def test_compute_column_widths_distributes_extra_space_evenly() -> None:
    """_compute_column_widths should distribute extra space evenly across all columns."""
    fields = ["name", "state"]
    widths = _compute_column_widths(fields, 120)
    # Both columns should receive extra space beyond their minimums
    assert widths["name"] > 15
    assert widths["state"] > 10


# Tests for _StreamingHumanRenderer


def _create_streaming_renderer(
    fields: list[str],
    is_tty: bool,
    output: StringIO,
) -> _StreamingHumanRenderer:
    """Create and initialize a streaming renderer for tests."""
    return _StreamingHumanRenderer(fields=fields, is_tty=is_tty, output=output)


def test_streaming_renderer_non_tty_no_ansi_codes() -> None:
    """Non-TTY streaming output should contain no ANSI escape codes."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name", "state"], is_tty=False, output=captured)
    renderer.start()
    renderer(make_test_agent_details())
    renderer.finish()

    output = captured.getvalue()
    assert "\x1b" not in output
    assert "test-agent" in output
    assert "NAME" in output


def test_streaming_renderer_tty_includes_status_line() -> None:
    """TTY streaming output should include status line with ANSI codes."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=True, output=captured)
    renderer.start()

    output = captured.getvalue()
    assert "Searching..." in output


def test_streaming_renderer_tty_shows_count_after_agent() -> None:
    """TTY streaming should update status line with count after agent is received."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=True, output=captured)
    renderer.start()
    renderer(make_test_agent_details())

    output = captured.getvalue()
    assert "(1 found)" in output


def test_streaming_renderer_finish_no_agents_shows_no_agents_found(capsys) -> None:
    """Streaming renderer should indicate no agents when finishing with zero results."""
    captured = StringIO()

    renderer = _create_streaming_renderer(fields=["name"], is_tty=False, output=captured)
    renderer.start()
    renderer.finish()

    # write_human_line writes to sys.stdout, so check captured stdout
    stdout_output = capsys.readouterr().out
    assert "No agents found" in stdout_output


def test_streaming_renderer_thread_safety() -> None:
    """Streaming renderer should handle concurrent calls without data corruption."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=False, output=captured)
    renderer.start()

    # Send agents from multiple threads concurrently
    agent_count = 20
    threads: list[threading.Thread] = []
    for idx in range(agent_count):
        agent = make_test_agent_details(name=f"agent-{idx}")
        thread = threading.Thread(target=renderer, args=(agent,))
        threads.append(thread)

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    renderer.finish()

    output = captured.getvalue()
    # All agents should appear exactly once (header + 20 agent lines)
    lines = [line for line in output.strip().split("\n") if line.strip()]
    # 1 header + 20 agent rows
    assert len(lines) == agent_count + 1


def test_streaming_renderer_custom_fields() -> None:
    """Streaming renderer should respect custom field selection."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name", "type"], is_tty=False, output=captured)
    renderer.start()
    renderer(make_test_agent_details())
    renderer.finish()

    output = captured.getvalue()
    assert "NAME" in output
    assert "TYPE" in output
    assert "generic" in output


def test_streaming_renderer_limit_caps_output() -> None:
    """Streaming renderer with limit should stop displaying agents after limit is reached."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=False, output=captured)
    renderer.limit = 2
    renderer.start()

    renderer(make_test_agent_details(name="agent-1"))
    renderer(make_test_agent_details(name="agent-2"))
    renderer(make_test_agent_details(name="agent-3"))
    renderer(make_test_agent_details(name="agent-4"))

    renderer.finish()

    output = captured.getvalue()
    lines = [line for line in output.strip().split("\n") if line.strip()]
    # 1 header + 2 agent rows (limit=2, agents 3 and 4 are dropped)
    assert len(lines) == 3
    assert "agent-1" in output
    assert "agent-2" in output
    assert "agent-3" not in output
    assert "agent-4" not in output


def test_streaming_renderer_no_limit_shows_all() -> None:
    """Streaming renderer without limit should show all agents."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=False, output=captured)
    renderer.start()

    renderer(make_test_agent_details(name="agent-1"))
    renderer(make_test_agent_details(name="agent-2"))
    renderer(make_test_agent_details(name="agent-3"))

    renderer.finish()

    output = captured.getvalue()
    lines = [line for line in output.strip().split("\n") if line.strip()]
    # 1 header + 3 agent rows
    assert len(lines) == 4


def test_streaming_renderer_tty_erases_status_on_finish() -> None:
    """TTY streaming should erase the status line on finish."""
    captured = StringIO()
    renderer = _create_streaming_renderer(fields=["name"], is_tty=True, output=captured)
    renderer.start()
    renderer(make_test_agent_details())
    renderer.finish()

    output = captured.getvalue()
    # The final write should end with an erase-line sequence (no trailing status)
    assert output.endswith("\r\x1b[K")


# Tests for _should_use_streaming_mode


def test_should_use_streaming_mode_default_human() -> None:
    """Default HUMAN format without sort should use streaming mode."""
    assert _should_use_streaming_mode(output_format=OutputFormat.HUMAN, is_sort_explicit=False) is True


def test_should_use_streaming_mode_json_with_explicit_sort_uses_batch() -> None:
    """JSON format with explicit sort should use batch mode."""
    assert _should_use_streaming_mode(output_format=OutputFormat.JSON, is_sort_explicit=True) is False


def test_should_use_streaming_mode_with_explicit_sort_uses_batch() -> None:
    """--sort should force batch mode for sorted output."""
    assert _should_use_streaming_mode(output_format=OutputFormat.HUMAN, is_sort_explicit=True) is False


def test_should_use_streaming_mode_json_format_uses_batch() -> None:
    """JSON format should use batch mode."""
    assert _should_use_streaming_mode(output_format=OutputFormat.JSON, is_sort_explicit=False) is False


# Tests for _is_streaming_eligible


def test_is_streaming_eligible_no_sort() -> None:
    """_is_streaming_eligible should return True without an explicit sort."""
    assert _is_streaming_eligible(is_sort_explicit=False) is True


def test_is_streaming_eligible_explicit_sort_disables() -> None:
    """_is_streaming_eligible should return False when sort is explicit."""
    assert _is_streaming_eligible(is_sort_explicit=True) is False


# Tests for _render_format_template


def test_render_format_template_simple_field() -> None:
    """_render_format_template should expand a simple field."""
    agent = make_test_agent_details(name="my-agent")
    result = _render_format_template("{name}", agent)
    assert result == "my-agent"


def test_render_format_template_multiple_fields() -> None:
    """_render_format_template should expand multiple fields."""
    agent = make_test_agent_details(name="my-agent", state=AgentLifecycleState.RUNNING)
    result = _render_format_template("{name} {state}", agent)
    assert result == "my-agent RUNNING"


def test_render_format_template_nested_field() -> None:
    """_render_format_template should expand nested fields with dot notation."""
    agent = make_test_agent_details()
    result = _render_format_template("{host.name}", agent)
    assert result == "test-host"


def test_render_format_template_nested_host_field() -> None:
    """_render_format_template should resolve nested host fields."""
    agent = make_test_agent_details()
    result = _render_format_template("{host.provider_name}", agent)
    assert result == "local"


def test_render_format_template_unknown_field() -> None:
    """_render_format_template should resolve unknown fields to empty string."""
    agent = make_test_agent_details()
    result = _render_format_template("{nonexistent}", agent)
    assert result == ""


def test_render_format_template_format_spec() -> None:
    """_render_format_template should support format specifications."""
    agent = make_test_agent_details(name="hi")
    result = _render_format_template("{name:>10}", agent)
    assert result == "        hi"


def test_render_format_template_literal_braces() -> None:
    """_render_format_template should handle escaped braces."""
    agent = make_test_agent_details(name="my-agent")
    result = _render_format_template("{{literal}} {name}", agent)
    assert result == "{literal} my-agent"


def test_render_format_template_empty_template() -> None:
    """_render_format_template should handle empty template."""
    agent = make_test_agent_details()
    result = _render_format_template("", agent)
    assert result == ""


def test_render_format_template_literal_text_only() -> None:
    """_render_format_template should handle template with no fields."""
    agent = make_test_agent_details()
    result = _render_format_template("just text", agent)
    assert result == "just text"


def test_render_format_template_tab_separator() -> None:
    """_render_format_template should handle tab characters in templates."""
    agent = make_test_agent_details(name="my-agent", state=AgentLifecycleState.STOPPED)
    result = _render_format_template("{name}\t{state}", agent)
    assert result == "my-agent\tSTOPPED"


# Tests for _emit_template_output


def test_emit_template_output() -> None:
    """_emit_template_output should produce one line per agent, and nothing for empty list."""
    # Empty list produces no output
    empty_output = StringIO()
    _emit_template_output([], "{name}", output=empty_output)
    assert empty_output.getvalue() == ""

    # Multiple agents produce one line each
    agents = [
        make_test_agent_details(name="agent-alpha"),
        make_test_agent_details(name="agent-bravo"),
        make_test_agent_details(name="agent-charlie"),
    ]
    captured = StringIO()
    _emit_template_output(agents, "{name}", output=captured)

    lines = captured.getvalue().strip().split("\n")
    assert len(lines) == 3
    assert lines[0] == "agent-alpha"
    assert lines[1] == "agent-bravo"
    assert lines[2] == "agent-charlie"


# Tests for _StreamingTemplateEmitter


def test_streaming_template_emitter_writes_formatted_line() -> None:
    """_StreamingTemplateEmitter should write one template-expanded line per agent."""
    captured = StringIO()
    emitter = _StreamingTemplateEmitter(format_template="{name}\t{state}", output=captured)

    agent = make_test_agent_details(name="my-agent", state=AgentLifecycleState.RUNNING)
    emitter(agent)

    output = captured.getvalue()
    assert output == "my-agent\tRUNNING\n"


def test_streaming_template_emitter_multiple_agents() -> None:
    """_StreamingTemplateEmitter should write one line per agent call."""
    captured = StringIO()
    emitter = _StreamingTemplateEmitter(format_template="{name}", output=captured)

    emitter(make_test_agent_details(name="agent-one"))
    emitter(make_test_agent_details(name="agent-two"))
    emitter(make_test_agent_details(name="agent-three"))

    lines = captured.getvalue().strip().split("\n")
    assert len(lines) == 3
    assert lines[0] == "agent-one"
    assert lines[1] == "agent-two"
    assert lines[2] == "agent-three"


def test_streaming_template_emitter_limit_caps_output() -> None:
    """_StreamingTemplateEmitter with limit should stop emitting after limit is reached."""
    captured = StringIO()
    emitter = _StreamingTemplateEmitter(format_template="{name}", output=captured, limit=2)

    emitter(make_test_agent_details(name="agent-one"))
    emitter(make_test_agent_details(name="agent-two"))
    emitter(make_test_agent_details(name="agent-three"))

    lines = captured.getvalue().strip().split("\n")
    assert len(lines) == 2
    assert lines[0] == "agent-one"
    assert lines[1] == "agent-two"


def test_streaming_template_emitter_thread_safety() -> None:
    """_StreamingTemplateEmitter should handle concurrent calls without data corruption."""
    captured = StringIO()
    emitter = _StreamingTemplateEmitter(format_template="{name}", output=captured)

    agent_count = 50
    agents = [make_test_agent_details(name=f"agent-{i}") for i in range(agent_count)]

    threads = [threading.Thread(target=emitter, args=(agent,)) for agent in agents]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    output = captured.getvalue()
    lines = [line for line in output.strip().split("\n") if line]
    assert len(lines) == agent_count


# Tests for _format_value_as_string with dict and tuple values


def test_format_value_as_string_formats_dict_as_key_value_pairs() -> None:
    """_format_value_as_string should format dicts as 'key=value' pairs."""
    result = _format_value_as_string({"project": "mngr", "env": "prod"})
    assert result == "project=mngr, env=prod"


def test_format_value_as_string_returns_empty_for_empty_dict() -> None:
    """_format_value_as_string should return empty string for empty dicts."""
    result = _format_value_as_string({})
    assert result == ""


def test_format_value_as_string_formats_tuple_as_comma_separated() -> None:
    """_format_value_as_string should format tuples as comma-separated values."""
    result = _format_value_as_string(("USER", "AGENT", "SSH"))
    assert result == "USER, AGENT, SSH"


# Tests for _get_header_label


def test_get_header_label_returns_custom_label_for_known_fields() -> None:
    """_get_header_label should return custom labels for configured fields."""
    assert _get_header_label("host.name") == "HOST"
    assert _get_header_label("host.provider_name") == "PROVIDER"
    assert _get_header_label("host.tags") == "HOST LABELS"
    assert _get_header_label("labels") == "LABELS"
    assert _get_header_label("labels.project") == "PROJECT"


def test_get_header_label_returns_uppercased_field_for_unknown_fields() -> None:
    """_get_header_label should uppercase and replace dots with spaces for unknown fields."""
    assert _get_header_label("name") == "NAME"
    assert _get_header_label("some.nested.field") == "SOME NESTED FIELD"


def test_get_header_label_custom_headers_override_builtin() -> None:
    """_get_header_label should prefer custom_headers over _HEADER_LABELS."""
    custom = {"labels.project": "MY PROJECT", "labels.env": "ENV"}
    assert _get_header_label("labels.project", custom) == "MY PROJECT"
    assert _get_header_label("labels.env", custom) == "ENV"
    # Builtin labels still work for fields not in custom_headers
    assert _get_header_label("host.name", custom) == "HOST"
    # Unknown fields still use the fallback
    assert _get_header_label("some.field", custom) == "SOME FIELD"


# Tests for _get_field_value with tags


def test_get_field_value_formats_host_tags_as_key_value_pairs() -> None:
    """_get_field_value should format host.tags dict as 'key=value' pairs."""
    agent = make_test_agent_details(host_tags={"project": "mngr"})
    result = _get_field_value(agent, "host.tags")
    assert result == "project=mngr"


def test_get_field_value_returns_empty_for_empty_tags() -> None:
    """_get_field_value should return empty string for empty tags."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "host.tags")
    assert result == ""


# Tests for --project and --host-label CLI option parsing


def test_project_option_generates_cel_filter(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--project should filter to agents with the specified project label."""
    # Use --project with a non-existent project to verify the filter works
    # (should return no agents since no local agents have this label)
    result = cli_runner.invoke(
        list_command,
        ["--project", "nonexistent-project-849213"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "No agents found" in result.output


def test_host_label_option_generates_cel_filter(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--host-label should filter to agents with the specified host label key=value."""
    result = cli_runner.invoke(
        list_command,
        ["--host-label", "env=nonexistent-849213"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "No agents found" in result.output


def test_host_label_option_rejects_invalid_format(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--host-label should reject values not in KEY=VALUE format."""
    result = cli_runner.invoke(
        list_command,
        ["--host-label", "invalid-no-equals"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "KEY=VALUE" in result.output


# Tests for --label CLI option parsing


def test_label_option_generates_cel_filter(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--label should filter to agents with the specified label key=value."""
    result = cli_runner.invoke(
        list_command,
        ["--label", "env=nonexistent-293847"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "No agents found" in result.output


def test_label_option_rejects_invalid_format(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--label should reject values not in KEY=VALUE format."""
    result = cli_runner.invoke(
        list_command,
        ["--label", "invalid-no-equals"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "KEY=VALUE" in result.output


# Tests for labels display in _get_field_value


def test_get_field_value_formats_labels_as_key_value_pairs() -> None:
    """_get_field_value should format labels dict as 'key=value' pairs."""
    agent = make_test_agent_details(labels={"project": "mngr"})
    result = _get_field_value(agent, "labels")
    assert result == "project=mngr"


def test_get_field_value_returns_empty_for_empty_labels() -> None:
    """_get_field_value should return empty string for empty labels."""
    agent = make_test_agent_details()
    result = _get_field_value(agent, "labels")
    assert result == ""


def test_get_field_value_formats_multiple_labels() -> None:
    """_get_field_value should format multiple labels as comma-separated pairs."""
    agent = make_test_agent_details(labels={"project": "mngr", "env": "prod"})
    result = _get_field_value(agent, "labels")
    # Dict ordering is guaranteed in Python 3.7+ so we can check exact output
    assert "project=mngr" in result
    assert "env=prod" in result


def test_get_field_value_accesses_specific_label() -> None:
    """_get_field_value should access a specific label via dot notation."""
    agent = make_test_agent_details(labels={"project": "mngr", "env": "prod"})
    result = _get_field_value(agent, "labels.project")
    assert result == "mngr"


def test_get_field_value_returns_empty_for_missing_label() -> None:
    """_get_field_value should return empty for a label key that does not exist."""
    agent = make_test_agent_details(labels={"project": "mngr"})
    result = _get_field_value(agent, "labels.nonexistent")
    assert result == ""


def test_get_field_value_resolves_bare_project_alias() -> None:
    """The bare `project` field should resolve to the project label via the alias."""
    agent = make_test_agent_details(labels={"project": "mngr"})
    assert _get_field_value(agent, "project") == "mngr"


def test_get_header_label_for_bare_project_alias() -> None:
    """The bare `project` field should use the PROJECT header (via the alias)."""
    assert _get_header_label("project") == "PROJECT"


# Fake api_list_agents for CLI-level list command output formatting tests


class FakeApiListAgents:
    """Replacement for api_list_agents that returns pre-built agents.

    When the list command calls api_list_agents, this callable returns a
    ListResult containing the pre-configured agents. If the caller passes
    an on_agent callback (streaming mode), agents are delivered via that
    callback as well.
    """

    def __init__(self, agents: list[AgentDetails]) -> None:
        self.agents = agents

    def __call__(self, **kwargs: Any) -> ListResult:
        result = ListResult(agents=list(self.agents))
        on_agent: Callable[[AgentDetails], None] | None = kwargs.get("on_agent")
        if on_agent is not None:
            for agent in self.agents:
                on_agent(agent)
        return result


def _patch_list_agents(monkeypatch: pytest.MonkeyPatch, agents: list[AgentDetails]) -> None:
    """Replace api_list_agents with a fake that returns the given agents."""
    monkeypatch.setattr("imbue.mngr.cli.list.api_list_agents", FakeApiListAgents(agents))


# CLI-level tests: list_command output formatting with monkeypatched agents


def test_list_command_json_format_with_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format json should emit JSON with agent data."""
    agents = [
        make_test_agent_details(name="alpha", state=AgentLifecycleState.RUNNING),
        make_test_agent_details(name="bravo", state=AgentLifecycleState.STOPPED),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "json", "--sort", "name"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    output = json.loads(result.output)
    assert len(output["agents"]) == 2
    names = [a["name"] for a in output["agents"]]
    assert "alpha" in names
    assert "bravo" in names


def test_list_command_json_format_publishes_exactly_the_five_fields_of_a_background_task(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    background_task = BackgroundTask(
        name="task-abc",
        kind=BackgroundTaskKind.SUBAGENT,
        native_type="cloud session",
        started_at=datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc),
        last_seen_at=datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
    )
    _patch_list_agents(
        monkeypatch,
        [
            make_test_agent_details(
                name="alpha",
                state=AgentLifecycleState.RUNNING_BACKGROUND,
                background_tasks=(background_task, BackgroundTask(name="task-def")),
            )
        ],
    )

    result = cli_runner.invoke(list_command, ["--format", "json"], obj=plugin_manager, catch_exceptions=False)

    assert result.exit_code == 0
    agent = json.loads(result.output)["agents"][0]
    assert "leases" not in agent
    assert agent["background_tasks"] == [
        {
            "name": "task-abc",
            "kind": "SUBAGENT",
            "native_type": "cloud session",
            "started_at": "2026-01-02T11:00:00Z",
            "last_seen_at": "2026-01-02T12:00:00Z",
        },
        {
            "name": "task-def",
            "kind": "OTHER",
            "native_type": "",
            "started_at": None,
            "last_seen_at": None,
        },
    ]


def test_list_command_sorts_numeric_field_numerically(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mngr ls --sort 'idle_seconds asc'` must order a numeric field numerically.

    Drives the real list command end-to-end. Uses 2 / 10 / 100: numerically
    2 < 10 < 100, but as strings "10" < "100" < "2", so a string sort would
    mis-order them.
    """
    agents = [
        make_test_agent_details(name="large", idle_seconds=100),
        make_test_agent_details(name="medium", idle_seconds=10),
        make_test_agent_details(name="small", idle_seconds=2),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "json", "--sort", "idle_seconds asc", "--fields", "name,idle_seconds"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    output = json.loads(result.output)
    idle_values = [agent["idle_seconds"] for agent in output["agents"]]
    assert idle_values == [2, 10, 100]
    assert [agent["name"] for agent in output["agents"]] == ["small", "medium", "large"]


def test_list_command_jsonl_format_with_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format jsonl should emit one JSON line per agent."""
    agents = [
        make_test_agent_details(name="agent-one"),
        make_test_agent_details(name="agent-two"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "jsonl"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = [line for line in result.output.strip().split("\n") if line.strip()]
    assert len(lines) == 2
    parsed_names = {json.loads(line)["name"] for line in lines}
    assert parsed_names == {"agent-one", "agent-two"}


def test_list_command_human_format_table_with_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format human --sort name should emit a table with default fields."""
    agents = [
        make_test_agent_details(name="my-agent", state=AgentLifecycleState.RUNNING),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--sort", "name"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    # Default human format includes NAME, STATE, HOST, PROVIDER headers
    assert "NAME" in result.output
    assert "STATE" in result.output
    assert "my-agent" in result.output
    assert "RUNNING" in result.output


def test_list_command_human_format_custom_fields(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --fields name,type --sort name should show only specified columns."""
    agents = [
        make_test_agent_details(name="field-test"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--fields", "name,type", "--sort", "name"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "NAME" in result.output
    assert "TYPE" in result.output
    assert "field-test" in result.output
    assert "generic" in result.output
    # Should not contain default fields that were not requested
    assert "PROVIDER" not in result.output


def test_list_command_custom_header_overrides_default(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --header labels.project=PROJ should override the default PROJECT header."""
    agents = [
        make_test_agent_details(name="header-test", labels={"project": "myproj"}),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--sort", "name", "--header", "labels.project=PROJ"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "PROJ" in result.output
    assert "myproj" in result.output


def test_list_command_header_option_rejects_invalid_format(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--header should reject values not in FIELD=LABEL format."""
    result = cli_runner.invoke(
        list_command,
        ["--header", "invalid-no-equals"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "FIELD=LABEL" in result.output


def test_list_command_template_format_with_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format '{name}\\t{state}' should produce template-expanded lines."""
    agents = [
        make_test_agent_details(name="tpl-agent", state=AgentLifecycleState.RUNNING),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "{name}\\t{state}"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "tpl-agent\tRUNNING" in result.output


def test_list_command_json_format_with_sort(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format json --sort name should sort agents ascending."""
    agents = [
        make_test_agent_details(name="zeta"),
        make_test_agent_details(name="alpha"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "json", "--sort", "name"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    output = json.loads(result.output)
    names = [a["name"] for a in output["agents"]]
    assert names == ["alpha", "zeta"]


def test_list_command_json_format_with_limit(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format json --sort name --limit 1 should return only one agent."""
    agents = [
        make_test_agent_details(name="first"),
        make_test_agent_details(name="second"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "json", "--sort", "name", "--limit", "1"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    output = json.loads(result.output)
    assert len(output["agents"]) == 1


def test_list_command_jsonl_format_with_limit(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format jsonl --limit 1 should emit at most one JSONL line."""
    agents = [
        make_test_agent_details(name="first"),
        make_test_agent_details(name="second"),
        make_test_agent_details(name="third"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "jsonl", "--limit", "1"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = [line for line in result.output.strip().split("\n") if line.strip()]
    assert len(lines) == 1


def test_list_command_template_format_with_sort_falls_back_to_batch(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --format template --sort name should use batch mode and sort."""
    agents = [
        make_test_agent_details(name="zz-last"),
        make_test_agent_details(name="aa-first"),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--format", "{name}", "--sort", "name"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = [line for line in result.output.strip().split("\n") if line.strip()]
    assert len(lines) == 2
    assert lines[0] == "aa-first"
    assert lines[1] == "zz-last"


def test_list_command_human_streaming_with_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list (default human, no sort) should use streaming mode and show agents."""
    agents = [
        make_test_agent_details(name="stream-agent", state=AgentLifecycleState.RUNNING),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        [],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "stream-agent" in result.output
    assert "NAME" in result.output


# Tests for --headless CLI flag


def test_headless_flag_is_accepted_by_list_command(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--headless flag should be accepted by the list command without errors."""
    result = cli_runner.invoke(
        list_command,
        ["--headless"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0


def test_list_command_json_format_no_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list --format json with no agents should output empty agents array."""
    result = cli_runner.invoke(
        list_command,
        ["--format", "json"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    data = json.loads(result.output.strip())
    assert data["agents"] == []


def test_list_command_format_template_no_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list --format with a template string and no agents should produce empty output."""
    result = cli_runner.invoke(
        list_command,
        ["--format", "{name}"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    # Template mode produces no output for zero agents
    assert result.output.strip() == ""


def test_list_command_ids_flag(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --ids should print only agent IDs, one per line."""
    agents = [
        make_test_agent_details(name="alpha", state=AgentLifecycleState.RUNNING),
        make_test_agent_details(name="bravo", state=AgentLifecycleState.STOPPED),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--ids"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert len(lines) == 2
    # Each line should be an agent ID (starts with "agent-")
    for line in lines:
        assert line.startswith("agent-")


def test_list_command_addrs_flag(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list --addrs should print only agent addresses (name@host.provider), one per line."""
    agents = [
        make_test_agent_details(name="alpha", state=AgentLifecycleState.RUNNING),
    ]
    _patch_list_agents(monkeypatch, agents)

    result = cli_runner.invoke(
        list_command,
        ["--addrs"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert len(lines) == 1
    assert lines[0] == "alpha@test-host.local"


def test_list_command_ids_and_addrs_mutually_exclusive(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list --ids --addrs should fail with a usage error."""
    result = cli_runner.invoke(
        list_command,
        ["--ids", "--addrs"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


@pytest.mark.parametrize(
    "shorthand_flag",
    ["--ids", "--addrs"],
)
def test_list_command_shorthand_flag_rejects_format(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    shorthand_flag: str,
) -> None:
    """--ids/--addrs should reject an explicit --format option."""
    result = cli_runner.invoke(
        list_command,
        [shorthand_flag, "--format", "json"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "cannot be combined with --format" in result.output


def test_emit_human_output_empty_list_is_noop(capsys: pytest.CaptureFixture[str]) -> None:
    """_emit_human_output with empty agents list should produce no output."""
    _emit_human_output([], fields=["name", "state"])
    captured = capsys.readouterr()
    assert captured.out == ""


def test_list_schema_json_lists_referenceable_fields(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """`mngr list --schema --format json` dumps the field catalog without touching agents."""
    result = cli_runner.invoke(
        list_command,
        ["--schema", "--format", "json"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    rows_by_key = {row["key"]: row for row in output["schema"]}
    # Live model fields (including a deeply nested one) and a computed field.
    assert {"name", "host.resource.cpu.count"} <= set(rows_by_key)
    assert rows_by_key["age"]["contexts"] == "cel"
    assert rows_by_key["name"]["contexts"] == "cel, template"


def test_list_schema_rejects_agent_selection_options(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """`--schema` is a static field dump; combining it with a filter is a UsageError."""
    result = cli_runner.invoke(
        list_command,
        ["--schema", "--running"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "--schema lists fields and cannot be combined with" in result.output


# Provider error rendering + exit-code selection


def _provider_error(
    provider: str, *, is_inaccessible: bool, short_reason: str | None, remediation: str | None
) -> ProviderErrorInfo:
    """Build a ProviderErrorInfo for rendering / exit-code tests."""
    return ProviderErrorInfo(
        exception_type="ProviderNotAuthorizedError" if is_inaccessible else "RuntimeError",
        message=f"{provider} failed",
        is_provider_inaccessible=is_inaccessible,
        provider_name=ProviderInstanceName(provider),
        short_reason=short_reason,
        short_remediation=remediation,
    )


def test_format_provider_error_line_includes_reason_remediation_and_disable_hint() -> None:
    """The concise line shows provider, reason, remediation, and the disable hint."""
    error = _provider_error(
        "aws", is_inaccessible=True, short_reason="AWS credentials not configured", remediation="run `aws configure`"
    )
    line = _format_provider_error_line(error)
    assert line == (
        "aws: AWS credentials not configured — run `aws configure` "
        "(disable: mngr config set --scope user providers.aws.is_enabled false)"
    )


def test_format_provider_error_line_collapses_multiline_reason_to_first_line() -> None:
    """A multi-line message stays a single glanceable line."""
    error = _provider_error("azure", is_inaccessible=True, short_reason="first line\nsecond line", remediation=None)
    line = _format_provider_error_line(error)
    assert line.startswith("azure: first line ")
    assert "\n" not in line


def test_format_list_error_line_falls_back_to_message_for_non_provider_errors() -> None:
    """A plain ErrorInfo (not provider-scoped) renders its message verbatim."""
    error = ErrorInfo(exception_type="RuntimeError", message="something broke")
    assert _format_list_error_line(error) == "something broke"


def test_render_list_errors_block_is_plain_when_color_disabled() -> None:
    """Without color the block is the Errors: heading plus one indented line per error, no ANSI codes."""
    errors = [_provider_error("aws", is_inaccessible=True, short_reason="creds", remediation="run x")]
    block = _render_list_errors_block(errors, is_color_enabled=False)
    assert block.startswith("Errors:\n  aws: creds")
    assert ERROR_COLOR not in block
    assert RESET_COLOR not in block


def test_render_list_errors_block_is_red_when_color_enabled() -> None:
    """With color enabled the whole block is wrapped in the bold-red error color, matching MngrError.show."""
    errors = [_provider_error("aws", is_inaccessible=True, short_reason="creds", remediation="run x")]
    block = _render_list_errors_block(errors, is_color_enabled=True)
    assert block.startswith(ERROR_COLOR)
    assert block.endswith(RESET_COLOR)
    assert "Errors:" in block


def test_exit_code_for_list_errors_success_when_empty() -> None:
    assert _exit_code_for_list_errors([]) == EXIT_CODE_SUCCESS


def test_exit_code_for_list_errors_inaccessible_when_all_inaccessible() -> None:
    errors = [
        _provider_error("aws", is_inaccessible=True, short_reason="creds", remediation=None),
        _provider_error("gcp", is_inaccessible=True, short_reason="creds", remediation=None),
    ]
    assert _exit_code_for_list_errors(errors) == EXIT_CODE_PROVIDER_INACCESSIBLE


def test_exit_code_for_list_errors_generic_when_any_non_inaccessible() -> None:
    """A mix of an auth failure and a generic failure exits with the generic error code."""
    errors = [
        _provider_error("aws", is_inaccessible=True, short_reason="creds", remediation=None),
        _provider_error("docker", is_inaccessible=False, short_reason=None, remediation=None),
    ]
    assert _exit_code_for_list_errors(errors) == EXIT_CODE_ERROR


# --hosts view


def test_list_command_hosts_view_json_lists_agent_less_local_host(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--hosts enumerates hosts (not agents): the agent-less local host gets a row.

    This is the property the agent-scoped list cannot provide -- a host with no
    agents never appears there -- and the one minds' startup reconcile depends
    on to see half-built hosts.
    """
    result = cli_runner.invoke(
        list_command,
        ["--hosts", "--format", "json"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    output = json.loads(result.output)
    local_rows = [row for row in output["hosts"] if row["provider"] == "local"]
    assert len(local_rows) == 1
    row = local_rows[0]
    assert row["name"] == "localhost"
    assert row["id"].startswith("host-")
    assert row["agents"] == []
    assert row["labels"] == {}
    assert row["state"] is not None


def test_list_command_hosts_view_jsonl_emits_one_host_event_per_row(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    result = cli_runner.invoke(
        list_command,
        ["--hosts", "--format", "jsonl"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    lines = [json.loads(line) for line in result.output.strip().splitlines() if line.strip()]
    local_rows = [row for row in lines if row.get("provider") == "local"]
    assert len(local_rows) == 1
    assert local_rows[0]["event"] == "host"
    assert local_rows[0]["name"] == "localhost"


def test_list_command_hosts_view_human_renders_host_table(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    result = cli_runner.invoke(
        list_command,
        ["--hosts"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "localhost" in result.output
    assert "PROVIDER" in result.output


def test_list_command_hosts_view_rejects_agent_selection_options(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    result = cli_runner.invoke(
        list_command,
        ["--hosts", "--ids"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "--hosts lists hosts and cannot be combined with" in result.output
    assert "--ids" in result.output

    result_filter = cli_runner.invoke(
        list_command,
        ["--hosts", "--running"],
        obj=plugin_manager,
    )
    assert result_filter.exit_code != 0
    assert "--running" in result_filter.output


def test_list_command_schema_rejects_hosts_view(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    result = cli_runner.invoke(
        list_command,
        ["--schema", "--hosts"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "--schema lists fields and cannot be combined with" in result.output
    assert "--hosts" in result.output


@pytest.mark.tmux
def test_the_address_list_prints_resolves_when_the_host_record_names_the_host(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    local_host: Host,
    temp_mngr_ctx: MngrContext,
) -> None:
    """``list --addrs`` and address resolution must agree on the local host's name.

    A host dir built by an outer provider (a workspace container) records the name
    that provider gave the host, not ``localhost``, and ``list`` prints that name.
    """
    agent_id, _events_dir = create_agent_with_sample_transcript(local_host.host_dir, agent_name="chatty")
    record_host_name(local_host, "workspace-1")

    result = cli_runner.invoke(
        list_command, ["--addrs", "--provider", "local"], obj=plugin_manager, catch_exceptions=False
    )

    assert result.exit_code == 0, result.output
    (printed_address,) = result.output.strip().splitlines()
    assert printed_address == "chatty@workspace-1.local"
    _host_ref, agent_ref = find_one_agent(parse_agent_address(printed_address), temp_mngr_ctx)
    assert agent_ref.agent_id == agent_id


def _set_mtime(path: Path, mtime: int) -> None:
    os.utime(path, (mtime, mtime))


@pytest.mark.tmux
def test_list_reports_when_each_agents_transcript_stream_was_last_written(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    local_host: Host,
) -> None:
    """The newest write across a stream's segments, whichever harness wrote it, and never the converter's log."""
    _claude_id, claude_stream_dir = create_agent_with_rotated_sample_transcript(local_host.host_dir, "claude-chat")
    (claude_rotated_segment,) = claude_stream_dir.glob("events.jsonl.*")
    _set_mtime(claude_stream_dir / "events.jsonl", 1767355200)
    _set_mtime(claude_rotated_segment, 1767358800)

    _codex_id, codex_stream_dir = create_agent_with_events_dir(
        local_host.host_dir, "codex-chat", events_source="codex/common_transcript"
    )
    (codex_stream_dir / "events.jsonl").write_text("{}\n")
    _set_mtime(codex_stream_dir / "events.jsonl", 1767362400)
    converter_log_dir = codex_stream_dir.parent.parent / "logs" / "common_transcript"
    converter_log_dir.mkdir(parents=True)
    (converter_log_dir / "events.jsonl").write_text("{}\n")
    _set_mtime(converter_log_dir / "events.jsonl", 1767400000)

    create_agent_with_events_dir(local_host.host_dir, "no-chat-yet")

    result = cli_runner.invoke(
        list_command,
        ["--provider", "local", "--sort", "name", "--format", "{name}|{transcript_updated_time}"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines() == [
        "claude-chat|2026-01-02 13:00:00+00:00",
        "codex-chat|2026-01-02 14:00:00+00:00",
        "no-chat-yet|",
    ]
