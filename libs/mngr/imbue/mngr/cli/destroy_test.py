"""Unit tests for the destroy CLI command."""

import json
import threading
from datetime import datetime
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.api.find import AgentMatch
from imbue.mngr.api.providers import _instance_cache
from imbue.mngr.cli.destroy import DestroyCliOptions
from imbue.mngr.cli.destroy import _DestroyTargets
from imbue.mngr.cli.destroy import _OfflineHostToDestroy
from imbue.mngr.cli.destroy import _destroy_emptied_hosts
from imbue.mngr.cli.destroy import _destroy_single_offline_host
from imbue.mngr.cli.destroy import _drop_targets_covered_by_explicit_hosts
from imbue.mngr.cli.destroy import _emit_dry_run_entries
from imbue.mngr.cli.destroy import _output_result
from imbue.mngr.cli.destroy import _provider_names_for_host_discovery
from imbue.mngr.cli.destroy import _resolve_host_for_partition
from imbue.mngr.cli.destroy import _warn_on_multi_instance_id_addresses
from imbue.mngr.cli.destroy import destroy
from imbue.mngr.cli.destroy import get_agent_name_from_session
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CleanupFailure
from imbue.mngr.interfaces.data_types import CleanupFailureCategory
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.host import AgentsOnHost
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import UnreadableAgentRecord
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.providers.mock_provider_test import make_offline_host
from imbue.mngr.utils.testing import capture_loguru


def test_get_agent_name_from_session_extracts_name() -> None:
    """Test that get_agent_name_from_session extracts the agent name correctly."""
    result = get_agent_name_from_session("mngr-my-agent", "mngr-")
    assert result == "my-agent"


def test_get_agent_name_from_session_returns_none_for_empty_session() -> None:
    """Test that get_agent_name_from_session returns None for empty session name."""
    result = get_agent_name_from_session("", "mngr-")
    assert result is None


def test_get_agent_name_from_session_returns_none_when_prefix_does_not_match() -> None:
    """Test that get_agent_name_from_session returns None when session doesn't match prefix."""
    result = get_agent_name_from_session("other-session-name", "mngr-")
    assert result is None


def test_get_agent_name_from_session_returns_none_when_agent_name_empty() -> None:
    """Test that get_agent_name_from_session returns None when agent name is empty after prefix."""
    result = get_agent_name_from_session("mngr-", "mngr-")
    assert result is None


def test_offline_host_to_destroy_can_be_instantiated() -> None:
    """Test that _OfflineHostToDestroy fields can be set (arbitrary_types_allowed)."""
    # _OfflineHostToDestroy requires actual interface objects (arbitrary_types_allowed).
    # We verify the model_config allows arbitrary types and that the class has the expected annotations.
    assert "host" in _OfflineHostToDestroy.model_fields
    assert "provider" in _OfflineHostToDestroy.model_fields
    assert "agent_names" in _OfflineHostToDestroy.model_fields


def test_destroy_targets_has_expected_fields() -> None:
    """Test that _DestroyTargets has the expected fields."""
    assert "online_agents" in _DestroyTargets.model_fields
    assert "offline_hosts" in _DestroyTargets.model_fields
    # ``online_hosts_with_provider`` is the deduplicated host+provider pairs
    # the destroy loop uses to force-destroy hosts whose last live agent was
    # just destroyed (the documented "destroy CLI destroys empty host" contract).
    assert "online_hosts_with_provider" in _DestroyTargets.model_fields


def test_destroy_cli_options_can_be_instantiated() -> None:
    """Test that DestroyCliOptions can be instantiated with all required fields."""
    opts = DestroyCliOptions(
        agents=("agent1",),
        agent_list=(),
        force=False,
        gc=True,
        remove_created_branch=False,
        allow_worktree_removal=True,
        sessions=(),
        dry_run=False,
        output_format="human",
        quiet=False,
        verbose=0,
        log_file=None,
        log_commands=None,
        plugin=(),
        disable_plugin=(),
    )
    assert opts.agents == ("agent1",)
    assert opts.force is False


