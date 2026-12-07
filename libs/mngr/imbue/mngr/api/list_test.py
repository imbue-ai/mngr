from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from threading import Lock
from typing import Any

import pluggy
import pytest
from inline_snapshot import snapshot

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.mngr import hookimpl
from imbue.mngr.api.discover import _all_identifiers_found
from imbue.mngr.api.discover import _discover_provider_hosts_and_agents
from imbue.mngr.api.discover import discover_by_address
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.discover import warn_on_duplicate_host_names
from imbue.mngr.api.discovery_events import get_discovery_events_path
from imbue.mngr.api.find import find_all_agents
from imbue.mngr.api.find import find_one_agent
from imbue.mngr.api.list import AgentErrorInfo
from imbue.mngr.api.list import ErrorInfo
from imbue.mngr.api.list import HostErrorInfo
from imbue.mngr.api.list import ListResult
from imbue.mngr.api.list import ProviderErrorInfo
from imbue.mngr.api.list import _AGENT_SCHEMALESS_PATHS
from imbue.mngr.api.list import _ListAgentsParams
from imbue.mngr.api.list import _apply_cel_filters
from imbue.mngr.api.list import _collect_and_emit_details_for_host
from imbue.mngr.api.list import _construct_discover_and_emit_for_provider
from imbue.mngr.api.list import _handle_listing_error
from imbue.mngr.api.list import _maybe_write_provider_discovery_snapshots
from imbue.mngr.api.list import _process_host_with_error_handling
from imbue.mngr.api.list import agent_details_to_cel_context
from imbue.mngr.api.list import build_agent_cel_context
from imbue.mngr.api.list import list_agents
from imbue.mngr.cli.exit_codes import EXIT_CODE_ERROR
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.config.provider_config_registry import _provider_config_registry
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import EXIT_CODE_TARGET_NOT_FOUND
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderDiscoveryError
from imbue.mngr.errors import ProviderEmptyError
from imbue.mngr.errors import ProviderNotAuthorizedError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.errors import UserInputError
from imbue.mngr.errors import parse_provider_unavailable_reason
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CpuResources
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.provider_backend import ProviderBackendInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import ErrorBehavior
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.providers.local.backend import LOCAL_BACKEND_NAME
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.providers.mock_provider_test import make_offline_host
from imbue.mngr.providers.published_ports import record_published_endpoints_on_host
from imbue.mngr.providers.registry import _backend_registry
from imbue.mngr.utils.cel_utils import TolerantMapType
from imbue.mngr.utils.cel_utils import compile_cel_filters
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import make_test_agent_details

# Helpers


def _make_host_details() -> HostDetails:
    return HostDetails(
        id=HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName("local"),
    )


def _make_agent_details(name: str, host_details: HostDetails) -> AgentDetails:
    return AgentDetails(
        id=AgentId.generate(),
        name=AgentName(name),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch=f"mngr/{name}",
        create_time=datetime.now(timezone.utc),
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        host=host_details,
    )


# Duplicate Host Name Warning Tests


def _make_discovered_host(
    host_name: str,
    provider_name: str = "modal",
) -> DiscoveredHost:
    return DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName(host_name),
        provider_name=ProviderInstanceName(provider_name),
    )


def _make_discovered_agent(host_id: HostId, provider_name: str = "modal") -> DiscoveredAgent:
    return DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName(provider_name),
    )


def test_warn_on_duplicate_host_names_no_warning_for_unique_names() -> None:
    """warn_on_duplicate_host_names should not warn when all host names are unique."""
    ref_alpha = _make_discovered_host("host-alpha")
    ref_beta = _make_discovered_host("host-beta")
    ref_gamma = _make_discovered_host("host-gamma")
    agents_by_host = {
        ref_alpha: [_make_discovered_agent(ref_alpha.host_id)],
        ref_beta: [_make_discovered_agent(ref_beta.host_id)],
        ref_gamma: [_make_discovered_agent(ref_gamma.host_id)],
    }

    with capture_loguru(level="WARNING") as log_output:
        warn_on_duplicate_host_names(agents_by_host)

    assert "Duplicate host name" not in log_output.getvalue()


def test_warn_on_duplicate_host_names_warns_on_duplicate_within_same_provider() -> None:
    """warn_on_duplicate_host_names should warn when the same name appears twice on the same provider."""
    ref_dup_1 = _make_discovered_host("duplicated-name", "modal")
    ref_dup_2 = _make_discovered_host("duplicated-name", "modal")
    ref_unique = _make_discovered_host("unique-name", "modal")
    agents_by_host = {
        ref_dup_1: [_make_discovered_agent(ref_dup_1.host_id)],
        ref_dup_2: [_make_discovered_agent(ref_dup_2.host_id)],
        ref_unique: [_make_discovered_agent(ref_unique.host_id)],
    }

    with capture_loguru(level="WARNING") as log_output:
        warn_on_duplicate_host_names(agents_by_host)

    output = log_output.getvalue()
    assert "Duplicate host name" in output
    assert "duplicated-name" in output
    assert "modal" in output


def test_warn_on_duplicate_host_names_no_warning_for_same_name_on_different_providers() -> None:
    """warn_on_duplicate_host_names should not warn when the same name exists on different providers."""
    ref_modal = _make_discovered_host("shared-name", "modal")
    ref_docker = _make_discovered_host("shared-name", "docker")
    agents_by_host = {
        ref_modal: [_make_discovered_agent(ref_modal.host_id, "modal")],
        ref_docker: [_make_discovered_agent(ref_docker.host_id, "docker")],
    }

    with capture_loguru(level="WARNING") as log_output:
        warn_on_duplicate_host_names(agents_by_host)

    assert "Duplicate host name" not in log_output.getvalue()


def test_warn_on_duplicate_host_names_empty_input() -> None:
    """warn_on_duplicate_host_names should not warn with an empty input."""
    with capture_loguru(level="WARNING") as log_output:
        warn_on_duplicate_host_names({})

    assert "Duplicate host name" not in log_output.getvalue()


def test_warn_on_duplicate_host_names_no_warning_when_destroyed_host_shares_name() -> None:
    """warn_on_duplicate_host_names should not warn when a destroyed host (no agents) shares a name with an active host."""
    ref_destroyed = _make_discovered_host("reused-name", "modal")
    ref_active = _make_discovered_host("reused-name", "modal")
    agents_by_host: dict[DiscoveredHost, list[DiscoveredAgent]] = {
        ref_destroyed: [],
        ref_active: [_make_discovered_agent(ref_active.host_id)],
    }

    with capture_loguru(level="WARNING") as log_output:
        warn_on_duplicate_host_names(agents_by_host)

    assert "Duplicate host name" not in log_output.getvalue()


# ErrorInfo Tests


def test_error_info_build_creates_correct_error_from_exception() -> None:
    """ErrorInfo.build() should capture the exception type and message."""
    exception = RuntimeError("something went wrong")
    error = ErrorInfo.build(exception)
    assert error.exception_type == "RuntimeError"
    assert error.message == "something went wrong"


def test_error_info_build_captures_custom_exception_type() -> None:
    """ErrorInfo.build() should capture custom exception class names."""
    exception = ValueError("bad value")
    error = ErrorInfo.build(exception)
    assert error.exception_type == "ValueError"
    assert error.message == "bad value"


# ProviderErrorInfo Tests


def test_provider_error_info_build_for_provider() -> None:
    """ProviderErrorInfo.build_for_provider() should include the provider name."""
    exception = ConnectionError("cannot connect")
    provider_name = ProviderInstanceName("my-provider")
    error = ProviderErrorInfo.build_for_provider(exception, provider_name)
    assert error.exception_type == "ConnectionError"
    assert error.message == "cannot connect"
    assert error.provider_name == provider_name


def test_provider_error_info_from_not_authorized_carries_structured_fields() -> None:
    """A ProviderNotAuthorizedError yields a provider-inaccessible ErrorInfo with concise fields and help text."""
    provider_name = ProviderInstanceName("my-cloud")
    exception = ProviderNotAuthorizedError(
        provider_name,
        reason="credentials not configured",
        short_remediation="run `cloud login`",
    )
    error = ProviderErrorInfo.build_for_provider(exception, provider_name)
    assert error.is_provider_inaccessible is True
    assert error.short_reason == "credentials not configured"
    assert error.short_remediation == "run `cloud login`"
    assert error.help_text is not None
    assert "is_enabled false" in error.help_text


def test_provider_error_info_from_generic_exception_is_not_inaccessible() -> None:
    """A non-provider-unavailable failure is not flagged inaccessible and carries no concise reason."""
    error = ProviderErrorInfo.build_for_provider(RuntimeError("boom"), ProviderInstanceName("my-cloud"))
    assert error.is_provider_inaccessible is False
    assert error.short_reason is None
    assert error.short_remediation is None
    assert error.help_text is None


# HostErrorInfo Tests


def test_host_error_info_build_for_host() -> None:
    """HostErrorInfo.build_for_host() should include the host ID."""
    exception = TimeoutError("host unreachable")
    host_id = HostId.generate()
    error = HostErrorInfo.build_for_host(exception, host_id)
    assert error.exception_type == "TimeoutError"
    assert error.message == "host unreachable"
    assert error.host_id == host_id


# AgentErrorInfo Tests


def test_agent_error_info_build_for_agent() -> None:
    """AgentErrorInfo.build_for_agent() should include the agent ID."""
    exception = OSError("agent process died")
    agent_id = AgentId.generate()
    error = AgentErrorInfo.build_for_agent(exception, agent_id)
    assert error.exception_type == "OSError"
    assert error.message == "agent process died"
    assert error.agent_id == agent_id


# ListResult Tests


def test_list_result_initializes_with_empty_lists() -> None:
    """ListResult should initialize with empty agents and errors lists."""
    result = ListResult()
    assert result.agents == []
    assert result.errors == []


def test_list_result_allows_appending() -> None:
    """ListResult agents and errors lists should be mutable."""
    result = ListResult()
    host_details = _make_host_details()
    agent = _make_agent_details("test-agent", host_details)
    result.agents.append(agent)
    assert len(result.agents) == 1
    assert result.agents[0].name == AgentName("test-agent")

    error = ErrorInfo.build(RuntimeError("oops"))
    result.errors.append(error)
    assert len(result.errors) == 1


# agent_details_to_cel_context Tests


def test_agent_details_to_cel_context_basic_fields() -> None:
    """agent_details_to_cel_context should convert AgentDetails to a dict with basic fields."""
    host_details = _make_host_details()
    agent = _make_agent_details("my-agent", host_details)
    context = agent_details_to_cel_context(agent)

    assert context["name"] == "my-agent"
    assert context["type"] == "claude"
    assert context["state"] == "RUNNING"
    assert context["command"] == "sleep 100"


def test_agent_details_to_cel_context_computes_age() -> None:
    """agent_details_to_cel_context should compute 'age' from create_time."""
    host_details = _make_host_details()
    create_time = datetime.now(timezone.utc) - timedelta(hours=2)
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("aging-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch=None,
        create_time=create_time,
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        host=host_details,
    )
    context = agent_details_to_cel_context(agent)

    assert "age" in context
    # Age should be approximately 7200 seconds (2 hours), with some tolerance
    assert context["age"] > 7000
    assert context["age"] < 7400


def test_agent_details_to_cel_context_computes_runtime() -> None:
    """agent_details_to_cel_context should set 'runtime' from runtime_seconds."""
    host_details = _make_host_details()
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("running-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch="feature/custom-work",
        create_time=datetime.now(timezone.utc),
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        runtime_seconds=3600.0,
        host=host_details,
    )
    context = agent_details_to_cel_context(agent)

    assert context["runtime"] == 3600.0


def test_agent_details_to_cel_context_computes_idle() -> None:
    """agent_details_to_cel_context should compute 'idle' from activity times."""
    host_details = _make_host_details()
    activity_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("idle-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch="mngr/idle-agent",
        create_time=datetime.now(timezone.utc),
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        user_activity_time=activity_time,
        host=host_details,
    )
    context = agent_details_to_cel_context(agent)

    assert "idle" in context
    # Idle should be approximately 300 seconds (5 minutes)
    assert context["idle"] > 280
    assert context["idle"] < 320


def test_agent_details_to_cel_context_exposes_project_alias() -> None:
    """agent_details_to_cel_context should expose labels.project as the bare `project` alias.

    Mirrors the host.provider alias and the --project filter flag, so CEL filters
    and sorts can reference `project` directly. The key is always present (None
    when the label is unset), matching how optional scalar fields appear.
    """
    host_details = _make_host_details()
    with_project = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("proj-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch=None,
        create_time=datetime.now(timezone.utc),
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        labels={"project": "mngr"},
        host=host_details,
    )
    assert agent_details_to_cel_context(with_project)["project"] == "mngr"

    without_project = with_project.model_copy_update(to_update(with_project.field_ref().labels, {}))
    assert agent_details_to_cel_context(without_project)["project"] is None


def test_a_cel_filter_can_ask_what_kind_of_background_task_an_agent_left_running() -> None:
    shell_held = make_test_agent_details(
        name="shell-held",
        state=AgentLifecycleState.RUNNING_BACKGROUND,
        background_tasks=(BackgroundTask(name="task-abc", kind=BackgroundTaskKind.SHELL, native_type="shell"),),
    )
    monitor_held = make_test_agent_details(
        name="monitor-held",
        state=AgentLifecycleState.RUNNING_BACKGROUND,
        background_tasks=(BackgroundTask(name="task-def", kind=BackgroundTaskKind.MONITOR, native_type="monitor"),),
    )
    includes, excludes = compile_cel_filters(
        ['background_tasks.exists(t, t.kind == "SHELL" && t.native_type == "shell")'], []
    )

    matched = [agent.name for agent in (shell_held, monitor_held) if _apply_cel_filters(agent, includes, excludes)]

    assert matched == ["shell-held"]


def test_a_cel_filter_can_ask_which_agents_last_turn_failed_without_warning_on_an_agent_with_none() -> None:
    ended_at = datetime.now(timezone.utc)
    failed = make_test_agent_details(
        name="failed", turn_end=TurnEnd(kind=TurnEndKind.FAILED, native_type="rate_limit", ended_at=ended_at)
    )
    completed = make_test_agent_details(
        name="completed", turn_end=TurnEnd(kind=TurnEndKind.COMPLETED, ended_at=ended_at)
    )
    never_ended = make_test_agent_details(name="never-ended")
    includes, excludes = compile_cel_filters(['has(turn_end.kind) && turn_end.kind == "FAILED"'], [])

    with capture_loguru(level="WARNING") as log_output:
        matched = [
            agent.name for agent in (failed, completed, never_ended) if _apply_cel_filters(agent, includes, excludes)
        ]

    assert matched == ["failed"]
    assert log_output.getvalue() == ""


def test_agent_details_to_cel_context_preserves_full_model_structure() -> None:
    """Regression test: every AgentDetails / HostDetails field must be reachable at its
    declared nesting in the CEL context.

    Catches the class of bug where computed-field code or normalization reads a field at the
    wrong level of the dict (e.g. ``result.get("ssh_activity_time")`` instead of
    ``result["host"]["ssh_activity_time"]``). If a future change drops a field, hoists a
    nested field to the top level, or buries a top-level field, this test fails.
    """
    now = datetime.now(timezone.utc)
    host_details = HostDetails(
        id=HostId.generate(),
        name="full-host",
        provider_name=ProviderInstanceName("modal"),
        state=HostState.RUNNING,
        image="my-image",
        tags={"env": "prod"},
        boot_time=now - timedelta(hours=2),
        uptime_seconds=7200.0,
        resource=HostResources(cpu=CpuResources(count=4), memory_gb=8.0),
        ssh=SSHInfo(
            host="example.com",
            port=22,
            user="root",
            key_path=Path("/key"),
            command="ssh -i /key -p 22 root@example.com",
        ),
        snapshots=[],
        is_locked=False,
        locked_time=None,
        plugin={"some_plugin": {"k": "v"}},
        ssh_activity_time=now - timedelta(minutes=1),
        failure_reason=None,
    )
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("full-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch="mngr/full-agent",
        create_time=now - timedelta(minutes=10),
        start_on_boot=True,
        state=AgentLifecycleState.RUNNING,
        url="http://example.com",
        start_time=now - timedelta(minutes=9),
        runtime_seconds=540.0,
        user_activity_time=now - timedelta(minutes=8),
        agent_activity_time=now - timedelta(minutes=7),
        idle_seconds=420.0,
        idle_mode=IdleMode.IO.value,
        idle_timeout_seconds=600,
        activity_sources=("user", "agent"),
        labels={"project": "mngr"},
        host=host_details,
        plugin={"chat_history": {"messages": []}},
    )
    context = agent_details_to_cel_context(agent)

    # Every declared AgentDetails field must appear at the top level of the context.
    for field_name in AgentDetails.model_fields:
        assert field_name in context, f"AgentDetails field {field_name!r} missing from CEL context"

    # Every declared HostDetails field must appear under context["host"].
    assert "host" in context and isinstance(context["host"], dict)
    for field_name in HostDetails.model_fields:
        assert field_name in context["host"], f"HostDetails field {field_name!r} missing from CEL context['host']"

    # Host-only fields must not be silently hoisted to the top level. This catches the bug
    # class where computed-field code reads a host field as if it were a top-level agent
    # field (e.g. result.get("ssh_activity_time")) and gets None instead of the real value.
    host_only_fields = set(HostDetails.model_fields) - set(AgentDetails.model_fields)
    for field_name in host_only_fields:
        assert field_name not in context, f"Host-only field {field_name!r} must live under context['host']"

    # Computed fields must each draw from their declared inputs. A wrong-nesting bug in any
    # of them would either drop the field or compute the wrong value.
    assert context["age"] == pytest.approx(600, abs=10)
    assert context["runtime"] == 540.0
    # idle uses the most recent of user/agent/host.ssh activity; ssh is the freshest at 1 min.
    assert context["idle"] == pytest.approx(60, abs=10)


def test_agent_details_to_cel_context_idle_includes_host_ssh_activity() -> None:
    """The computed `idle` field must include host SSH activity, since it lives on the host."""
    ssh_activity = datetime.now(timezone.utc) - timedelta(minutes=5)
    host_details = HostDetails(
        id=HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName("local"),
        ssh_activity_time=ssh_activity,
    )
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("ssh-only-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch="mngr/ssh-only-agent",
        create_time=datetime.now(timezone.utc),
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        host=host_details,
    )
    context = agent_details_to_cel_context(agent)

    assert "idle" in context
    assert 280 < context["idle"] < 320


def test_agent_details_to_cel_context_idle_uses_most_recent_activity() -> None:
    """When multiple activity sources are set, `idle` uses the most recent one."""
    now = datetime.now(timezone.utc)
    host_details = HostDetails(
        id=HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName("local"),
        ssh_activity_time=now - timedelta(minutes=10),
    )
    agent = AgentDetails(
        id=AgentId.generate(),
        name=AgentName("multi-activity-agent"),
        type="claude",
        command=CommandString("sleep 100"),
        work_dir=Path("/work"),
        initial_branch="mngr/multi-activity-agent",
        create_time=now,
        start_on_boot=False,
        state=AgentLifecycleState.RUNNING,
        user_activity_time=now - timedelta(hours=1),
        agent_activity_time=now - timedelta(minutes=30),
        host=host_details,
    )
    context = agent_details_to_cel_context(agent)

    # SSH activity (10 min ago) is the most recent, so idle should be ~600s.
    assert "idle" in context
    assert 580 < context["idle"] < 620


def test_agent_details_to_cel_context_omits_idle_without_activity() -> None:
    """With no user, agent or host SSH activity time, `idle` is absent rather than null."""
    agent = _make_agent_details("never-active-agent", _make_host_details())

    assert "idle" not in agent_details_to_cel_context(agent)


@pytest.mark.parametrize(
    "exclude_expr",
    [
        'labels.mngr_subagent_proxy == "child"',
        'plugin.some_plugin_field == "x"',
        'host.tags.foo == "x"',
        'host.plugin.some_plugin_field == "x"',
    ],
)
def test_apply_cel_filters_no_warning_for_missing_key_on_schemaless_field(exclude_expr: str) -> None:
    """Filtering on a missing key under any schemaless field must not warn.

    `labels`, `plugin`, `host.tags`, `host.plugin` are all schemaless dicts,
    and `_apply_cel_filters` must apply tolerance uniformly across all of
    them so that an `--exclude 'labels.X == "Y"'`-style filter quietly
    evaluates to false on agents without that key, rather than logging a
    per-agent warning.
    """
    agent = _make_agent_details("test-agent", _make_host_details())
    # All four schemaless fields default to empty dict, so the missing key
    # in the filter is genuinely missing.
    assert agent.labels == {}
    assert agent.plugin == {}
    assert agent.host.tags == {}
    assert agent.host.plugin == {}

    include_filters, exclude_filters = compile_cel_filters(
        include_filters=(),
        exclude_filters=(exclude_expr,),
    )
    with capture_loguru(level="WARNING") as log_output:
        result = _apply_cel_filters(agent, include_filters, exclude_filters)
    assert result is True
    assert "Error evaluating" not in log_output.getvalue()


@pytest.mark.parametrize("path", list(_AGENT_SCHEMALESS_PATHS))
def test_apply_cel_filters_wraps_each_schemaless_path_with_tolerant_map(path: tuple[str, ...]) -> None:
    """The agent CEL context built by `build_agent_cel_context` has TolerantMapType
    at each schemaless path; siblings stay strict.
    """
    agent = _make_agent_details("test-agent", _make_host_details())
    cel_context = build_agent_cel_context(agent)

    target: Any = cel_context
    for step in path:
        target = target[step]
    assert isinstance(target, TolerantMapType)