def test_destroy_requires_agent_or_all(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that destroy requires at least one agent."""
    result = cli_runner.invoke(
        destroy,
        [],
        obj=plugin_manager,
        catch_exceptions=True,
    )

    assert result.exit_code != 0
    assert "Must specify at least one agent" in result.output


def test_destroy_session_fails_with_invalid_prefix(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --session fails when session doesn't match expected prefix format."""
    result = cli_runner.invoke(
        destroy,
        ["--session", "not-mngr-prefix"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "does not match the expected format" in result.output


def test_destroy_session_cannot_combine_with_agent_names(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --session cannot be combined with agent names."""
    result = cli_runner.invoke(
        destroy,
        ["my-agent", "--session", "mngr-some-agent"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "Cannot specify --session with agent or host names" in result.output


# Output helper function tests


def test_destroy_output_result_human_with_agents(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in HUMAN format with destroyed agents."""
    output_opts = OutputOptions(output_format=OutputFormat.HUMAN)
    _output_result([AgentName("agent-a"), AgentName("agent-b")], [], [], output_opts)
    captured = capsys.readouterr()
    assert "Successfully destroyed 2 agent(s)" in captured.out


def test_destroy_output_result_json(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in JSON format."""
    output_opts = OutputOptions(output_format=OutputFormat.JSON)
    _output_result([AgentName("agent-x")], [], [], output_opts)
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["destroyed_agents"] == ["agent-x"]
    assert data["count"] == 1
    assert data["failures"] == []
    assert data["failure_count"] == 0
    assert data["exit_code"] == 0


def test_destroy_output_result_jsonl(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in JSONL format."""
    output_opts = OutputOptions(output_format=OutputFormat.JSONL)
    _output_result([AgentName("agent-y")], [], [], output_opts)
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["event"] == "destroy_result"
    assert data["count"] == 1


def test_destroy_output_result_format_template(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result with a format template."""
    output_opts = OutputOptions(output_format=OutputFormat.HUMAN, format_template="{name}")
    _output_result([AgentName("my-agent")], [], [], output_opts)
    captured = capsys.readouterr()
    assert "my-agent" in captured.out


def test_destroy_output_result_json_reports_failures(capsys: pytest.CaptureFixture[str]) -> None:
    """_output_result emits the structured failures payload (failures / failure_count / exit_code)."""
    output_opts = OutputOptions(output_format=OutputFormat.JSON)
    host_id = HostId.generate()
    failure = CleanupFailure(
        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
        message="leaked host vps",
        agent_name=AgentName("agent-z"),
        host_id=host_id,
    )
    _output_result([AgentName("agent-z")], [], [failure], output_opts)
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["failure_count"] == 1
    assert data["failures"] == [
        {
            "category": "HOST_RESOURCE_REMAINS",
            "message": "leaked host vps",
            "agent_name": "agent-z",
            "host_id": str(host_id),
        }
    ]
    # HOST_RESOURCE_REMAINS maps to exit code 5.
    assert data["exit_code"] == 5


# Agent address support in destroy


def test_destroy_accepts_address_syntax(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Destroy should parse agent addresses without crashing.

    When given NAME@HOST.PROVIDER, the address is parsed and the agent name
    is extracted for matching. The command fails because the agent doesn't exist,
    not because of a parsing error.
    """
    result = cli_runner.invoke(
        destroy,
        ["my-agent@somehost.docker"],
        obj=plugin_manager,
        catch_exceptions=True,
    )

    assert result.exit_code != 0
    # Should report agent not found (address was parsed, name extracted for matching)
    assert "my-agent" in result.output


def test_destroy_address_force_nonexistent_agent(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Destroy with --force should not crash when address doesn't match any agent."""
    result = cli_runner.invoke(
        destroy,
        ["nonexistent@host.modal", "--force"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    # --force swallows AgentNotFoundError and returns 0
    assert result.exit_code == 0


def test_destroy_plain_name_still_works(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Plain agent names (no @) continue to work with the address-aware destroy."""
    result = cli_runner.invoke(
        destroy,
        ["plain-agent-name", "--force"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    # --force swallows the not-found error
    assert result.exit_code == 0


# stdin '-' placeholder tests


def test_destroy_dash_reads_agent_names(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that '-' reads agent names from stdin and passes them as identifiers."""
    result = cli_runner.invoke(
        destroy,
        ["-", "--force"],
        input="agent-from-stdin\n",
        obj=plugin_manager,
        catch_exceptions=False,
    )
    # --force swallows the not-found error, exits 0
    assert result.exit_code == 0


def test_destroy_dash_empty_input_is_noop(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that '-' with empty stdin is a no-op (not an error)."""
    result = cli_runner.invoke(
        destroy,
        ["-"],
        input="",
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code == 0


def test_destroy_dash_multiple_names(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that '-' reads multiple agent names from stdin."""
    result = cli_runner.invoke(
        destroy,
        ["-", "--force"],
        input="agent-one\nagent-two\nagent-three\n",
        obj=plugin_manager,
        catch_exceptions=False,
    )
    # --force swallows the not-found error
    assert result.exit_code == 0


def test_destroy_dash_strips_whitespace(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that '-' strips whitespace from names."""
    result = cli_runner.invoke(
        destroy,
        ["-", "--force"],
        input="  agent-padded  \n\n  \n",
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0


# _destroy_emptied_hosts -- the "destroy host when its last agent was
# destroyed" post-loop sweep. Asserts the documented destroy-CLI contract
# fires immediately for young hosts (not deferred to gc_machines' min-age
# check, which is what was leaking imbue_cloud leases until the 7-day
# destroyed-host grace period expired).


class _StubOnlineHost:
    """Duck-typed stand-in for ``OnlineHostInterface``.

    Implements ``id``, ``get_name`` and the agent listings the sweep itself
    reads, plus ``discover_agents`` returning an empty list -- needed so
    plugin hooks like ``mngr_claude``'s ``on_before_host_destroy`` (which
    iterates ``host.discover_agents()``) short-circuit harmlessly. The
    sweep's own logic doesn't call ``discover_agents``.
    """

    def __init__(
        self,
        host_id: HostId | None = None,
        remaining_agents: list[object] | None = None,
        raise_on_get_agents: Exception | None = None,
        unreadable_records: list[UnreadableAgentRecord] | None = None,
    ) -> None:
        self.id = host_id if host_id is not None else HostId.generate()
        self._remaining_agents = list(remaining_agents) if remaining_agents else []
        self._raise_on_get_agents = raise_on_get_agents
        self._unreadable_records = tuple(unreadable_records) if unreadable_records else ()

    def get_name(self) -> HostName:
        return HostName(f"stub-host-{self.id}")

    def get_agents(self) -> list[object]:
        if self._raise_on_get_agents is not None:
            raise self._raise_on_get_agents
        return list(self._remaining_agents)

    def get_agents_and_unreadable_records(self) -> AgentsOnHost:
        # The stub's agents are duck-typed, so the model is built without validating them.
        return AgentsOnHost.model_construct(
            agents=tuple(self.get_agents()), unreadable_records=self._unreadable_records
        )

    def discover_agents(self, timeout_seconds: float | None = None) -> list[object]:
        # Plugin-hook short-circuit: an empty discover list means the hook
        # has nothing to preserve / no sessions to save.
        return []


class _RecordingProvider:
    """Duck-typed stand-in for ``ProviderInstanceInterface`` that records destroy_host calls."""

    def __init__(
        self,
        raise_on_destroy: Exception | None = None,
        leak_failures_on_destroy: list[CleanupFailure] | None = None,
    ) -> None:
        self.destroyed_hosts: list[object] = []
        self._raise_on_destroy = raise_on_destroy
        self._leak_failures_on_destroy = leak_failures_on_destroy or []

    def destroy_host(self, host: object) -> None:
        if self._raise_on_destroy is not None:
            raise self._raise_on_destroy
        self.destroyed_hosts.append(host)
        # A "destroyed but a resource leaked" outcome is surfaced as a raised
        # CleanupFailedGroup (distinct from a bare exception meaning "couldn't attempt").
        if self._leak_failures_on_destroy:
            raise CleanupFailedGroup.from_failures(self._leak_failures_on_destroy)


def _pair_for_emptied(
    host: _StubOnlineHost, provider: _RecordingProvider
) -> tuple[OnlineHostInterface, ProviderInstanceInterface]:
    return cast(OnlineHostInterface, host), cast(ProviderInstanceInterface, provider)


def test_destroy_emptied_hosts_destroys_host_when_no_agents_remain(temp_mngr_ctx: MngrContext) -> None:
    """A host whose last live agent was just destroyed gets destroyed by the post-loop sweep."""
    host = _StubOnlineHost(remaining_agents=[])
    provider = _RecordingProvider()

    _destroy_emptied_hosts(
        online_hosts_with_provider=[_pair_for_emptied(host, provider)],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=[],
    )

    assert provider.destroyed_hosts == [host], (
        "Empty online host must be destroyed by the post-loop sweep so cloud-side "
        "resources (lease / VPS / btrfs subvolume) don't leak until the 7-day "
        "destroyed-host grace period eventually triggers delete_host."
    )


@pytest.mark.allow_warnings(match="still has")
def test_destroy_emptied_hosts_skips_host_with_remaining_agents(temp_mngr_ctx: MngrContext) -> None:
    """A host that still has live agents (e.g. only some targeted) is left alive."""
    # One live agent remains on the host -- destroy CLI must NOT take the host
    # out from under it. The sweep's warning names each remaining agent's name
    # and id, so the stub agent must carry both.
    host = _StubOnlineHost(remaining_agents=[SimpleNamespace(name="survivor", id="agent-1234")])
    provider = _RecordingProvider()

    _destroy_emptied_hosts(
        online_hosts_with_provider=[_pair_for_emptied(host, provider)],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=[],
    )

    assert provider.destroyed_hosts == [], (
        "Host with remaining live agents must NOT be destroyed -- the destroy CLI's "
        "'destroy host when last agent gone' contract only fires when the host is empty."
    )


@pytest.mark.allow_warnings(match="still has")
def test_destroy_emptied_hosts_keeps_a_host_whose_only_remaining_record_is_unreadable(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """An agent record that cannot be read is still that agent's files, so the host holding it is not destroyed."""
    unreadable_record = UnreadableAgentRecord(
        data_path=tmp_path / "agents" / str(AgentId.generate()) / "data.json",
        reason="Expecting value: line 1 column 1 (char 0)",
    )
    host = _StubOnlineHost(remaining_agents=[], unreadable_records=[unreadable_record])
    provider = _RecordingProvider()

    _destroy_emptied_hosts(
        online_hosts_with_provider=[_pair_for_emptied(host, provider)],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=[],
    )

    assert provider.destroyed_hosts == []


@pytest.mark.allow_warnings(match=r"^(Skipped an unreadable agent record|Not destroying host)")
@pytest.mark.parametrize(
    "is_unreadable_agent_targeted", [False, True], ids=["agent-not-on-host", "agent-whose-record-is-unreadable"]
)
def test_resolve_host_for_partition_queues_a_host_holding_an_unreadable_record_only_when_its_agent_is_targeted(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    temp_host_dir: Path,
    tmp_path: Path,
    is_unreadable_agent_targeted: bool,
) -> None:
    """Destroying the whole host destroys the agent whose record is unreadable, so it is done only when that agent is targeted.

    A provider that discovers agents from its own copy of their records still matches that agent.
    """
    provider = MockProviderInstance(
        name=ProviderInstanceName("partition-test"), host_dir=temp_host_dir, mngr_ctx=temp_mngr_ctx
    )
    host = Host(
        id=HostId.generate(),
        host_name=HostName("partition-test-host"),
        connector=PyinfraConnector(local_provider._create_local_pyinfra_host()),
        provider_instance=provider,
        mngr_ctx=temp_mngr_ctx,
    )
    unreadable_agent = host.create_agent_state(
        tmp_path,
        CreateAgentOptions(
            name=AgentName("emptied-by-crash-52719"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 52719"),
        ),
    )
    (get_agent_state_dir_path(temp_host_dir, unreadable_agent.id) / "data.json").write_text("")
    # A provider without an external copy of the record, so the host's offline view lists no agents.
    provider.mock_agent_data.clear()
    provider.mock_hosts.append(host)
    now = datetime.now(timezone.utc)
    provider.mock_offline_hosts[str(host.id)] = make_offline_host(
        CertifiedHostData(host_id=str(host.id), host_name="partition-test-host", created_at=now, updated_at=now),
        provider,
        temp_mngr_ctx,
    )
    match = AgentMatch(
        agent_id=unreadable_agent.id if is_unreadable_agent_targeted else AgentId.generate(),
        agent_name=unreadable_agent.name if is_unreadable_agent_targeted else AgentName("already-gone-52720"),
        host_id=host.id,
        host_name=host.get_name(),
        provider_name=provider.name,
    )
    online_agents: list[tuple[AgentInterface, OnlineHostInterface]] = []
    offline_hosts: list[_OfflineHostToDestroy] = []
    online_hosts_with_provider: list[tuple[OnlineHostInterface, ProviderInstanceInterface]] = []
    cache_key = (provider.name, id(temp_mngr_ctx))
    _instance_cache[cache_key] = provider
    try:
        _resolve_host_for_partition(
            str(host.id),
            {match.agent_id},
            [match],
            temp_mngr_ctx,
            threading.Lock(),
            online_agents,
            offline_hosts,
            online_hosts_with_provider,
        )
    finally:
        _instance_cache.pop(cache_key, None)

    assert [offline_host.host.id for offline_host in offline_hosts] == (
        [host.id] if is_unreadable_agent_targeted else []
    )
    assert online_agents == []
    assert online_hosts_with_provider == []


@pytest.mark.allow_warnings(match="Cannot re-check host")
def test_destroy_emptied_hosts_skips_host_when_get_agents_raises_connection_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A transient connection failure during the re-check must not destroy the host.

    Cloud-side state is unknown if we can't talk to the host; the post-destroy
    GC pass (which has its own retry semantics) is the safety net.
    """
    host = _StubOnlineHost(
        raise_on_get_agents=HostConnectionError("Connection timed out"),
    )
    provider = _RecordingProvider()

    _destroy_emptied_hosts(
        online_hosts_with_provider=[_pair_for_emptied(host, provider)],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=[],
    )

    assert provider.destroyed_hosts == []


@pytest.mark.allow_warnings(match="Skipping destroy of emptied host")
def test_destroy_emptied_hosts_tolerates_destroy_host_mngr_error(temp_mngr_ctx: MngrContext) -> None:
    """A provider.destroy_host failure on one host must not block others.

    Sweep processes hosts sequentially; a single broken host must surface as a
    warning (logged) and let the rest of the loop proceed. The post-destroy GC
    pass is the safety net for the failed one.
    """
    empty_host_a = _StubOnlineHost(remaining_agents=[])
    empty_host_b = _StubOnlineHost(remaining_agents=[])
    failing_provider = _RecordingProvider(raise_on_destroy=MngrError("provider broke"))
    working_provider = _RecordingProvider()

    failures: list[CleanupFailure] = []
    _destroy_emptied_hosts(
        online_hosts_with_provider=[
            _pair_for_emptied(empty_host_a, failing_provider),
            _pair_for_emptied(empty_host_b, working_provider),
        ],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=failures,
    )

    # The failing host's destroy was attempted; the working host's destroy still
    # ran after the failure -- the "one bad host doesn't block the others" guarantee.
    assert failing_provider.destroyed_hosts == []
    assert working_provider.destroyed_hosts == [empty_host_b]
    # This implicit emptied-host sweep is best-effort: a raised destroy_host error
    # (the local host being non-destroyable, or a transient provider error) is logged
    # and skipped, NOT recorded as a cleanup failure -- the agent destroy the user asked
    # for succeeded and GC is the safety net, so it must not make the command exit
    # non-zero. (A *returned* "destroyed-but-leaked" failure would still be recorded.)
    assert failures == []


def test_destroy_emptied_hosts_surfaces_returned_leak_failures(temp_mngr_ctx: MngrContext) -> None:
    """A host that was destroyed but left a real resource behind (a CleanupFailedGroup
    raised by destroy_host) is surfaced -- only bare "couldn't attempt" MngrErrors are skipped.
    """
    empty_host = _StubOnlineHost(remaining_agents=[])
    leak = CleanupFailure(
        category=CleanupFailureCategory.HOST_RESOURCE_REMAINS,
        message="container could not be removed",
        host_id=empty_host.id,
    )
    leaky_provider = _RecordingProvider(leak_failures_on_destroy=[leak])

    failures: list[CleanupFailure] = []
    _destroy_emptied_hosts(
        online_hosts_with_provider=[_pair_for_emptied(empty_host, leaky_provider)],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=failures,
    )

    assert leaky_provider.destroyed_hosts == [empty_host]
    assert failures == [leak]


def test_destroy_emptied_hosts_does_nothing_for_empty_input(temp_mngr_ctx: MngrContext) -> None:
    """No online hosts touched (e.g. all targets were offline) -> sweep is a no-op."""
    _destroy_emptied_hosts(
        online_hosts_with_provider=[],
        mngr_ctx=temp_mngr_ctx,
        output_opts=OutputOptions(output_format=OutputFormat.HUMAN),
        results_lock=threading.Lock(),
        failures=[],
    )
    # No assertions on side effects; we're just verifying it doesn't crash.


# --dry-run: preview targets without destroying anything.


def test_destroy_dry_run_output_human_lists_agents_and_marks_offline(capsys: pytest.CaptureFixture[str]) -> None:
    """Dry-run HUMAN output names each agent that would be destroyed and marks offline ones."""
    entries = [
        {"name": "agent-a", "host": "host-1", "offline": "false"},
        {"name": "agent-b", "host": "host-2", "offline": "true"},
    ]
    _emit_dry_run_entries(entries, [], OutputOptions(output_format=OutputFormat.HUMAN))
    captured = capsys.readouterr()
    assert "Would destroy 2 agent(s)" in captured.out
    assert "agent-a@host-1" in captured.out
    assert "agent-b@host-2 (offline)" in captured.out
    # An online agent must NOT be annotated as offline.
    assert "agent-a@host-1 (offline)" not in captured.out


def test_destroy_dry_run_output_json_reports_count(capsys: pytest.CaptureFixture[str]) -> None:
    """Dry-run JSON output is machine-readable and flags dry_run=True with a count."""
    entries = [{"name": "agent-x", "host": "host-1", "offline": "false"}]
    _emit_dry_run_entries(entries, [], OutputOptions(output_format=OutputFormat.JSON))
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["dry_run"] is True
    assert data["count"] == 1
    assert data["agents"][0]["name"] == "agent-x"


def test_destroy_dry_run_output_format_template(capsys: pytest.CaptureFixture[str]) -> None:
    """Dry-run honors a custom --format template, emitting one line per agent."""
    entries = [
        {"name": "agent-a", "host": "host-1", "offline": "false"},
        {"name": "agent-b", "host": "host-2", "offline": "true"},
    ]
    _emit_dry_run_entries(entries, [], OutputOptions(output_format=OutputFormat.HUMAN, format_template="{name}"))
    captured = capsys.readouterr()
    assert "agent-a" in captured.out
    assert "agent-b" in captured.out


def test_destroy_dry_run_empty_input_is_noop(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """'-' with empty stdin plus --dry-run is a no-op (mirrors filtered pipeline with no matches)."""
    result = cli_runner.invoke(
        destroy,
        ["-", "--force", "--dry-run"],
        input="",
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code == 0


# Host-address targeting: `mngr destroy @HOST[.PROVIDER]` / `host-<id>`.


def test_destroy_host_address_not_found_errors_without_force(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """A host address that matches nothing is an error without --force."""
    result = cli_runner.invoke(
        destroy,
        ["@no-such-host-b6f2c81a"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "Could not find host" in result.output


def test_destroy_host_address_not_found_skipped_with_force(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """With --force, a missing host is reported and skipped (idempotent cleanup scripts)."""
    result = cli_runner.invoke(
        destroy,
        ["@no-such-host-b6f2c81a", "--force"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code == 0
    assert "Host not found (skipping)" in result.output


def test_destroy_local_host_is_refused(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """The local host can never be destroyed, even when addressed explicitly."""
    result = cli_runner.invoke(
        destroy,
        ["@localhost", "--force"],
        obj=plugin_manager,
        catch_exceptions=True,
    )
    assert result.exit_code != 0
    assert "Cannot destroy the local host" in result.output


def _stub_host_target(host: _StubOnlineHost, is_explicit: bool = True) -> _OfflineHostToDestroy:
    # model_construct bypasses pydantic's isinstance validation so the
    # duck-typed stubs can stand in for the interface types.
    return _OfflineHostToDestroy.model_construct(
        host=cast(OnlineHostInterface, host),
        provider=cast(ProviderInstanceInterface, _RecordingProvider()),
        agent_names=[],
        agent_ids=[],
        is_explicit_host_target=is_explicit,
    )


def test_drop_targets_covered_by_explicit_hosts_removes_overlapping_targets() -> None:
    """Agent and host targets on an explicitly-targeted host are dropped (the host
    destruction takes them down); targets on other hosts are untouched."""
    covered_host = _StubOnlineHost()
    other_host = _StubOnlineHost()
    covered_agent = object()
    other_agent = object()
    targets = _DestroyTargets.model_construct(
        online_agents=[
            (cast(AgentInterface, covered_agent), cast(OnlineHostInterface, covered_host)),
            (cast(AgentInterface, other_agent), cast(OnlineHostInterface, other_host)),
        ],
        offline_hosts=[_stub_host_target(covered_host, is_explicit=False)],
        online_hosts_with_provider=[
            (cast(OnlineHostInterface, covered_host), cast(ProviderInstanceInterface, _RecordingProvider())),
            (cast(OnlineHostInterface, other_host), cast(ProviderInstanceInterface, _RecordingProvider())),
        ],
    )

    filtered = _drop_targets_covered_by_explicit_hosts(targets, [_stub_host_target(covered_host)])

    assert [agent for agent, _ in filtered.online_agents] == [other_agent]
    assert filtered.offline_hosts == []
    assert [host for host, _ in filtered.online_hosts_with_provider] == [other_host]


def test_destroy_single_host_records_explicit_host_destruction(temp_mngr_ctx: MngrContext) -> None:
    """An explicit host target is destroyed via provider.destroy_host and counted
    in the destroyed-hosts result (agents ride along)."""
    host = _StubOnlineHost()
    provider = _RecordingProvider()
    target = _OfflineHostToDestroy.model_construct(
        host=cast(OnlineHostInterface, host),
        provider=cast(ProviderInstanceInterface, provider),
        agent_names=[AgentName("rider-agent")],
        agent_ids=[],
        is_explicit_host_target=True,
    )
    destroyed_agents: list[AgentName] = []
    destroyed_host_names: list[str] = []
    failures: list[CleanupFailure] = []

    _destroy_single_offline_host(
        target,
        OutputOptions(output_format=OutputFormat.HUMAN),
        temp_mngr_ctx,
        threading.Lock(),
        destroyed_agents,
        failures,
        destroyed_host_names,
    )

    assert provider.destroyed_hosts == [host]
    assert destroyed_agents == [AgentName("rider-agent")]
    assert destroyed_host_names == [host.get_name()]
    assert failures == []


# === _warn_on_multi_instance_id_addresses ===


def _make_agent_match(agent_id: AgentId, host_name: str) -> AgentMatch:
    return AgentMatch(
        agent_id=agent_id,
        agent_name=AgentName("migrating-agent"),
        host_id=HostId.generate(),
        host_name=HostName(host_name),
        provider_name=ProviderInstanceName("docker"),
    )


def test_warn_on_multi_instance_id_addresses_lists_every_instance_for_a_bare_id() -> None:
    """A bare agent-id address matching instances on two hosts warns with the full instance list."""
    shared_agent_id = AgentId.generate()
    matches = [_make_agent_match(shared_agent_id, "host-one"), _make_agent_match(shared_agent_id, "host-two")]

    with capture_loguru(level="WARNING") as log_output:
        _warn_on_multi_instance_id_addresses([AgentAddress(agent=shared_agent_id)], matches)

    warning = log_output.getvalue()
    assert "ALL of which will be destroyed" in warning
    assert "ID@HOST" in warning
    for match in matches:
        assert f"{match.agent_id}@{match.host_id}" in warning


def test_warn_on_multi_instance_id_addresses_is_silent_when_not_ambiguous() -> None:
    """No warning for a single-instance id, a host-scoped id address, or a name address."""
    shared_agent_id = AgentId.generate()
    matches = [_make_agent_match(shared_agent_id, "host-one"), _make_agent_match(shared_agent_id, "host-two")]

    with capture_loguru(level="WARNING") as log_output:
        # Bare id matching exactly one instance.
        _warn_on_multi_instance_id_addresses([AgentAddress(agent=shared_agent_id)], matches[:1])
        # Host-scoped id address: the user already picked the instance.
        _warn_on_multi_instance_id_addresses(
            [AgentAddress(agent=shared_agent_id, host=HostAddress(host=matches[0].host_id))], matches
        )
        # Name address: plural name matches are the documented filter semantics.
        _warn_on_multi_instance_id_addresses([AgentAddress(agent=AgentName("migrating-agent"))], matches)

    assert log_output.getvalue() == ""


def test_provider_names_for_host_discovery_narrows_when_every_address_is_scoped() -> None:
    """Fully provider-scoped host addresses narrow discovery to exactly the named
    providers (deduplicated, first-seen order), so an unrelated provider's broken
    discovery cannot abort the destroy."""
    addresses = [
        HostAddress(host=HostId.generate(), provider=ProviderInstanceName("docker")),
        HostAddress(host=HostName("shared-box"), provider=ProviderInstanceName("modal")),
        HostAddress(host=HostId.generate(), provider=ProviderInstanceName("docker")),
    ]

    assert _provider_names_for_host_discovery(addresses) == ("docker", "modal")


def test_provider_names_for_host_discovery_full_scan_when_any_address_is_unscoped() -> None:
    """One provider-less address can match a host on any provider, so the scan
    stays full (None) -- including for the empty address list."""
    scoped = HostAddress(host=HostId.generate(), provider=ProviderInstanceName("docker"))
    unscoped = HostAddress(host=HostName("wandering-host"))

    assert _provider_names_for_host_discovery([scoped, unscoped]) is None
    assert _provider_names_for_host_discovery([unscoped]) is None
    assert _provider_names_for_host_discovery([]) is None