@pytest.mark.parametrize(
    "exclude_expr",
    [
        'host.providr == "local"',
        'host.providr.contains("local")',
        "host.providr > 5",
    ],
)
def test_apply_cel_filters_warns_on_typoed_strict_field(exclude_expr: str) -> None:
    """A typoed strict-field path surfaces a warning so users can see the typo.

    Counterpart to test_apply_cel_filters_no_warning_for_missing_key_on_schemaless_field:
    schemaless fields stay quiet on missing keys, but a missing-strict-field
    access -- whether via equality, method call, or ordered comparison -- raises
    out of the filter loop's evaluate() call and is logged.
    """
    agent = _make_agent_details("test-agent", _make_host_details())
    include_filters, exclude_filters = compile_cel_filters(
        include_filters=(),
        exclude_filters=(exclude_expr,),
    )
    with capture_loguru(level="WARNING") as log_output:
        result = _apply_cel_filters(agent, include_filters, exclude_filters)
    # Exclude filter errored, so the agent is still included.
    assert result is True
    assert "Error evaluating" in log_output.getvalue()


def test_apply_cel_filters_has_macro_correctly_reports_label_presence() -> None:
    """`has(labels.X)` must return True only when X is actually set on the agent.

    Without this, `--include 'has(labels.foo)'` would silently match every agent.
    """
    host_details = _make_host_details()
    base_with = _make_agent_details("with-label", host_details)
    agent_with_label = base_with.model_copy_update(
        to_update(base_with.field_ref().labels, {"project": "mngr"}),
    )
    agent_without_label = _make_agent_details("without-label", host_details)

    include_filters, exclude_filters = compile_cel_filters(
        include_filters=("has(labels.project)",),
        exclude_filters=(),
    )
    with capture_loguru(level="WARNING") as log_output:
        result_with = _apply_cel_filters(agent_with_label, include_filters, exclude_filters)
        result_without = _apply_cel_filters(agent_without_label, include_filters, exclude_filters)
    assert result_with is True
    assert result_without is False
    assert "Error evaluating" not in log_output.getvalue()


def test_agent_details_to_cel_context_exposes_host_provider_under_both_names() -> None:
    """agent_details_to_cel_context exposes host.provider_name as host.provider too.

    Both names must work in CEL filters and templates so users do not have to remember
    which form the implementation chose.
    """
    host_details = HostDetails(
        id=HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName("modal"),
    )
    agent = _make_agent_details("test-agent", host_details)
    context = agent_details_to_cel_context(agent)

    assert "host" in context
    host = context["host"]
    assert host["provider"] == "modal"
    assert host["provider_name"] == "modal"


# _apply_cel_filters Tests


def test_apply_cel_filters_includes_matching_agent() -> None:
    """_apply_cel_filters should return True when agent matches include filter."""
    host_details = _make_host_details()
    agent = _make_agent_details("target-agent", host_details)
    include_filters, exclude_filters = compile_cel_filters(
        include_filters=('name == "target-agent"',),
        exclude_filters=(),
    )
    assert _apply_cel_filters(agent, include_filters, exclude_filters) is True


def test_apply_cel_filters_excludes_non_matching_agent() -> None:
    """_apply_cel_filters should return False when agent does not match include filter."""
    host_details = _make_host_details()
    agent = _make_agent_details("other-agent", host_details)
    include_filters, exclude_filters = compile_cel_filters(
        include_filters=('name == "target-agent"',),
        exclude_filters=(),
    )
    assert _apply_cel_filters(agent, include_filters, exclude_filters) is False


def test_apply_cel_filters_exclude_filter_removes_agent() -> None:
    """_apply_cel_filters should return False when agent matches exclude filter."""
    host_details = _make_host_details()
    agent = _make_agent_details("unwanted-agent", host_details)
    include_filters, exclude_filters = compile_cel_filters(
        include_filters=(),
        exclude_filters=('name == "unwanted-agent"',),
    )
    assert _apply_cel_filters(agent, include_filters, exclude_filters) is False


def test_apply_cel_filters_no_filters_includes_all() -> None:
    """_apply_cel_filters should return True when no filters are provided."""
    host_details = _make_host_details()
    agent = _make_agent_details("any-agent", host_details)
    assert _apply_cel_filters(agent, [], []) is True


# _maybe_write_provider_discovery_snapshots Tests


def test_maybe_write_provider_discovery_snapshots_writes_when_unfiltered_and_error_free(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_maybe_write_provider_discovery_snapshots writes a snapshot when the listing is complete and error-free."""
    host_details = _make_host_details()
    agent = _make_agent_details("snapshot-agent", host_details)
    result = ListResult()
    result.agents.append(agent)

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=None,
        include_filters=(),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert events_path.exists()
    content = events_path.read_text()
    assert "DISCOVERY_PROVIDER" in content
    assert "DISCOVERY_FULL" not in content
    assert "snapshot-agent" in content


def test_maybe_write_provider_discovery_snapshots_skips_when_non_provider_error_present(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Non-provider-attributable errors (plain ErrorInfo) skip the snapshot.

    These come from the top-level `except MngrError` in list_agents and indicate
    the result may be structurally incomplete in ways the snapshot cannot model.
    """
    host_details = _make_host_details()
    agent = _make_agent_details("error-agent", host_details)
    result = ListResult()
    result.agents.append(agent)
    result.errors.append(ErrorInfo.build(RuntimeError("non-provider failure")))

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=None,
        include_filters=(),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert not events_path.exists()


def test_maybe_write_provider_discovery_snapshots_emits_with_error_by_provider_name_for_provider_errors(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Per-provider errors emit a snapshot with error_by_provider_name populated."""
    host_details = _make_host_details()
    agent = _make_agent_details("ok-agent", host_details)
    result = ListResult()
    result.agents.append(agent)
    failing_provider = ProviderInstanceName("modal")
    result.errors.append(
        ProviderErrorInfo.build_for_provider(RuntimeError("modal token missing"), failing_provider),
    )

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=None,
        include_filters=(),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert events_path.exists()
    content = events_path.read_text()
    assert "DISCOVERY_PROVIDER" in content
    assert "DISCOVERY_FULL" not in content
    assert "modal token missing" in content
    assert "RuntimeError" in content
    assert "modal" in content


def test_maybe_write_provider_discovery_snapshots_skips_when_provider_filter_set(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_maybe_write_provider_discovery_snapshots does not write when provider_names is set."""
    host_details = _make_host_details()
    agent = _make_agent_details("filtered-agent", host_details)
    result = ListResult()
    result.agents.append(agent)

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=("local",),
        include_filters=(),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert not events_path.exists()


def test_maybe_write_provider_discovery_snapshots_skips_when_include_filters_set(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_maybe_write_provider_discovery_snapshots does not write when include_filters are set."""
    host_details = _make_host_details()
    agent = _make_agent_details("include-filtered-agent", host_details)
    result = ListResult()
    result.agents.append(agent)

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=None,
        include_filters=('name == "include-filtered-agent"',),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert not events_path.exists()


# list_agents Tests


def test_list_agents_batch_mode_no_agents_returns_empty_result(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents in batch mode (is_streaming=False) should return empty result when no agents exist."""
    result = list_agents(
        mngr_ctx=temp_mngr_ctx,
        is_streaming=False,
    )
    assert result.agents == []
    assert result.errors == []


def test_list_agents_streaming_mode_no_agents_returns_empty_result(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents in streaming mode (is_streaming=True) should return empty result when no agents exist."""
    result = list_agents(
        mngr_ctx=temp_mngr_ctx,
        is_streaming=True,
    )
    assert result.agents == []
    assert result.errors == []


@pytest.mark.tmux
def test_list_agents_batch_mode_on_agent_callback_is_called(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """list_agents should call on_agent for each found agent in batch mode."""
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("list-callback-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847300"),
        ),
    )

    local_host.start_agents([agent.id])

    found_agents: list[AgentDetails] = []
    result = list_agents(
        mngr_ctx=temp_mngr_ctx,
        is_streaming=False,
        on_agent=lambda a: found_agents.append(a),
    )

    local_host.destroy_agent(agent)

    assert len(result.agents) >= 1
    assert len(found_agents) >= 1
    found_names = [str(a.name) for a in found_agents]
    assert "list-callback-test" in found_names


@pytest.mark.tmux
def test_list_agents_streaming_mode_on_agent_callback_is_called(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """list_agents should call on_agent for each found agent in streaming mode."""
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("list-stream-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847301"),
        ),
    )

    local_host.start_agents([agent.id])

    found_agents: list[AgentDetails] = []
    result = list_agents(
        mngr_ctx=temp_mngr_ctx,
        is_streaming=True,
        on_agent=lambda a: found_agents.append(a),
    )

    local_host.destroy_agent(agent)

    assert len(result.agents) >= 1
    assert len(found_agents) >= 1
    found_names = [str(a.name) for a in found_agents]
    assert "list-stream-test" in found_names


@pytest.mark.tmux
def test_list_agents_with_include_filter_excludes_non_matching(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """list_agents with a CEL include filter should exclude non-matching agents."""
    agent1 = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("list-include-yes"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847302"),
        ),
    )
    agent2 = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("list-include-no"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847303"),
        ),
    )

    local_host.start_agents([agent1.id, agent2.id])

    result = list_agents(
        mngr_ctx=temp_mngr_ctx,
        is_streaming=False,
        include_filters=('name == "list-include-yes"',),
    )

    local_host.destroy_agent(agent1)
    local_host.destroy_agent(agent2)

    result_names = [str(a.name) for a in result.agents]
    assert "list-include-yes" in result_names
    assert "list-include-no" not in result_names


# discover_hosts_and_agents Tests


def test_discover_hosts_and_agents_returns_empty_for_no_agents(
    temp_mngr_ctx: MngrContext,
) -> None:
    """discover_hosts_and_agents should return empty dict when no agents exist."""
    outcome = discover_hosts_and_agents(
        temp_mngr_ctx,
        provider_names=None,
        agent_identifiers=None,
        include_destroyed=False,
        reset_caches=False,
    )
    assert isinstance(outcome.agents_by_host, dict)
    assert isinstance(outcome.providers, list)
    # At least the local provider should be present
    assert len(outcome.providers) > 0


def test_discover_hosts_and_agents_full_discovery_skips_optimization(
    temp_mngr_ctx: MngrContext,
) -> None:
    """is_full_discovery=True should do a full scan even when agent_identifiers is provided."""
    safe_ctx = temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().is_full_discovery, True),
    )
    # With is_full_discovery=True, passing agent_identifiers should still
    # query all providers (not attempt event-stream resolution).
    # If it tried the optimization with a bogus identifier, it would either
    # error or return filtered results -- but with full discovery it just
    # does a normal scan and returns everything.
    outcome = discover_hosts_and_agents(
        safe_ctx,
        provider_names=None,
        agent_identifiers=("nonexistent-agent-xyz",),
        include_destroyed=False,
        reset_caches=False,
    )
    # Should succeed (full scan) rather than fail trying to resolve the identifier
    assert isinstance(outcome.agents_by_host, dict)
    assert len(outcome.providers) > 0


def test_discover_by_address_narrows_to_the_constrained_host(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A host constraint drops the hosts it excludes while the rest of the outcome survives.

    The constrained result is a rebuild of the unconstrained one, so it has two
    ways to go wrong that both read as success at the call site: the hosts the
    constraint excludes come back anyway, or the outcome's other fields (the
    providers that answered, and the ones that could not be reached) are lost on
    the way through. ``mngr pair --source-host`` resolves its source through
    exactly this path.
    """
    unconstrained = discover_by_address(
        AgentAddress(agent=AgentName("no-such-agent")),
        temp_mngr_ctx,
    )
    assert HostName(LOCAL_HOST_NAME) in {host_ref.host_name for host_ref in unconstrained.agents_by_host}

    excluded = discover_by_address(
        AgentAddress(agent=AgentName("no-such-agent"), host=HostAddress(host=HostName("no-such-host"))),
        temp_mngr_ctx,
    )
    assert excluded.agents_by_host == {}
    assert excluded.providers == unconstrained.providers
    assert excluded.unavailable_providers == unconstrained.unavailable_providers

    kept = discover_by_address(
        AgentAddress(agent=AgentName("no-such-agent"), host=HostAddress(host=HostName(LOCAL_HOST_NAME))),
        temp_mngr_ctx,
    )
    assert {host_ref.host_name for host_ref in kept.agents_by_host} == {HostName(LOCAL_HOST_NAME)}


# _all_identifiers_found Tests


def test_all_identifiers_found_by_name() -> None:
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("h"), provider_name=ProviderInstanceName("local")
    )
    agent = DiscoveredAgent(
        host_id=host.host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("my-agent"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    assert _all_identifiers_found(["my-agent"], {host: [agent]})


def test_all_identifiers_found_by_id() -> None:
    agent_id = AgentId.generate()
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("h"), provider_name=ProviderInstanceName("local")
    )
    agent = DiscoveredAgent(
        host_id=host.host_id,
        agent_id=agent_id,
        agent_name=AgentName("x"),
        provider_name=ProviderInstanceName("local"),
        certified_data={},
    )
    assert _all_identifiers_found([str(agent_id)], {host: [agent]})


def test_all_identifiers_found_returns_false_when_missing() -> None:
    assert not _all_identifiers_found(["missing"], {})


def test_all_identifiers_found_returns_true_for_empty_identifiers() -> None:
    assert _all_identifiers_found([], {})


# agent_field_generators integration tests


class _FieldGeneratorPlugin:
    """Test plugin that registers field generators for agent listing."""

    def __init__(self, plugin_name: str, generators: dict[str, Any]) -> None:
        self._plugin_name = plugin_name
        self._generators = generators

    @hookimpl
    def agent_field_generators(self) -> tuple[str, dict[str, Any]] | None:
        return (self._plugin_name, self._generators)


class _NoneFieldGeneratorPlugin:
    """Test plugin that returns None from agent_field_generators."""

    @hookimpl
    def agent_field_generators(self) -> None:
        return None


class _OfflineFieldGeneratorPlugin:
    """Test plugin that registers offline field generators for agent listing."""

    def __init__(self, plugin_name: str, generators: dict[str, Any]) -> None:
        self._plugin_name = plugin_name
        self._generators = generators

    @hookimpl
    def offline_agent_field_generators(self) -> tuple[str, dict[str, Any]] | None:
        return (self._plugin_name, self._generators)


def test_offline_agent_field_generators_hookspec_is_registered_and_collected(
    plugin_manager: pluggy.PluginManager,
) -> None:
    """The offline_agent_field_generators hookspec is registered and collects plugin results.

    This mirrors the collection loop in list_agents, guarding against the hookspec
    being missing (which would make the hook call silently return nothing)."""
    # The plugin_manager fixture loads real setuptools entrypoints, so other installed
    # plugins (e.g. kanpan) may also register this hook. Use a unique test-plugin name
    # and assert membership rather than exact equality so the test stays correct
    # regardless of which real plugins are present.
    generators = {"flag": lambda ref, host: True}
    plugin_manager.register(_OfflineFieldGeneratorPlugin("test_offline_fields", generators))

    collected = [result for result in plugin_manager.hook.offline_agent_field_generators() if result is not None]

    assert ("test_offline_fields", generators) in collected


def _find_agent_by_name(result: ListResult, name: str) -> AgentDetails:
    """Find an agent by name in a ListResult, or raise."""
    for agent in result.agents:
        if str(agent.name) == name:
            return agent
    found = [str(a.name) for a in result.agents]
    raise AssertionError(f"Agent {name!r} not found in results: {found}")


@pytest.mark.tmux
def test_field_generators_populate_plugin_data(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list_agents should populate plugin data from registered field generators."""
    plugin_manager.register(
        _FieldGeneratorPlugin(
            "test_plugin",
            {
                "status": lambda a, h: "active",
                "score": lambda a, h: 42,
            },
        )
    )

    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("field-gen-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847310"),
        ),
    )
    local_host.start_agents([agent.id])

    result = list_agents(mngr_ctx=temp_mngr_ctx, is_streaming=False)
    local_host.destroy_agent(agent)

    details = _find_agent_by_name(result, "field-gen-test")
    assert details.plugin["test_plugin"] == {"status": "active", "score": 42}


@pytest.mark.tmux
def test_field_generators_omit_none_values(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list_agents should omit fields where the generator returns None."""
    plugin_manager.register(
        _FieldGeneratorPlugin(
            "test_plugin",
            {
                "present": lambda a, h: "yes",
                "absent": lambda a, h: None,
            },
        )
    )

    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("field-gen-none"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847311"),
        ),
    )
    local_host.start_agents([agent.id])

    result = list_agents(mngr_ctx=temp_mngr_ctx, is_streaming=False)
    local_host.destroy_agent(agent)

    details = _find_agent_by_name(result, "field-gen-none")
    assert details.plugin["test_plugin"] == {"present": "yes"}


@pytest.mark.tmux
def test_field_generators_multiple_plugins(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list_agents should collect fields from multiple plugin generators."""
    plugin_manager.register(_FieldGeneratorPlugin("plugin_a", {"version": lambda a, h: "1.0"}))
    plugin_manager.register(_FieldGeneratorPlugin("plugin_b", {"count": lambda a, h: 5}))

    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("field-gen-multi"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847312"),
        ),
    )
    local_host.start_agents([agent.id])

    result = list_agents(mngr_ctx=temp_mngr_ctx, is_streaming=False)
    local_host.destroy_agent(agent)

    details = _find_agent_by_name(result, "field-gen-multi")
    assert details.plugin["plugin_a"] == {"version": "1.0"}
    assert details.plugin["plugin_b"] == {"count": 5}


@pytest.mark.tmux
def test_field_generators_none_plugin_is_skipped(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """list_agents should skip plugins that return None from agent_field_generators."""
    plugin_manager.register(_NoneFieldGeneratorPlugin())
    plugin_manager.register(_FieldGeneratorPlugin("real_plugin", {"value": lambda a, h: "present"}))

    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("field-gen-skip-none"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847313"),
        ),
    )
    local_host.start_agents([agent.id])

    result = list_agents(mngr_ctx=temp_mngr_ctx, is_streaming=False)
    local_host.destroy_agent(agent)

    details = _find_agent_by_name(result, "field-gen-skip-none")
    assert details.plugin["real_plugin"] == {"value": "present"}
    assert "none_plugin" not in details.plugin


def test_no_field_generators_produces_empty_plugin(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents with no field generator plugins should leave plugin={} on all agents."""
    result = list_agents(mngr_ctx=temp_mngr_ctx, is_streaming=False)
    for agent in result.agents:
        assert agent.plugin == {}


# discover_hosts_and_agents Tests


@pytest.mark.tmux
def test_discover_hosts_and_agents_groups_agents_by_host(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """discover_hosts_and_agents should return agents grouped by their host reference."""
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("grouped-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847304"),
        ),
    )

    outcome = discover_hosts_and_agents(
        temp_mngr_ctx,
        provider_names=None,
        agent_identifiers=None,
        include_destroyed=False,
        reset_caches=False,
    )

    local_host.destroy_agent(agent)

    # There should be at least one host with agents
    non_empty_hosts = {k: v for k, v in outcome.agents_by_host.items() if v}
    assert len(non_empty_hosts) >= 1

    # Find our agent in the results
    found_agent = False
    for _host_ref, agent_refs in outcome.agents_by_host.items():
        for ref in agent_refs:
            if str(ref.agent_name) == "grouped-test":
                found_agent = True
                break
    assert found_agent


# Test Provider Implementations (for error-path coverage)


class _RaisingDiscoveryProviderInstance(MockProviderInstance):
    """Provider that raises MngrError from discover_hosts_and_agents.

    Used to exercise error-handling paths that trigger when a provider
    fails during the discovery phase (before host processing begins).
    """

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        raise MngrError("simulated discovery failure from test")


class _UnavailableDiscoveryProviderInstance(MockProviderInstance):
    """Provider whose backend is unreachable -- raises ProviderUnavailableError."""

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        raise ProviderUnavailableError(self.name, "backend offline")


class _NotAuthorizedDiscoveryProviderInstance(MockProviderInstance):
    """Provider that is enabled but unauthenticated -- raises ProviderNotAuthorizedError."""

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        raise ProviderNotAuthorizedError(
            self.name,
            reason="credentials not configured",
            short_remediation="run `cloud login`",
        )


def test_discover_provider_hosts_and_agents_propagates_unavailable_error(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The per-provider worker propagates ProviderUnavailableError unwrapped.

    Discovery does not swallow an unreachable provider, and the worker does NOT
    wrap the error in ProviderDiscoveryError -- so it reaches the caller as a
    clear "provider is not available" failure. The end-to-end propagation out of
    discover_hosts_and_agents is covered by
    test_discover_hosts_and_agents_propagates_unavailable_provider.
    """
    provider = _UnavailableDiscoveryProviderInstance(
        name=ProviderInstanceName("offline-provider"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(ProviderUnavailableError):
        _discover_provider_hosts_and_agents(
            provider,
            {},
            include_destroyed=True,
            results_lock=Lock(),
            cg=temp_mngr_ctx.concurrency_group,
        )


def test_discover_provider_hosts_and_agents_wraps_non_availability_errors(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A non-availability discovery failure is wrapped in ProviderDiscoveryError.

    ProviderUnavailableError propagates unwrapped (clear "unavailable" message);
    any other failure is wrapped for per-provider attribution. Both propagate.
    """
    provider = _RaisingDiscoveryProviderInstance(
        name=ProviderInstanceName("raising-provider"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(ProviderDiscoveryError):
        _discover_provider_hosts_and_agents(
            provider,
            {},
            include_destroyed=True,
            results_lock=Lock(),
            cg=temp_mngr_ctx.concurrency_group,
        )


def _make_unavailable_alongside_local_ctx(temp_mngr_ctx: MngrContext) -> MngrContext:
    """Build a MngrContext with the default local provider plus one offline provider."""
    provider_config = ProviderInstanceConfig(backend=_UNAVAILABLE_DISCOVERY_BACKEND_NAME)
    merged_providers = {
        **temp_mngr_ctx.config.providers,
        ProviderInstanceName("offline-provider"): provider_config,
    }
    updated_config = temp_mngr_ctx.config.model_copy_update(
        to_update(temp_mngr_ctx.config.field_ref().providers, merged_providers),
    )
    return temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, updated_config),
    )


def test_discover_hosts_and_agents_propagates_unavailable_provider(
    temp_mngr_ctx: MngrContext,
) -> None:
    """An unreachable provider fails a full (enumerate-all) discovery loudly.

    For an enumerate-all call (provider_names=None), a down provider could hold a
    target, so the error propagates and the command fails rather than silently
    omitting that provider's agents. Targeted commands avoid this by scoping
    discovery to the relevant provider(s).
    """
    _backend_registry[_UNAVAILABLE_DISCOVERY_BACKEND_NAME] = _UnavailableDiscoveryProviderBackend
    _provider_config_registry[_UNAVAILABLE_DISCOVERY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_unavailable_alongside_local_ctx(temp_mngr_ctx)

        with pytest.raises(ProviderUnavailableError):
            discover_hosts_and_agents(
                mngr_ctx,
                provider_names=None,
                agent_identifiers=None,
                include_destroyed=True,
                reset_caches=False,
            )
    finally:
        del _backend_registry[_UNAVAILABLE_DISCOVERY_BACKEND_NAME]
        del _provider_config_registry[_UNAVAILABLE_DISCOVERY_BACKEND_NAME]


class _RaisingDetailProviderInstance(MockProviderInstance):
    """Provider that raises MngrError from get_host_and_agent_details.

    Used to exercise host-level error-handling paths in
    _process_host_with_error_handling.
    """

    def get_host_and_agent_details(
        self,
        host_ref: DiscoveredHost,
        agent_refs: Sequence[DiscoveredAgent],
        field_generators: Mapping[str, Any] | None = None,
        offline_field_generators: Mapping[str, Any] | None = None,
        on_error: Any = None,
    ) -> tuple[HostDetails, list[AgentDetails]]:
        raise MngrError("simulated detail retrieval failure from test")


class _MismatchedProviderInstance(MockProviderInstance):
    """Provider that returns hosts whose provider_name differs from self.name.

    Listing cannot map such a host back to a configured provider, so it
    raises ProviderInstanceNotFoundError.
    """

    def discover_hosts_and_agents(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        mismatched_host = DiscoveredHost(
            host_id=HostId.generate(),
            host_name=HostName("mismatched-host"),
            provider_name=ProviderInstanceName("nonexistent-provider-xyz"),
        )
        agent = DiscoveredAgent(
            host_id=mismatched_host.host_id,
            agent_id=AgentId.generate(),
            agent_name=AgentName("mismatched-agent"),
            provider_name=ProviderInstanceName("nonexistent-provider-xyz"),
        )
        return {mismatched_host: [agent]}


_MISMATCHED_BACKEND_NAME = ProviderBackendName("test-mismatched-backend")


class _MismatchedProviderBackend(ProviderBackendInterface):
    """Backend that creates a _MismatchedProviderInstance."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _MISMATCHED_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend that returns mismatched provider names"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        return _MismatchedProviderInstance(
            name=name,
            host_dir=mngr_ctx.config.default_host_dir,
            mngr_ctx=mngr_ctx,
        )


_RAISING_DISCOVERY_BACKEND_NAME = ProviderBackendName("test-raising-discovery-backend")


class _RaisingDiscoveryProviderBackend(ProviderBackendInterface):
    """Backend that creates a _RaisingDiscoveryProviderInstance."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _RAISING_DISCOVERY_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend whose provider raises during discovery"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        return _RaisingDiscoveryProviderInstance(
            name=name,
            host_dir=mngr_ctx.config.default_host_dir,
            mngr_ctx=mngr_ctx,
        )


_UNAVAILABLE_DISCOVERY_BACKEND_NAME = ProviderBackendName("test-unavailable-discovery-backend")


class _UnavailableDiscoveryProviderBackend(ProviderBackendInterface):
    """Backend that creates a _UnavailableDiscoveryProviderInstance."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _UNAVAILABLE_DISCOVERY_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend whose provider is unreachable during discovery"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
        is_for_host_creation: bool = False,
    ) -> ProviderInstanceInterface:
        del is_for_host_creation
        return _UnavailableDiscoveryProviderInstance(
            name=name,
            host_dir=mngr_ctx.config.default_host_dir,
            mngr_ctx=mngr_ctx,
        )


_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME = ProviderBackendName("test-not-authorized-discovery-backend")


class _NotAuthorizedDiscoveryProviderBackend(ProviderBackendInterface):
    """Backend that creates a _NotAuthorizedDiscoveryProviderInstance."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend whose provider is enabled but unauthenticated"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        return _NotAuthorizedDiscoveryProviderInstance(
            name=name,
            host_dir=mngr_ctx.config.default_host_dir,
            mngr_ctx=mngr_ctx,
        )


_EMPTY_BACKEND_NAME = ProviderBackendName("test-empty-backend")


class _EmptyProviderBackend(ProviderBackendInterface):
    """Backend whose construction always raises ``ProviderEmptyError``.

    Mirrors the Modal-env-missing situation: the backend is reachable and
    answers definitively that nothing has been created yet.
    """

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _EMPTY_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend that reports itself empty at construction time"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        del config, mngr_ctx
        raise ProviderEmptyError(provider_name=name, reason="simulated empty backend from test")


def _make_list_params(
    error_behavior: ErrorBehavior = ErrorBehavior.CONTINUE,
    on_error: Any = None,
    on_agent: Any = None,
    include_filters: tuple[str, ...] = (),
    exclude_filters: tuple[str, ...] = (),
    offline_field_generators: dict[str, dict[str, Any]] | None = None,
) -> _ListAgentsParams:
    """Build a _ListAgentsParams for testing, with optional CEL filters."""
    compiled_include: list[Any] = []
    compiled_exclude: list[Any] = []
    if include_filters or exclude_filters:
        compiled_include, compiled_exclude = compile_cel_filters(include_filters, exclude_filters)
    return _ListAgentsParams(
        compiled_include_filters=compiled_include,
        compiled_exclude_filters=compiled_exclude,
        error_behavior=error_behavior,
        on_agent=on_agent,
        on_error=on_error,
        offline_field_generators=offline_field_generators or {},
    )


# Provider instantiation errors honor --on-error in get_all_provider_instances


def _make_broken_provider_ctx(temp_mngr_ctx: MngrContext) -> MngrContext:
    """Build a MngrContext with a configured provider that has an unknown backend.

    Pin ``enabled_backends`` so a full-enumeration ``list_agents`` only constructs the
    ``local`` and broken providers. Otherwise it also discovers over every other
    registered backend -- e.g. the ``lima`` default instance, whose discovery shells out
    to ``limactl`` and reads the real ``/mngr`` host dir -- whose environment-dependent
    failures would add a spurious second error (MIND-229).
    """
    broken_backend = ProviderBackendName("nonexistent-backend-xyz")
    failing_config = ProviderInstanceConfig(backend=broken_backend)
    updated_config = temp_mngr_ctx.config.model_copy_update(
        to_update(
            temp_mngr_ctx.config.field_ref().providers,
            {ProviderInstanceName("broken-provider"): failing_config},
        ),
        to_update(temp_mngr_ctx.config.field_ref().enabled_backends, [LOCAL_BACKEND_NAME, broken_backend]),
    )
    return temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, updated_config),
    )


@pytest.mark.allow_warnings(match=r"Error discovering agents for provider")
def test_list_agents_streaming_continue_mode_records_failing_provider_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """In streaming CONTINUE mode, a provider that fails to instantiate becomes a
    ProviderErrorInfo in result.errors -- other providers are still listed.

    Streaming mode constructs each provider in its own thread. The broken
    provider's failure is captured as a per-provider error without aborting
    the listing.
    """
    failing_ctx = _make_broken_provider_ctx(temp_mngr_ctx)

    result = list_agents(
        mngr_ctx=failing_ctx,
        is_streaming=True,
        error_behavior=ErrorBehavior.CONTINUE,
    )

    provider_errors = [e for e in result.errors if isinstance(e, ProviderErrorInfo)]
    assert len(provider_errors) == 1
    assert provider_errors[0].provider_name == ProviderInstanceName("broken-provider")
    assert "nonexistent-backend-xyz" in provider_errors[0].message


@pytest.mark.allow_warnings(match=r"Error discovering agents for provider")
def test_list_agents_batch_continue_mode_records_failing_provider_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """In batch CONTINUE mode, a provider that fails to instantiate is recorded
    as a per-provider error in result.errors and the listing proceeds with the
    remaining providers.
    """
    failing_ctx = _make_broken_provider_ctx(temp_mngr_ctx)

    result = list_agents(
        mngr_ctx=failing_ctx,
        is_streaming=False,
        error_behavior=ErrorBehavior.CONTINUE,
    )

    assert len(result.errors) == 1
    assert "nonexistent-backend-xyz" in result.errors[0].message


@pytest.mark.allow_warnings(match=r"Error discovering agents for provider")
def test_list_agents_continue_mode_ignores_incidental_backends(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A full-enumeration continue-mode listing only touches the ctx's enabled backends.

    MIND-229 regression guard: a registered backend outside the ctx's ``enabled_backends``
    must never be constructed or discovered, so its failures cannot leak into
    ``result.errors``. This is what keeps the continue-mode provider-error tests hermetic
    against incidental backends like the ``lima`` default instance.
    """
    _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME] = _RaisingDiscoveryProviderBackend
    _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        failing_ctx = _make_broken_provider_ctx(temp_mngr_ctx)

        result = list_agents(
            mngr_ctx=failing_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.CONTINUE,
        )

        provider_errors = [e for e in result.errors if isinstance(e, ProviderErrorInfo)]
        assert len(provider_errors) == 1
        assert provider_errors[0].provider_name == ProviderInstanceName("broken-provider")
    finally:
        del _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME]
        del _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME]


def _make_not_authorized_alongside_local_ctx(temp_mngr_ctx: MngrContext) -> MngrContext:
    """Build a MngrContext with the default local provider plus one unauthenticated provider.

    Pin ``enabled_backends`` so a full-enumeration ``list_agents`` only discovers the
    ``local`` and unauthenticated providers; otherwise an incidental backend (e.g. ``lima``)
    erroring during discovery would break the "all provider errors are inaccessible"
    assertion (MIND-229).
    """
    provider_config = ProviderInstanceConfig(backend=_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME)
    merged_providers = {
        **temp_mngr_ctx.config.providers,
        ProviderInstanceName("unauth-provider"): provider_config,
    }
    updated_config = temp_mngr_ctx.config.model_copy_update(
        to_update(temp_mngr_ctx.config.field_ref().providers, merged_providers),
        to_update(
            temp_mngr_ctx.config.field_ref().enabled_backends,
            [LOCAL_BACKEND_NAME, _NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME],
        ),
    )
    return temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, updated_config),
    )


def test_list_agents_continue_mode_records_unauthenticated_provider_with_structured_fields(
    temp_mngr_ctx: MngrContext,
) -> None:
    """An enabled-but-unauthenticated provider is recorded as a provider-inaccessible error with concise fields.

    The rest of the listing still runs (the local provider's results are unaffected), and the
    error carries the structured short_reason/short_remediation/help_text the CLI renders.
    """
    _backend_registry[_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME] = _NotAuthorizedDiscoveryProviderBackend
    _provider_config_registry[_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_not_authorized_alongside_local_ctx(temp_mngr_ctx)

        result = list_agents(
            mngr_ctx=mngr_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.CONTINUE,
        )

        provider_errors = [e for e in result.errors if isinstance(e, ProviderErrorInfo)]
        # Every recorded provider error is the unauthenticated backend (registering it
        # also exposes a default instance named after the backend); all are inaccessible.
        assert provider_errors
        assert all(e.is_provider_inaccessible for e in provider_errors)
        matching = [e for e in provider_errors if e.provider_name == ProviderInstanceName("unauth-provider")]
        assert len(matching) == 1
        error = matching[0]
        assert error.exception_type == "ProviderNotAuthorizedError"
        assert error.short_reason == "credentials not configured"
        assert error.short_remediation == "run `cloud login`"
        assert error.help_text is not None
    finally:
        del _backend_registry[_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME]
        del _provider_config_registry[_NOT_AUTHORIZED_DISCOVERY_BACKEND_NAME]


def test_list_agents_abort_mode_propagates_top_level_mngr_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents with ABORT mode re-raises a top-level MngrError.

    The same unknown-backend configuration triggers an error, but in ABORT
    mode it must propagate rather than be swallowed.
    """
    failing_ctx = _make_broken_provider_ctx(temp_mngr_ctx)

    with pytest.raises(MngrError, match="nonexistent-backend-xyz"):
        list_agents(
            mngr_ctx=failing_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.ABORT,
        )


def test_maybe_write_provider_discovery_snapshots_logs_warning_on_oserror(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_maybe_write_provider_discovery_snapshots logs a warning when OSError occurs.

    Makes the discovery events path a directory so that the write attempt
    fails with IsADirectoryError (a subclass of OSError). This works
    regardless of whether the process runs as root, unlike chmod-based
    approaches. The function should log the warning and return normally
    rather than propagating the error.
    """
    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    events_path.parent.mkdir(parents=True, exist_ok=True)
    # Make the events path a directory -- writing to a directory raises IsADirectoryError
    events_path.mkdir(exist_ok=True)

    host_details = _make_host_details()
    agent = _make_agent_details("oserror-agent", host_details)
    result = ListResult()
    result.agents.append(agent)

    with capture_loguru(level="WARNING") as log_output:
        _maybe_write_provider_discovery_snapshots(
            mngr_ctx=temp_mngr_ctx,
            result=result,
            provider_names=None,
            include_filters=(),
            exclude_filters=(),
            discovery_started_at=datetime.now(timezone.utc),
        )

    output = log_output.getvalue()
    assert "Failed to write per-provider discovery snapshots" in output


def test_maybe_write_provider_discovery_snapshots_emits_ssh_host_info(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_maybe_write_provider_discovery_snapshots emits SSH info for hosts that have it.

    The details land in the events file beside the per-provider discovery
    record, never the whole-fleet snapshot it replaced.
    """
    ssh_info = SSHInfo(
        user="ubuntu",
        host="10.0.0.1",
        port=22,
        key_path=Path("/tmp/test-key"),
        command="ssh -i /tmp/test-key -p 22 ubuntu@10.0.0.1",
    )
    host_details = HostDetails(
        id=HostId.generate(),
        name="ssh-host",
        provider_name=ProviderInstanceName("local"),
        ssh=ssh_info,
    )
    agent = _make_agent_details("ssh-agent", host_details)
    result = ListResult()
    result.agents.append(agent)

    _maybe_write_provider_discovery_snapshots(
        mngr_ctx=temp_mngr_ctx,
        result=result,
        provider_names=None,
        include_filters=(),
        exclude_filters=(),
        discovery_started_at=datetime.now(timezone.utc),
    )

    events_path = get_discovery_events_path(temp_mngr_ctx.config)
    assert events_path.exists()
    content = events_path.read_text()
    assert "DISCOVERY_PROVIDER" in content
    assert "DISCOVERY_FULL" not in content
    assert "ssh-agent" in content


def test_list_agents_batch_continue_mode_handles_mismatched_provider_name(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents batch mode records a ProviderErrorInfo when a host's provider is unknown.

    The _MismatchedProviderInstance returns hosts with a provider_name that does
    not match any entry in the provider_map built by _list_agents_batch.
    In CONTINUE mode this triggers a ProviderInstanceNotFoundError that should
    be recorded (not raised).
    """
    _backend_registry[_MISMATCHED_BACKEND_NAME] = _MismatchedProviderBackend
    _provider_config_registry[_MISMATCHED_BACKEND_NAME] = ProviderInstanceConfig
    try:
        captured_errors: list[ErrorInfo] = []
        result = list_agents(
            mngr_ctx=temp_mngr_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.CONTINUE,
            on_error=lambda e: captured_errors.append(e),
        )

        provider_errors = [e for e in result.errors if isinstance(e, ProviderErrorInfo)]
        assert len(provider_errors) >= 1
        assert any("nonexistent-provider-xyz" in str(e.provider_name) for e in provider_errors)
        assert len(captured_errors) >= 1
        assert all(isinstance(e, ProviderErrorInfo) for e in captured_errors)
    finally:
        del _backend_registry[_MISMATCHED_BACKEND_NAME]
        del _provider_config_registry[_MISMATCHED_BACKEND_NAME]


def test_list_agents_batch_abort_mode_raises_for_mismatched_provider_name(
    temp_mngr_ctx: MngrContext,
) -> None:
    """list_agents batch mode propagates the error in ABORT mode.

    Same scenario as the CONTINUE test, but with ABORT mode the
    ProviderInstanceNotFoundError must propagate (wrapped by the
    ConcurrencyGroupExecutor) rather than be swallowed.
    """
    _backend_registry[_MISMATCHED_BACKEND_NAME] = _MismatchedProviderBackend
    _provider_config_registry[_MISMATCHED_BACKEND_NAME] = ProviderInstanceConfig
    try:
        with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
            list_agents(
                mngr_ctx=temp_mngr_ctx,
                is_streaming=False,
                error_behavior=ErrorBehavior.ABORT,
            )
        assert exc_info.value.only_exception_is_instance_of(MngrError)
    finally:
        del _backend_registry[_MISMATCHED_BACKEND_NAME]
        del _provider_config_registry[_MISMATCHED_BACKEND_NAME]


def _make_raising_provider_ctx(temp_mngr_ctx: MngrContext) -> MngrContext:
    """Build a MngrContext that has one configured provider whose discovery raises."""
    provider_config = ProviderInstanceConfig(backend=_RAISING_DISCOVERY_BACKEND_NAME)
    updated_config = temp_mngr_ctx.config.model_copy_update(
        to_update(
            temp_mngr_ctx.config.field_ref().providers,
            {ProviderInstanceName("raising-provider"): provider_config},
        ),
    )
    return temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, updated_config),
    )


@pytest.mark.allow_warnings(match=r"Error discovering agents for provider")
def test_construct_discover_and_emit_for_provider_continue_mode_records_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_construct_discover_and_emit_for_provider records a ProviderErrorInfo in CONTINUE mode.

    When the provider raises MngrError from discover_hosts_and_agents, the error
    must be caught and stored as a ProviderErrorInfo on the result, and the
    on_error callback must be called.
    """
    _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME] = _RaisingDiscoveryProviderBackend
    _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_raising_provider_ctx(temp_mngr_ctx)
        result = ListResult()
        lock = Lock()
        captured_errors: list[ErrorInfo] = []
        params = _make_list_params(
            error_behavior=ErrorBehavior.CONTINUE,
            on_error=lambda e: captured_errors.append(e),
        )

        _construct_discover_and_emit_for_provider(
            provider_name=ProviderInstanceName("raising-provider"),
            mngr_ctx=mngr_ctx,
            params=params,
            result=result,
            results_lock=lock,
            reset_caches=False,
        )

        assert len(result.errors) == 1
        assert isinstance(result.errors[0], ProviderErrorInfo)
        assert result.errors[0].provider_name == ProviderInstanceName("raising-provider")
        assert "simulated discovery failure from test" in result.errors[0].message
        assert len(captured_errors) == 1
        assert captured_errors[0] is result.errors[0]
    finally:
        del _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME]
        del _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME]


def test_construct_discover_and_emit_for_provider_abort_mode_propagates_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_construct_discover_and_emit_for_provider re-raises the MngrError in ABORT mode."""
    _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME] = _RaisingDiscoveryProviderBackend
    _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_raising_provider_ctx(temp_mngr_ctx)
        result = ListResult()
        lock = Lock()
        params = _make_list_params(error_behavior=ErrorBehavior.ABORT)

        with pytest.raises(MngrError, match="simulated discovery failure from test"):
            _construct_discover_and_emit_for_provider(
                provider_name=ProviderInstanceName("raising-provider"),
                mngr_ctx=mngr_ctx,
                params=params,
                result=result,
                results_lock=lock,
                reset_caches=False,
            )

        assert result.errors == []
    finally:
        del _backend_registry[_RAISING_DISCOVERY_BACKEND_NAME]
        del _provider_config_registry[_RAISING_DISCOVERY_BACKEND_NAME]


def test_construct_discover_and_emit_for_provider_success_path_processes_agents(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_construct_discover_and_emit_for_provider processes hosts and agents when discovery succeeds.

    Uses the local provider (registered by default) and tests the success path:
    construction, discovery, and host submission to the executor all complete
    without errors. The local provider has no agents in a fresh tmpdir so
    no agent details are emitted, but result.errors must be empty.
    """
    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.CONTINUE)

    _construct_discover_and_emit_for_provider(
        provider_name=ProviderInstanceName("local"),
        mngr_ctx=temp_mngr_ctx,
        params=params,
        result=result,
        results_lock=lock,
        reset_caches=False,
    )

    assert result.errors == []


# ProviderEmptyError: always silently skipped in listing, regardless of mode


def _make_empty_provider_ctx(temp_mngr_ctx: MngrContext) -> MngrContext:
    """Build a MngrContext that has one configured provider that reports empty at construction."""
    provider_config = ProviderInstanceConfig(backend=_EMPTY_BACKEND_NAME)
    updated_config = temp_mngr_ctx.config.model_copy_update(
        to_update(
            temp_mngr_ctx.config.field_ref().providers,
            {ProviderInstanceName("empty-provider"): provider_config},
        ),
    )
    return temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, updated_config),
    )


def test_list_agents_streaming_abort_mode_silently_skips_empty_provider(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A provider raising ProviderEmptyError at construction is silently dropped
    from the listing even in ABORT mode, because the provider's state is known
    to be empty (nothing to list) -- distinct from ProviderUnavailableError
    which signals unknown state and is allowed to abort.

    Regression for: `mngr list` aborting when the Modal env didn't exist yet.
    """
    _backend_registry[_EMPTY_BACKEND_NAME] = _EmptyProviderBackend
    _provider_config_registry[_EMPTY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_empty_provider_ctx(temp_mngr_ctx)
        result = list_agents(
            mngr_ctx=mngr_ctx,
            is_streaming=True,
            error_behavior=ErrorBehavior.ABORT,
        )

        assert result.errors == []
    finally:
        del _backend_registry[_EMPTY_BACKEND_NAME]
        del _provider_config_registry[_EMPTY_BACKEND_NAME]


def test_list_agents_batch_abort_mode_silently_skips_empty_provider(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Same as the streaming variant: batch mode in ABORT also silently skips
    an empty provider rather than wrapping the error into a ProviderDiscoveryError
    that would abort the whole listing.
    """
    _backend_registry[_EMPTY_BACKEND_NAME] = _EmptyProviderBackend
    _provider_config_registry[_EMPTY_BACKEND_NAME] = ProviderInstanceConfig
    try:
        mngr_ctx = _make_empty_provider_ctx(temp_mngr_ctx)
        result = list_agents(
            mngr_ctx=mngr_ctx,
            is_streaming=False,
            error_behavior=ErrorBehavior.ABORT,
        )

        assert result.errors == []
    finally:
        del _backend_registry[_EMPTY_BACKEND_NAME]
        del _provider_config_registry[_EMPTY_BACKEND_NAME]


def test_handle_listing_error_continue_with_discovered_agent_creates_agent_error() -> None:
    """_handle_listing_error creates AgentErrorInfo when the source is a DiscoveredAgent."""
    host_id = HostId.generate()
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("erroring-agent"),
        provider_name=ProviderInstanceName("local"),
    )
    exception = MngrError("simulated agent lookup failure from test")
    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.CONTINUE)

    _handle_listing_error(
        source=agent_ref,
        exception=exception,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.errors) == 1
    assert isinstance(result.errors[0], AgentErrorInfo)
    assert result.errors[0].agent_id == agent_ref.agent_id
    assert result.errors[0].message == "simulated agent lookup failure from test"


def test_handle_listing_error_continue_with_discovered_host_creates_host_error() -> None:
    """_handle_listing_error creates HostErrorInfo when the source is a DiscoveredHost."""
    host_ref = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("erroring-host"),
        provider_name=ProviderInstanceName("local"),
    )
    exception = MngrError("simulated host unreachable from test")
    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.CONTINUE)

    _handle_listing_error(
        source=host_ref,
        exception=exception,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.errors) == 1
    assert isinstance(result.errors[0], HostErrorInfo)
    assert result.errors[0].host_id == host_ref.host_id
    assert result.errors[0].message == "simulated host unreachable from test"


def test_handle_listing_error_continue_calls_on_error_callback() -> None:
    """_handle_listing_error invokes on_error when provided in CONTINUE mode."""
    host_id = HostId.generate()
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("callback-agent"),
        provider_name=ProviderInstanceName("local"),
    )
    exception = MngrError("simulated callback error from test")
    result = ListResult()
    lock = Lock()
    captured: list[ErrorInfo] = []
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        on_error=lambda e: captured.append(e),
    )

    _handle_listing_error(
        source=agent_ref,
        exception=exception,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(captured) == 1
    assert captured[0] is result.errors[0]


def test_handle_listing_error_abort_mode_raises() -> None:
    """_handle_listing_error re-raises the exception in ABORT mode."""
    host_ref = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("aborting-host"),
        provider_name=ProviderInstanceName("local"),
    )
    exception = MngrError("simulated abort error from test")
    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.ABORT)

    with pytest.raises(MngrError, match="simulated abort error from test"):
        _handle_listing_error(
            source=host_ref,
            exception=exception,
            params=params,
            result=result,
            results_lock=lock,
        )

    assert result.errors == []


def _make_offline_test_provider(
    host_id: HostId,
    provider_name: str,
    temp_mngr_ctx: MngrContext,
) -> MockProviderInstance:
    """Create a MockProviderInstance with an OfflineHost for the given host_id."""
    provider = MockProviderInstance(
        name=ProviderInstanceName(provider_name),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    certified_data = CertifiedHostData(
        host_id=str(host_id),
        host_name="test-host",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        updated_at=datetime.now(timezone.utc),
    )
    offline_host = make_offline_host(certified_data, provider, temp_mngr_ctx)
    provider.mock_hosts.append(offline_host)
    return provider


def test_collect_and_emit_details_for_host_include_filter_keeps_matching_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_and_emit_details_for_host adds an agent that matches an include filter."""
    host_id = HostId.generate()
    provider_name = "test-local"
    provider = _make_offline_test_provider(host_id, provider_name, temp_mngr_ctx)

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName(provider_name),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("target-agent"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={"type": "generic", "command": "sleep 1", "work_dir": "/tmp"},
    )

    result = ListResult()
    lock = Lock()
    collected_agents: list[AgentDetails] = []
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        on_agent=lambda a: collected_agents.append(a),
        include_filters=('name == "target-agent"',),
    )

    _collect_and_emit_details_for_host(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.agents) == 1
    assert str(result.agents[0].name) == "target-agent"
    assert len(collected_agents) == 1


def test_collect_and_emit_details_for_host_populates_offline_plugin_data(
    temp_mngr_ctx: MngrContext,
) -> None:
    """The offline field generators threaded through params populate plugin data for offline agents."""
    host_id = HostId.generate()
    provider_name = "test-local"
    provider = _make_offline_test_provider(host_id, provider_name, temp_mngr_ctx)

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName(provider_name),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("offline-agent"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={
            "type": "generic",
            "command": "sleep 1",
            "work_dir": "/tmp",
            "plugin": {"demo_plugin": {"flag": True}},
        },
    )

    result = ListResult()
    lock = Lock()
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        offline_field_generators={
            "demo_plugin": {
                "flag": lambda ref, host: ref.certified_data.get("plugin", {})
                .get("demo_plugin", {})
                .get("flag", False),
            }
        },
    )

    _collect_and_emit_details_for_host(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.agents) == 1
    assert result.agents[0].plugin == {"demo_plugin": {"flag": True}}


def test_collect_and_emit_details_for_host_include_filter_drops_non_matching_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_and_emit_details_for_host drops an agent that fails the include filter."""
    host_id = HostId.generate()
    provider_name = "test-local"
    provider = _make_offline_test_provider(host_id, provider_name, temp_mngr_ctx)

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName(provider_name),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("other-agent"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={"type": "generic", "command": "sleep 1", "work_dir": "/tmp"},
    )

    result = ListResult()
    lock = Lock()
    collected_agents: list[AgentDetails] = []
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        on_agent=lambda a: collected_agents.append(a),
        include_filters=('name == "target-agent"',),
    )

    _collect_and_emit_details_for_host(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert result.agents == []
    assert collected_agents == []


def test_collect_and_emit_details_for_host_exclude_filter_drops_matching_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_and_emit_details_for_host drops an agent that matches an exclude filter."""
    host_id = HostId.generate()
    provider_name = "test-local"
    provider = _make_offline_test_provider(host_id, provider_name, temp_mngr_ctx)

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName(provider_name),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("excluded-agent"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={"type": "generic", "command": "sleep 1", "work_dir": "/tmp"},
    )

    result = ListResult()
    lock = Lock()
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        exclude_filters=('name == "excluded-agent"',),
    )

    _collect_and_emit_details_for_host(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert result.agents == []


def test_collect_and_emit_details_for_host_no_filter_adds_all_agents(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_and_emit_details_for_host adds all agents when no filters are provided."""
    host_id = HostId.generate()
    provider_name = "test-local"
    provider = _make_offline_test_provider(host_id, provider_name, temp_mngr_ctx)

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName(provider_name),
    )
    agent_refs = [
        DiscoveredAgent(
            host_id=host_id,
            agent_id=AgentId.generate(),
            agent_name=AgentName(f"agent-{i}"),
            provider_name=ProviderInstanceName(provider_name),
            certified_data={"type": "generic", "command": "sleep 1", "work_dir": "/tmp"},
        )
        for i in range(3)
    ]

    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.CONTINUE)

    _collect_and_emit_details_for_host(
        host_ref=host_ref,
        agent_refs=agent_refs,
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.agents) == 3


@pytest.mark.allow_warnings(match=r"Error processing host")
def test_process_host_with_error_handling_continue_mode_records_host_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_process_host_with_error_handling records a HostErrorInfo in CONTINUE mode.

    When the provider raises MngrError from get_host_and_agent_details, the
    error must be caught and stored as a HostErrorInfo, and on_error called.
    """
    provider = _RaisingDetailProviderInstance(
        name=ProviderInstanceName("raising-provider"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host_id = HostId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("raising-provider"),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("raising-provider"),
    )

    result = ListResult()
    lock = Lock()
    captured_errors: list[ErrorInfo] = []
    params = _make_list_params(
        error_behavior=ErrorBehavior.CONTINUE,
        on_error=lambda e: captured_errors.append(e),
    )

    _process_host_with_error_handling(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        provider=provider,
        params=params,
        result=result,
        results_lock=lock,
    )

    assert len(result.errors) == 1
    assert isinstance(result.errors[0], HostErrorInfo)
    assert result.errors[0].host_id == host_id
    assert "simulated detail retrieval failure from test" in result.errors[0].message
    assert len(captured_errors) == 1
    assert captured_errors[0] is result.errors[0]


def test_process_host_with_error_handling_abort_mode_propagates_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_process_host_with_error_handling re-raises MngrError in ABORT mode."""
    provider = _RaisingDetailProviderInstance(
        name=ProviderInstanceName("raising-provider"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host_id = HostId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("raising-provider"),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("raising-provider"),
    )

    result = ListResult()
    lock = Lock()
    params = _make_list_params(error_behavior=ErrorBehavior.ABORT)

    with pytest.raises(MngrError, match="simulated detail retrieval failure from test"):
        _process_host_with_error_handling(
            host_ref=host_ref,
            agent_refs=[agent_ref],
            provider=provider,
            params=params,
            result=result,
            results_lock=lock,
        )

    assert result.errors == []


_UNCONSTRUCTABLE_BACKEND_NAME = ProviderBackendName("test-unconstructable-backend")
_UNCONSTRUCTABLE_REASON = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
# Stands in for the guidance the cloud backends curate (``run `modal token new``,
# the AWS credential-chain checklist): text that is only right for this provider,
# and that the constructor's generic default would replace with "start Docker".
_UNCONSTRUCTABLE_HELP_TEXT = "Start the test daemon, or run `mngr config set ...` to disable this provider."


class _UnconstructableProviderBackend(ProviderBackendInterface):
    """Backend that reports itself unreachable while being *constructed*.

    The shape the real Docker backend has: a dead daemon is detected in
    ``build_provider_instance`` (via its state-container check), not on a later
    discovery call, so the provider never becomes an instance that discovery can
    query.
    """

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _UNCONSTRUCTABLE_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend that cannot be constructed because its daemon is down"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        raise ProviderUnavailableError(name, _UNCONSTRUCTABLE_REASON, user_help_text=_UNCONSTRUCTABLE_HELP_TEXT)


@contextmanager
def _registered_unconstructable_backend() -> Generator[None, None, None]:
    _backend_registry[_UNCONSTRUCTABLE_BACKEND_NAME] = _UnconstructableProviderBackend
    _provider_config_registry[_UNCONSTRUCTABLE_BACKEND_NAME] = ProviderInstanceConfig
    try:
        yield
    finally:
        del _backend_registry[_UNCONSTRUCTABLE_BACKEND_NAME]
        del _provider_config_registry[_UNCONSTRUCTABLE_BACKEND_NAME]


@pytest.mark.allow_warnings
def test_discovery_reports_a_provider_it_could_not_construct(temp_mngr_ctx: MngrContext) -> None:
    """A provider that failed to construct is carried on the outcome, not silently dropped.

    Discovery cannot query it, so its agents are absent from the snapshot exactly
    as if it held none. Recording the skip is what lets a caller tell those apart.
    """
    with _registered_unconstructable_backend():
        outcome = discover_hosts_and_agents(
            temp_mngr_ctx,
            provider_names=None,
            agent_identifiers=None,
            include_destroyed=False,
            reset_caches=False,
        )

    assert [str(skipped.provider_name) for skipped in outcome.unavailable_providers] == [
        str(_UNCONSTRUCTABLE_BACKEND_NAME)
    ]
    assert _UNCONSTRUCTABLE_REASON in outcome.unavailable_providers[0].error_message
    # The providers that *did* answer still came through -- one unreachable
    # backend must not cost the user the rest of their machines.
    assert len(outcome.providers) > 0


@pytest.mark.allow_warnings
def test_an_agent_lookup_blames_the_unreachable_backend_rather_than_the_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Looking up an agent while a provider is unreachable is an outage, not a missing agent.

    This is the whole point of carrying the skips: the agent may well live on the
    provider that is down, so "no agent found" states something discovery is in
    no position to know. Reporting it that way sends the reader looking for a
    machine they think they deleted, when the real problem is a backend that is
    not answering -- and it hides the provider's own explanation, which is the
    one useful thing anybody has.
    """
    with _registered_unconstructable_backend():
        with pytest.raises(ProviderUnavailableError) as exc_info:
            find_all_agents(
                addresses=[AgentAddress(agent=AgentName("some-machine"))],
                filter_all=False,
                target_state=None,
                mngr_ctx=temp_mngr_ctx,
            )

    message = str(exc_info.value)
    assert _UNCONSTRUCTABLE_REASON in message
    assert "some-machine" in message
    # The skip carries the provider's already-rendered error, so re-wrapping it
    # unaltered would nest a whole ProviderUnavailableError inside another one:
    # the provider named twice, mngr's marker sentence trailing twice, and a
    # reason that the in-band parser then hands to minds with mngr's own wrapper
    # still on the front of it.
    assert message.count(f"Provider '{_UNCONSTRUCTABLE_BACKEND_NAME}' is not available") == 1
    assert parse_provider_unavailable_reason(message, str(_UNCONSTRUCTABLE_BACKEND_NAME)) == (
        f"{_UNCONSTRUCTABLE_REASON} (so mngr cannot tell whether some-machine exists)"
    )
    # The provider's own remediation is the other half of "the useful thing
    # anybody has", and it is what the CLI prints after the message. Rebuilding
    # the error from the skip's message alone would swap it for the generic
    # "start Docker" default -- the advice a cloud credential failure curates
    # its own text precisely to avoid giving.
    assert exc_info.value.user_help_text == _UNCONSTRUCTABLE_HELP_TEXT


@pytest.mark.allow_warnings
def test_an_agent_lookup_still_reports_a_genuinely_missing_agent_as_not_found(
    temp_mngr_ctx: MngrContext,
) -> None:
    """With every provider reachable, an absent agent is still plainly absent.

    The outage verdict must not swallow the ordinary case: when discovery could
    see everywhere, "not found" is the honest answer and the one the user needs.
    """
    with pytest.raises(AgentNotFoundError):
        find_all_agents(
            addresses=[AgentAddress(agent=AgentName("some-machine"))],
            filter_all=False,
            target_state=None,
            mngr_ctx=temp_mngr_ctx,
        )


@pytest.mark.allow_warnings
def test_the_single_agent_lookup_blames_the_unreachable_backend_too(temp_mngr_ctx: MngrContext) -> None:
    """The other agent-lookup entry point has to give the same answer.

    ``mngr wait`` / ``transcript`` / ``rename`` / ``file`` and the interactive
    picker resolve through :func:`find_one_agent`, not :func:`find_all_agents`.
    A user whose Docker daemon is stopped would otherwise be told the honest
    thing by ``mngr stop`` and "could not find agent" by ``mngr wait`` on the
    same machine a second later.
    """
    address = AgentAddress(agent=AgentName("some-machine"))

    with _registered_unconstructable_backend():
        with pytest.raises(ProviderUnavailableError) as exc_info:
            find_one_agent(address, temp_mngr_ctx)

    assert _UNCONSTRUCTABLE_REASON in str(exc_info.value)

    # With every provider reachable this stays the ordinary bad-input answer.
    with pytest.raises(UserInputError):
        find_one_agent(address, temp_mngr_ctx)


# A lookup that matches nothing exits with the gone-target code only when every
# identifier it was given is machine-generated. mngr_forward reads the exit code
# alone to decide whether respawning its per-agent `mngr event --follow` child
# could ever succeed, and it always addresses an agent by its ids. A name is
# user-typed, so a miss there is as likely a typo and must keep the ordinary
# code -- otherwise `mngr stop <typo>` is indistinguishable from a gone target.
_MISSING_AGENT_NAME = AgentName("some-machine")
_MISSING_AGENT_ID = AgentId("agent-fa29307a16734899aa77b0f0563c8c99")
_MISSING_HOST_ID = HostId("host-fa29307a16734899aa77b0f0563c8c99")


@pytest.mark.allow_warnings
@pytest.mark.parametrize(
    ("address", "expected_exit_code"),
    [
        (AgentAddress(agent=_MISSING_AGENT_NAME), EXIT_CODE_ERROR),
        (AgentAddress(agent=_MISSING_AGENT_ID), EXIT_CODE_TARGET_NOT_FOUND),
        (
            AgentAddress(agent=_MISSING_AGENT_NAME, host=HostAddress(host=HostName("some-host"))),
            EXIT_CODE_ERROR,
        ),
        (
            AgentAddress(agent=_MISSING_AGENT_NAME, host=HostAddress(host=_MISSING_HOST_ID)),
            EXIT_CODE_TARGET_NOT_FOUND,
        ),
    ],
    ids=["agent_name", "agent_id", "host_name", "host_id"],
)
def test_the_single_agent_lookup_reserves_the_gone_target_code_for_ids(
    address: AgentAddress, expected_exit_code: int, temp_mngr_ctx: MngrContext
) -> None:
    """find_one_agent's four miss paths: an id is gone, a name is bad input."""
    with pytest.raises(MngrError) as exc_info:
        find_one_agent(address, temp_mngr_ctx)

    assert exc_info.value.exit_code == expected_exit_code


@pytest.mark.allow_warnings
@pytest.mark.parametrize(
    ("agent", "expected_exit_code"),
    [(_MISSING_AGENT_NAME, EXIT_CODE_ERROR), (_MISSING_AGENT_ID, EXIT_CODE_TARGET_NOT_FOUND)],
    ids=["agent_name", "agent_id"],
)
def test_the_bulk_agent_lookup_reserves_the_gone_target_code_for_ids(
    agent: AgentName | AgentId, expected_exit_code: int, temp_mngr_ctx: MngrContext
) -> None:
    """The other entry point has to make the same split.

    `mngr stop` / `start` / `destroy` / `message` / `label` / `archive` resolve
    through :func:`find_all_agents`, which fails in a different place
    (``_raise_for_unmatched_identifiers``) than :func:`find_one_agent` does. An
    exit code carried by the shared exception *class* would look correct in the
    single-agent tests while silently giving every mistyped name here the
    gone-target code.
    """
    with pytest.raises(MngrError) as exc_info:
        find_all_agents(
            addresses=[AgentAddress(agent=agent)],
            filter_all=False,
            target_state=None,
            mngr_ctx=temp_mngr_ctx,
        )

    assert exc_info.value.exit_code == expected_exit_code


def test_agent_details_json_form_carries_host_published_endpoints() -> None:
    """The JSON listing dumps AgentDetails as JSON, so this is the shape consumers read."""
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="127.0.0.1", host_port=32768)
    agent = make_test_agent_details(name="published", published_endpoints=[endpoint])

    dumped = agent.model_dump(mode="json")

    assert dumped["host"]["published_endpoints"] == snapshot(
        [{"guest_port": 59000, "protocol": "UDP", "host": "127.0.0.1", "host_port": 32768}]
    )


def test_apply_cel_filters_selects_agents_on_hosts_with_published_endpoints() -> None:
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="127.0.0.1", host_port=32768)
    agent_with_endpoints = make_test_agent_details(name="published", published_endpoints=[endpoint])
    agent_without_endpoints = make_test_agent_details(name="plain")

    include_filters, exclude_filters = compile_cel_filters(
        include_filters=("size(host.published_endpoints) > 0",),
        exclude_filters=(),
    )
    assert _apply_cel_filters(agent_with_endpoints, include_filters, exclude_filters) is True
    assert _apply_cel_filters(agent_without_endpoints, include_filters, exclude_filters) is False


def test_build_host_details_reports_published_endpoints_from_certified_data(
    local_provider: LocalProviderInstance,
) -> None:
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.TCP, host="127.0.0.1", host_port=32768)
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    record_published_endpoints_on_host(host, [endpoint])
    host_ref = DiscoveredHost(
        host_id=host.id,
        host_name=HostName(LOCAL_HOST_NAME),
        provider_name=local_provider.name,
        host_state=HostState.RUNNING,
    )

    host_details, _ = local_provider.get_host_and_agent_details(host_ref, [])

    assert host_details.published_endpoints == [endpoint]
