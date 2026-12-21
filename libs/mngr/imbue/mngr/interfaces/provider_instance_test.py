"""Tests for ProviderInstanceInterface default method implementations."""

import threading
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.test_utils import poll_until
from imbue.imbue_common.model_update import to_update
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.interfaces.data_types import BoundedHostRead
from imbue.mngr.interfaces.data_types import BoundedProviderDiscoveryResult
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CpuResources
from imbue.mngr.interfaces.data_types import HostAgentsRead
from imbue.mngr.interfaces.data_types import HostBootInfo
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.provider_instance import HostDiscoveryReadRegistry
from imbue.mngr.interfaces.provider_instance import _build_agent_details_from_online_agent
from imbue.mngr.interfaces.provider_instance import _discover_agents_on_host
from imbue.mngr.interfaces.provider_instance import bounded_result_from_cached_hosts
from imbue.mngr.interfaces.provider_instance import build_agent_details_from_offline_ref
from imbue.mngr.interfaces.provider_instance import discover_hosts_within_per_host_timeout
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.utils.testing import capture_loguru


def _make_certified_data(host_id: HostId) -> CertifiedHostData:
    now = datetime.now(timezone.utc)
    return CertifiedHostData(
        host_id=str(host_id),
        host_name="test-host",
        idle_timeout_seconds=3600,
        activity_sources=(ActivitySource.SSH,),
        image="test-image:latest",
        created_at=now,
        updated_at=now,
    )


def _make_agent_ref(host_id: HostId, agent_id: AgentId, provider_name: ProviderInstanceName) -> DiscoveredAgent:
    return DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("test-agent"),
        provider_name=provider_name,
        certified_data={
            "command": "sleep 999",
            "work_dir": "/tmp/test",
            "type": "generic",
        },
    )


def _make_offline_host(host_id: HostId, provider: MockProviderInstance, mngr_ctx: MngrContext) -> OfflineHost:
    return OfflineHost(
        id=host_id,
        certified_host_data=_make_certified_data(host_id),
        provider_instance=provider,
        mngr_ctx=mngr_ctx,
    )


def _make_mock_online_host(host_id: HostId) -> MagicMock:
    """Create a MagicMock that passes isinstance(host, OnlineHostInterface) checks.

    Sets up the minimum return values needed by _build_host_details_from_host.
    """
    host = MagicMock(spec=OnlineHostInterface)
    host.id = host_id
    host.get_name.return_value = "test-host"
    host.get_state.return_value = HostState.RUNNING
    host.get_ssh_connection_info.return_value = None
    host.read_boot_info.return_value = HostBootInfo()
    host.get_provider_resources.return_value = None
    host.is_lock_held.return_value = False
    host.get_certified_data.return_value = _make_certified_data(host_id)
    host.get_snapshots.return_value = []
    host.get_reported_activity_time.return_value = None
    return host


@pytest.fixture
def host_id() -> HostId:
    return HostId.generate()


@pytest.fixture
def provider(temp_host_dir: Path, temp_mngr_ctx: MngrContext) -> MockProviderInstance:
    return MockProviderInstance(
        name=ProviderInstanceName("test"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )


def test_get_host_and_agent_details_disconnects_host(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """get_host_and_agent_details disconnects the host after collecting details."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.return_value = []

    provider.mock_hosts = [online_host]

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_id = AgentId.generate()
    agent_ref = _make_agent_ref(host_id, agent_id, provider.name)

    provider.get_host_and_agent_details(host_ref, [agent_ref])

    online_host.disconnect.assert_called_once()


def test_get_host_and_agent_details_disconnects_on_connection_error(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """get_host_and_agent_details disconnects the host even when HostConnectionError occurs."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("SSH error")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_id = AgentId.generate()
    agent_ref = _make_agent_ref(host_id, agent_id, provider.name)

    provider.get_host_and_agent_details(host_ref, [agent_ref])

    online_host.disconnect.assert_called_once()


def test_connection_error_during_get_agents_falls_back_to_offline(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """HostConnectionError during host.get_agents() should fall back to offline data."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("SSH error (Error reading SSH protocol banner)")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_id = AgentId.generate()
    agent_ref = _make_agent_ref(host_id, agent_id, provider.name)

    # This should NOT raise -- it should fall back to offline data
    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, [agent_ref])

    assert len(agent_details_list) == 1
    assert agent_details_list[0].name == "test-agent"
    assert agent_details_list[0].state == AgentLifecycleState.STOPPED


def test_connection_error_during_agent_detail_building_falls_back_to_offline(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """HostConnectionError during _build_agent_details_from_online_agent should fall back to offline data."""
    agent_id = AgentId.generate()

    # Create a mock agent that raises HostConnectionError when get_reported_url is called.
    # Earlier methods (get_reported_activity_time, get_command, etc.) must succeed
    # so the error occurs mid-way through _build_agent_details_from_online_agent.
    mock_agent = MagicMock()
    mock_agent.id = agent_id
    mock_agent.name = AgentName("test-agent")
    mock_agent.get_reported_activity_time.return_value = None
    mock_agent.get_reported_url.side_effect = HostConnectionError("SSH connection dropped")

    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.return_value = [mock_agent]
    online_host.get_activity_config.return_value = MagicMock(
        idle_mode=MagicMock(value="ssh"),
        idle_timeout_seconds=3600,
        activity_sources=(ActivitySource.SSH,),
    )

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_ref = _make_agent_ref(host_id, agent_id, provider.name)

    # This should NOT raise -- it should fall back to offline data
    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, [agent_ref])

    assert len(agent_details_list) == 1
    assert agent_details_list[0].name == "test-agent"
    assert agent_details_list[0].state == AgentLifecycleState.STOPPED


def _make_mock_online_agent(agent_id: AgentId) -> MagicMock:
    """A MagicMock agent with the minimum wiring _build_agent_details_from_online_agent needs."""
    agent = MagicMock()
    agent.id = agent_id
    agent.name = AgentName("live-agent")
    agent.agent_type = "claude"
    agent.get_reported_activity_time.return_value = None
    agent.get_command.return_value = CommandString("claude")
    agent.work_dir = Path("/tmp/work")
    agent.get_created_branch_name.return_value = None
    agent.get_checked_out_branch_name.return_value = None
    agent.create_time = datetime.now(timezone.utc)
    agent.get_is_start_on_boot.return_value = False
    agent.get_reported_url.return_value = None
    agent.get_reported_session_title.return_value = None
    agent.get_labels.return_value = {}
    agent.get_lifecycle_state.return_value = AgentLifecycleState.RUNNING
    agent.probe_lifecycle_from_snapshot.return_value = LifecycleProbeResult(
        state=AgentLifecycleState.RUNNING, pid=4321
    )
    return agent


def _make_activity_config_mock() -> MagicMock:
    return MagicMock(
        idle_mode=MagicMock(value="ssh"), idle_timeout_seconds=3600, activity_sources=(ActivitySource.SSH,)
    )


def test_build_agent_details_populates_pid_from_probe(host_id: HostId) -> None:
    """The single lifecycle probe supplies both state and pid, local or remote.

    A remote agent's pid is a PID in the remote host's namespace; it is carried
    anyway (consumers gate any in-process watching on the local provider).
    """
    for provider_name in ("local", "modal"):
        online_host = _make_mock_online_host(host_id)
        online_host.get_activity_config.return_value = _make_activity_config_mock()
        agent = _make_mock_online_agent(AgentId.generate())
        host_details = HostDetails(id=host_id, name="test-host", provider_name=ProviderInstanceName(provider_name))

        details = _build_agent_details_from_online_agent(agent, host_details, online_host, None, {}, None)

        assert details.state == AgentLifecycleState.RUNNING
        assert details.pid == 4321
        assert details.host.provider_name == ProviderInstanceName(provider_name)
        agent.probe_lifecycle_from_snapshot.assert_called_once()


def test_build_agent_details_carries_the_probed_turn_end(host_id: HostId) -> None:
    online_host = _make_mock_online_host(host_id)
    online_host.get_activity_config.return_value = _make_activity_config_mock()
    agent = _make_mock_online_agent(AgentId.generate())
    turn_end = TurnEnd(kind=TurnEndKind.FAILED, native_type="model_not_found", ended_at=datetime.now(timezone.utc))
    agent.probe_lifecycle_from_snapshot.return_value = LifecycleProbeResult(
        state=AgentLifecycleState.WAITING, turn_end=turn_end
    )
    host_details = HostDetails(id=host_id, name="test-host", provider_name=ProviderInstanceName("local"))

    details = _build_agent_details_from_online_agent(agent, host_details, online_host, None, {}, None)

    assert (details.state, details.turn_end) == (AgentLifecycleState.WAITING, turn_end)


def test_build_agent_details_carries_the_reported_session_title(host_id: HostId) -> None:
    online_host = _make_mock_online_host(host_id)
    online_host.get_activity_config.return_value = _make_activity_config_mock()
    agent = _make_mock_online_agent(AgentId.generate())
    agent.get_reported_session_title.return_value = "Fix the flaky login test"
    host_details = HostDetails(id=host_id, name="test-host", provider_name=ProviderInstanceName("local"))

    details = _build_agent_details_from_online_agent(agent, host_details, online_host, None, {}, None)

    assert details.session_title == "Fix the flaky login test"


def test_connection_error_fallback_applies_provider_state_override(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """A provider that confirms the host is up out-of-band overrides the offline state.

    Mirrors a docker container that is still running but whose inner sshd has
    died: the connection-error fallback must report the provider's override
    (UNKNOWN -- observed up but unreadable) on both the host and every agent's
    nested host, not the default offline-derived CRASHED that would make minds
    skip a host restart's stop step.
    """
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("Error reading SSH protocol banner")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}
    provider.mock_connection_error_fallback_state = HostState.UNKNOWN

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider.name)

    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, [agent_ref])

    assert host_details.state == HostState.UNKNOWN
    assert len(agent_details_list) == 1
    assert agent_details_list[0].host.state == HostState.UNKNOWN


def test_authentication_failure_reports_unauthenticated(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """An inner-SSH authentication failure reports UNAUTHENTICATED, not an offline or UNKNOWN state.

    A HostAuthenticationError means our credential was rejected or the host's
    sshd could not be verified against known_hosts -- conditions a host restart
    cannot fix (it routes through the same rejected credential and does not touch
    our known_hosts). So it is terminal (UNAUTHENTICATED), distinct from the
    non-auth "up but unreadable" fallback (UNKNOWN) and taken regardless of any
    provider fallback-state override.
    """
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostAuthenticationError("Authentication failed when connecting to host")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}
    # Even if the provider offers an out-of-band override, the auth path takes
    # precedence -- an auth failure is terminal, not a restart-worthy override.
    provider.mock_connection_error_fallback_state = HostState.UNKNOWN

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider.name)

    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, [agent_ref])

    assert host_details.state == HostState.UNAUTHENTICATED
    assert len(agent_details_list) == 1
    assert agent_details_list[0].host.state == HostState.UNAUTHENTICATED


def test_connection_error_fallback_without_override_uses_offline_state(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """Without a provider override, the fallback keeps the default offline-derived state.

    A shutdown-capable provider with no recorded stop reason derives CRASHED.
    This pins that the override hook is purely additive: a provider that does
    not implement it is unaffected.
    """
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("Error reading SSH protocol banner")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}
    # mock_connection_error_fallback_state left at its default (None).

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider.name)

    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, [agent_ref])

    assert host_details.state == HostState.CRASHED
    assert agent_details_list[0].host.state == HostState.CRASHED


def test_connection_error_fallback_reports_the_provider_recorded_resources(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """The offline fallback still reports the host's size, read from the provider's records."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("Error reading SSH protocol banner")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}
    provider.mock_host_resources = HostResources(cpu=CpuResources(count=3), memory_gb=6.0)

    host_ref = DiscoveredHost(host_id=host_id, host_name=HostName("test-host"), provider_name=provider.name)
    host_details, _agent_details_list = provider.get_host_and_agent_details(host_ref, [])

    assert host_details.resource is not None
    assert host_details.resource.cpu.count == 3
    assert host_details.resource.memory_gb == 6.0


def test_online_host_whose_recorded_size_cannot_be_read_lists_with_no_size(
    host_id: HostId, provider: MockProviderInstance
) -> None:
    """A provider that cannot answer an online host's size from its records degrades the row, not the listing."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.return_value = []
    online_host.get_provider_resources.side_effect = MngrError("no recorded shape for this host")
    provider.mock_hosts = [online_host]

    host_ref = DiscoveredHost(host_id=host_id, host_name=HostName("test-host"), provider_name=provider.name)
    with capture_loguru() as captured:
        host_details, _agent_details_list = provider.get_host_and_agent_details(host_ref, [])

    assert host_details.state == HostState.RUNNING
    assert host_details.resource is None
    assert "Could not read the recorded size of host" in captured.getvalue()


def test_offline_field_generators_populate_plugin_data_via_get_host_and_agent_details(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """When a host falls back to offline data, offline_field_generators populate plugin fields."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.side_effect = HostConnectionError("SSH error")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [online_host, offline_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}

    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
    )
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider.name)
    offline_field_generators = {"demo": {"kind": lambda ref, host: ref.certified_data.get("type")}}

    _host_details, agent_details_list = provider.get_host_and_agent_details(
        host_ref, [agent_ref], offline_field_generators=offline_field_generators
    )

    assert len(agent_details_list) == 1
    assert agent_details_list[0].plugin == {"demo": {"kind": "generic"}}


# discover_hosts_and_agents disconnect tests


def test_discover_agents_on_host_disconnects(host_id: HostId, provider: MockProviderInstance) -> None:
    """_discover_agents_on_host calls discover_agents then disconnect."""
    mock_host = MagicMock(spec=HostInterface)
    mock_host.id = host_id
    mock_host.get_name.return_value = HostName("test-host")
    mock_host.discover_agents.return_value = []

    provider.mock_hosts = [mock_host]

    result = _discover_agents_on_host(provider, host_id)

    # A plain HostInterface (not online) has no SSH endpoint to report.
    assert result == HostAgentsRead(agents=(), ssh_info=None)
    mock_host.disconnect.assert_called_once()


def test_discover_hosts_and_agents_disconnects_hosts(
    host_id: HostId, provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """discover_hosts_and_agents disconnects each host after fetching agents."""
    mock_host = MagicMock(spec=HostInterface)
    mock_host.id = host_id
    mock_host.get_name.return_value = HostName("test-host")
    mock_host.get_state.return_value = HostState.RUNNING
    mock_host.discover_agents.return_value = []

    provider.mock_hosts = [mock_host]

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    mock_host.disconnect.assert_called_once()


# build_agent_details_from_offline_ref offline field generator tests


def _make_offline_host_details(host_id: HostId, provider_name: ProviderInstanceName) -> HostDetails:
    return HostDetails(
        id=host_id,
        name="test-host",
        provider_name=provider_name,
        state=HostState.CRASHED,
    )


def test_build_agent_details_from_offline_ref_without_generators_has_empty_plugin(host_id: HostId) -> None:
    """With no offline field generators, plugin data is empty (the prior behavior)."""
    provider_name = ProviderInstanceName("test")
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider_name)
    host_details = _make_offline_host_details(host_id, provider_name)

    agent_details = build_agent_details_from_offline_ref(agent_ref, host_details)

    assert agent_details.plugin == {}


def test_build_agent_details_from_offline_ref_populates_plugin_data(host_id: HostId) -> None:
    """Offline field generators receive (agent_ref, host_details) and populate plugin data."""
    provider_name = ProviderInstanceName("test")
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("test-agent"),
        provider_name=provider_name,
        certified_data={"plugin": {"demo_plugin": {"flag": True}}},
    )
    host_details = _make_offline_host_details(host_id, provider_name)
    offline_field_generators = {
        "demo_plugin": {
            "flag": lambda ref, host: ref.certified_data.get("plugin", {}).get("demo_plugin", {}).get("flag", False),
        }
    }

    agent_details = build_agent_details_from_offline_ref(agent_ref, host_details, offline_field_generators)

    assert agent_details.plugin == {"demo_plugin": {"flag": True}}


def test_build_agent_details_from_offline_ref_omits_none_field_values(host_id: HostId) -> None:
    """Fields whose generator returns None are omitted, and empty plugins are dropped."""
    provider_name = ProviderInstanceName("test")
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider_name)
    host_details = _make_offline_host_details(host_id, provider_name)
    offline_field_generators = {
        "plugin_a": {
            "present": lambda ref, host: "yes",
            "absent": lambda ref, host: None,
        },
        "plugin_b": {
            "also_absent": lambda ref, host: None,
        },
    }

    agent_details = build_agent_details_from_offline_ref(agent_ref, host_details, offline_field_generators)

    assert agent_details.plugin == {"plugin_a": {"present": "yes"}}


def test_discover_hosts_and_agents_tolerates_per_host_connection_error(
    provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """One host's HostConnectionError must not poison the provider's whole enumeration.

    A wedged container (sshd hang, banner reset, auth failure) used to abort
    the provider's entire discovery, which downstream blanked the discovery
    snapshot and broke mngr_forward's resolver for every workspace. The
    unreachable host now falls back to its offline view (here yielding no
    persisted agents) while the rest of the provider's hosts come through
    normally.
    """
    healthy_host_id = HostId.generate()
    broken_host_id = HostId.generate()
    healthy_agent_id = AgentId.generate()
    healthy_agent_ref = _make_agent_ref(healthy_host_id, healthy_agent_id, provider.name)

    healthy_host = MagicMock(spec=HostInterface)
    healthy_host.id = healthy_host_id
    healthy_host.get_name.return_value = HostName("healthy-host")
    healthy_host.get_state.return_value = HostState.RUNNING
    healthy_host.discover_agents.return_value = [healthy_agent_ref]

    broken_host = MagicMock(spec=HostInterface)
    broken_host.id = broken_host_id
    broken_host.get_name.return_value = HostName("broken-host")
    broken_host.get_state.return_value = HostState.RUNNING
    broken_host.discover_agents.side_effect = HostConnectionError("SSH error (Error reading SSH protocol banner)")

    provider.mock_hosts = [healthy_host, broken_host]
    # The broken host has an offline view (mock_agent_data is empty, so it
    # yields no agents). Without one, to_offline_host would raise and -- since
    # the offline fallback no longer swallows that -- re-poison the provider.
    provider.mock_offline_hosts = {str(broken_host_id): _make_offline_host(broken_host_id, provider, temp_mngr_ctx)}

    results = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    healthy_ref = next(ref for ref in results if ref.host_id == healthy_host_id)
    assert results[healthy_ref] == [healthy_agent_ref]

    broken_ref = next(ref for ref in results if ref.host_id == broken_host_id)
    assert results[broken_ref] == []

    # The connected_host context manager's finally must still run on the
    # failure path, so both hosts had disconnect() called.
    healthy_host.disconnect.assert_called_once()
    broken_host.disconnect.assert_called_once()

    # The cache-invalidation hook must fire for the broken host so providers
    # that cache per-host state (docker/modal/lima/vps_docker) drop the
    # wedged entry instead of replaying it on the next discovery cycle.
    assert provider.connection_errors_cleared == [broken_host_id]


def test_discover_hosts_and_agents_falls_back_to_offline_on_connection_error(
    provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """When the online path raises HostConnectionError but the provider has
    an offline view (e.g. a docker container that is still RUNNING but
    whose sshd has died), agents from the offline view should populate the
    discovery result. This mirrors the behavior of a fully-stopped
    container, whose agents remain visible via the offline path.
    """
    host_id = HostId.generate()
    agent_id = AgentId.generate()

    broken_host = MagicMock(spec=HostInterface)
    broken_host.id = host_id
    broken_host.get_name.return_value = HostName("ssh-dead-host")
    broken_host.get_state.return_value = HostState.RUNNING
    broken_host.discover_agents.side_effect = HostConnectionError("Error reading SSH protocol banner")

    offline_host = _make_offline_host(host_id, provider, temp_mngr_ctx)
    provider.mock_hosts = [broken_host]
    provider.mock_offline_hosts = {str(host_id): offline_host}
    provider.mock_agent_data = [
        {
            "id": str(agent_id),
            "name": "ssh-dead-agent",
            "labels": {"workspace": "ws-42", "is_primary": "true"},
        }
    ]

    results = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    host_ref = next(iter(results))
    assert host_ref.host_id == host_id
    offline_agents = results[host_ref]
    assert len(offline_agents) == 1
    assert offline_agents[0].agent_id == agent_id
    # Labels must be preserved through the offline fallback so downstream
    # consumers (e.g. minds, which filters on workspace/is_primary labels)
    # do not silently drop the agents.
    assert offline_agents[0].labels == {"workspace": "ws-42", "is_primary": "true"}

    # The connected_host cleanup and on_connection_error hook still run.
    broken_host.disconnect.assert_called_once()
    assert provider.connection_errors_cleared == [host_id]


# discover_hosts_and_agents_within_timeouts per-host timeout tests


class _PerHostGatedProvider(MockProviderInstance):
    """Provider whose per-host agent reads can be individually gated.

    Exercises the per-host timeout in ``discover_hosts_and_agents_within_timeouts``
    without a live host connection: ``read_host_agents_for_bounded_discovery`` blocks
    for ``gated_host_id`` until ``release()`` is called, and returns the configured
    agents for every other host immediately.
    """

    gated_host_id: HostId | None = Field(default=None)
    agents_by_host_id: dict[str, list[DiscoveredAgent]] = Field(default_factory=dict)
    mock_host_ssh_info: SSHInfo | None = Field(default=None)

    _gate: threading.Event = PrivateAttr(default_factory=threading.Event)
    # Records the ``timeout_seconds`` seen on each per-host read, keyed by host id, so tests
    # can assert the per-host bound is threaded down (and how many reads were started).
    _read_timeouts_by_host_id: dict[str, list[float]] = PrivateAttr(default_factory=dict)
    _record_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def discover_hosts(
        self,
        cg: ConcurrencyGroup,
        include_destroyed: bool = False,
    ) -> list[DiscoveredHost]:
        return list(self.mock_discovered_hosts)

    def read_host_agents_for_bounded_discovery(
        self,
        host_ref: DiscoveredHost,
        timeout_seconds: float,
    ) -> HostAgentsRead:
        with self._record_lock:
            self._read_timeouts_by_host_id.setdefault(str(host_ref.host_id), []).append(timeout_seconds)
        if self.gated_host_id is not None and host_ref.host_id == self.gated_host_id:
            self._gate.wait()
        return HostAgentsRead(
            agents=tuple(self.agents_by_host_id.get(str(host_ref.host_id), [])),
            ssh_info=self.mock_host_ssh_info,
        )

    def read_count_for_host(self, host_id: HostId) -> int:
        with self._record_lock:
            return len(self._read_timeouts_by_host_id.get(str(host_id), []))

    def read_timeouts_for_host(self, host_id: HostId) -> list[float]:
        with self._record_lock:
            return list(self._read_timeouts_by_host_id.get(str(host_id), []))

    def release(self) -> None:
        self._gate.set()


def test_discover_within_timeouts_marks_slow_host_unknown(temp_host_dir: Path, temp_mngr_ctx: MngrContext) -> None:
    """A host whose agent read exceeds the per-host timeout is reported UNKNOWN, and the
    method returns without waiting for that host -- other hosts' agents still come through."""
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    fast_host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("fast"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    slow_host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("slow"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    fast_agent = _make_agent_ref(fast_host.host_id, AgentId.generate(), provider.name)
    provider.mock_discovered_hosts = [fast_host, slow_host]
    provider.agents_by_host_id = {str(fast_host.host_id): [fast_agent]}
    provider.gated_host_id = slow_host.host_id

    try:
        result = provider.discover_hosts_and_agents_within_timeouts(
            cg=temp_mngr_ctx.concurrency_group,
            host_discovery_timeout_seconds=1.0,
            agent_discovery_timeout_seconds=1.0,
        )

        assert slow_host.host_id in result.unknown_host_ids
        assert fast_host.host_id not in result.unknown_host_ids
        assert {h.host_id for h in result.hosts} == {fast_host.host_id}
        assert {a.agent_id for a in result.agents} == {fast_agent.agent_id}
    finally:
        # Release the orphaned read so its daemon thread can exit cleanly.
        provider.release()


def test_discover_within_timeouts_returns_all_when_fast(temp_host_dir: Path, temp_mngr_ctx: MngrContext) -> None:
    """With no slow host, every host's agents are returned and nothing is marked unknown."""
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("h"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    agent = _make_agent_ref(host.host_id, AgentId.generate(), provider.name)
    provider.mock_discovered_hosts = [host]
    provider.agents_by_host_id = {str(host.host_id): [agent]}

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=5.0,
        agent_discovery_timeout_seconds=5.0,
    )

    assert result.unknown_host_ids == ()
    assert {h.host_id for h in result.hosts} == {host.host_id}
    assert {a.agent_id for a in result.agents} == {agent.agent_id}


def test_discover_within_timeouts_carries_host_ssh_info(temp_host_dir: Path, temp_mngr_ctx: MngrContext) -> None:
    """The bounded read captures each host's SSH endpoint into ``host_ssh_infos`` so the streaming
    poller can re-emit it as HOST_SSH_INFO -- this is what lets the minds forward tunnel to any
    remote host (docker/lima/etc.), not just imbue_cloud."""
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("h"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    ssh_info = SSHInfo(
        user="root",
        host="203.0.113.9",
        port=32771,
        key_path=temp_host_dir / "keys" / "id",
        command="ssh -i /keys/id -p 32771 root@203.0.113.9",
    )
    provider.mock_discovered_hosts = [host]
    provider.agents_by_host_id = {str(host.host_id): []}
    provider.mock_host_ssh_info = ssh_info

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=5.0,
        agent_discovery_timeout_seconds=5.0,
    )

    assert result.host_ssh_infos == ((host.host_id, ssh_info),)


def test_discover_within_timeouts_omits_ssh_info_for_local_host(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A host with no SSH endpoint (a local host) contributes no HOST_SSH_INFO."""
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("local"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    provider.mock_discovered_hosts = [host]
    provider.agents_by_host_id = {str(host.host_id): []}
    provider.mock_host_ssh_info = None

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=5.0,
        agent_discovery_timeout_seconds=5.0,
    )

    assert result.host_ssh_infos == ()


def test_bounded_result_from_cached_hosts_reads_only_running_hosts(
    host_id: HostId, provider: MockProviderInstance
) -> None:
    """The batch-provider helper (used by vps/modal) reads the SSH endpoint and the published endpoints
    off each RUNNING host's cached object and skips non-running hosts (whose tunnel would fail anyway)."""
    online_host = MagicMock(spec=OnlineHostInterface)
    online_host.id = host_id
    online_host.get_ssh_connection_info.return_value = ("root", "203.0.113.5", 2222, Path("/keys/id"))
    online_host.get_ssh_known_hosts_path.return_value = None
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="203.0.113.5", host_port=59000)
    online_host.get_published_endpoints.return_value = [endpoint]
    provider.mock_hosts = [online_host]

    running = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("running"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    stopped = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("stopped"),
        provider_name=provider.name,
        host_state=HostState.STOPPED,
    )

    result = bounded_result_from_cached_hosts(provider, {running: [], stopped: []})

    assert result.hosts == (running, stopped)
    assert result.host_ssh_infos == (
        (
            host_id,
            SSHInfo(
                user="root",
                host="203.0.113.5",
                port=2222,
                key_path=Path("/keys/id"),
                command="ssh -i /keys/id -p 2222 root@203.0.113.5",
            ),
        ),
    )
    assert result.host_published_endpoints == ((host_id, (endpoint,)),)
    # The stopped host was skipped before any get_host connection attempt.
    online_host.get_ssh_connection_info.assert_called_once()


def test_discover_within_timeouts_threads_host_timeout_into_read(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The per-host timeout is threaded into each host's read (bounded), not left as None.

    Change 1: without a hard per-command timeout, an abandoned read runs forever; here we
    assert the read receives exactly the ``host_discovery_timeout_seconds`` value.
    """
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("h"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    provider.mock_discovered_hosts = [host]
    provider.agents_by_host_id = {
        str(host.host_id): [_make_agent_ref(host.host_id, AgentId.generate(), provider.name)]
    }

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        # Deliberately distinct from the agent timeout so a bug that passes the wrong value
        # (or None) would be caught.
        host_discovery_timeout_seconds=4.0,
        agent_discovery_timeout_seconds=9.0,
    )

    assert result.unknown_host_ids == ()
    assert provider.read_timeouts_for_host(host.host_id) == [4.0]


def test_discover_within_timeouts_reuses_in_flight_read_across_polls(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A host whose prior read is still in flight is not re-read on the next poll, and the
    skip is logged as a warning.

    Change 2: sharing one registry across two polls, a permanently-gated host's read is
    started exactly once (the second poll reuses the in-flight future), both polls report it
    UNKNOWN, and a wedged-host warning is emitted.
    """
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    wedged_host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("wedged"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    provider.mock_discovered_hosts = [wedged_host]
    provider.gated_host_id = wedged_host.host_id
    registry = HostDiscoveryReadRegistry()

    try:
        with capture_loguru() as log_output:
            first = provider.discover_hosts_and_agents_within_timeouts(
                cg=temp_mngr_ctx.concurrency_group,
                host_discovery_timeout_seconds=0.3,
                agent_discovery_timeout_seconds=0.3,
                registry=registry,
            )
            # The first poll must have actually started the read (and stored its future) before
            # the second poll, so the second poll sees it as in-flight.
            assert poll_until(lambda: provider.read_count_for_host(wedged_host.host_id) >= 1)
            second = provider.discover_hosts_and_agents_within_timeouts(
                cg=temp_mngr_ctx.concurrency_group,
                host_discovery_timeout_seconds=0.3,
                agent_discovery_timeout_seconds=0.3,
                registry=registry,
            )

        assert wedged_host.host_id in first.unknown_host_ids
        assert wedged_host.host_id in second.unknown_host_ids
        # The read was started exactly once across both polls (the second reused the in-flight one).
        assert provider.read_count_for_host(wedged_host.host_id) == 1
        assert "prior read still in flight" in log_output.getvalue()
    finally:
        # Release the orphaned read so its daemon thread can exit cleanly.
        provider.release()


def test_discover_within_timeouts_harvests_late_finished_read_on_next_poll(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A wedged host whose read finishes late is harvested (reported discovered) on a later poll.

    Change 2: complements the in-flight-skip path. Sharing one registry, a gated host is
    UNKNOWN on the first poll (its read is left in flight). After the gate is released and the
    read completes, the next poll harvests that finished future -- the host is now discovered
    (its agents surface) rather than UNKNOWN -- and the registry entry is cleared so a third
    poll starts a fresh read.
    """
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("late"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    agent = _make_agent_ref(host.host_id, AgentId.generate(), provider.name)
    provider.mock_discovered_hosts = [host]
    provider.gated_host_id = host.host_id
    provider.agents_by_host_id = {str(host.host_id): [agent]}
    registry = HostDiscoveryReadRegistry()

    first = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=0.3,
        agent_discovery_timeout_seconds=0.3,
        registry=registry,
    )
    # The first poll left the read in flight (host UNKNOWN, one read started).
    assert host.host_id in first.unknown_host_ids
    assert poll_until(lambda: provider.read_count_for_host(host.host_id) >= 1)

    # Let the wedged read complete, then wait until its future is actually done so the next
    # poll takes the harvest branch rather than the still-in-flight branch.
    provider.release()
    in_flight = registry.future_by_host_id[host.host_id]
    assert poll_until(in_flight.done)
    # The host's listing changed since the read was started; the harvest reports it as listed now.
    stopped_host = host.model_copy_update(to_update(host.field_ref().host_state, HostState.STOPPED))
    provider.mock_discovered_hosts = [stopped_host]

    second = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=0.3,
        agent_discovery_timeout_seconds=0.3,
        registry=registry,
    )
    # The finished-late read is harvested: the host is discovered (not UNKNOWN) and its agent
    # surfaces, without starting a second read.
    assert host.host_id not in second.unknown_host_ids
    assert second.hosts == (stopped_host,)
    assert {a.agent_id for a in second.agents} == {agent.agent_id}
    assert provider.read_count_for_host(host.host_id) == 1
    # The harvest cleared the registry entry, so a third poll starts a fresh read.
    assert host.host_id not in registry.future_by_host_id
    provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=0.3,
        agent_discovery_timeout_seconds=0.3,
        registry=registry,
    )
    assert provider.read_count_for_host(host.host_id) == 2


class _UnexpectedHostReadError(Exception):
    """A host-read failure outside the expected discovery failure modes (neither MngrError nor OSError)."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.allow_warnings(match="Unhandled exception in thread")
def test_discover_within_per_host_timeout_rereads_a_host_whose_read_crashed(temp_mngr_ctx: MngrContext) -> None:
    """A read that crashes with an unexpected exception leaves its host unknown for that poll only.

    The next poll sharing the registry reads the host again, rather than skipping it as
    a read still in flight.

    The crash this provokes is logged by the reading thread as it unwinds, which can happen
    after the discovery call has already returned on its timeout, so the record is allowed for
    the whole test rather than only inside the capture. The match keeps every other warning
    failing.
    """
    host_id = HostId.generate()
    read_attempts: list[HostId] = []

    def read_crashing_host() -> BoundedHostRead:
        read_attempts.append(host_id)
        raise _UnexpectedHostReadError("listing output could not be shaped")

    registry = HostDiscoveryReadRegistry()
    with capture_loguru() as log_output:
        for _ in range(2):
            result = discover_hosts_within_per_host_timeout(
                provider_name=ProviderInstanceName("crashing"),
                cg=temp_mngr_ctx.concurrency_group,
                read_host_by_host_id={host_id: read_crashing_host},
                host_discovery_timeout_seconds=2.0,
                registry=registry,
            )
            assert result.unknown_host_ids == (host_id,)

    assert len(read_attempts) == 2
    assert "prior read still in flight" not in log_output.getvalue()


# Persisted-agent healing (heal_persisted_agent_data)


class _HealingStubHost:
    """Duck-typed ``OnlineHostInterface`` stand-in for healing tests.

    Healing only touches ``id``, ``is_lock_held()`` and ``discover_agents()``,
    so a full interface implementation would be pure boilerplate; call sites
    ``cast`` it (same pattern as the destroy CLI's stub host tests).
    """

    def __init__(
        self,
        host_id: HostId,
        fresh_agents: list[DiscoveredAgent],
        is_lock_held: bool,
    ) -> None:
        self.id = host_id
        self.fresh_agents = list(fresh_agents)
        self.is_lock_held_value = is_lock_held
        self.lock_probe_count = 0
        self.discover_timeouts: list[float | None] = []

    def is_lock_held(self) -> bool:
        self.lock_probe_count += 1
        return self.is_lock_held_value

    def discover_agents(self, timeout_seconds: float | None = None) -> list[DiscoveredAgent]:
        self.discover_timeouts.append(timeout_seconds)
        return list(self.fresh_agents)


class _HealingRecordingProvider(MockProviderInstance):
    """MockProviderInstance that supports persistence and records healing writes."""

    persisted_agent_data_calls: list[tuple[HostId, dict]] = Field(default_factory=list)
    removed_agent_ids: list[tuple[HostId, AgentId]] = Field(default_factory=list)
    persisted_list_read_count: int = Field(default=0)

    @property
    def is_agent_data_persistence_supported(self) -> bool:
        return True

    def list_persisted_agent_data_for_host(self, host_id: HostId) -> list[dict]:
        self.persisted_list_read_count += 1
        return [dict(record) for record in self.mock_agent_data]

    def persist_agent_data(self, host_id: HostId, agent_data: Mapping[str, object]) -> None:
        self.persisted_agent_data_calls.append((host_id, dict(agent_data)))

    def remove_persisted_agent_data(self, host_id: HostId, agent_id: AgentId) -> None:
        self.removed_agent_ids.append((host_id, agent_id))


def _make_live_agent(host_id: HostId, provider_name: ProviderInstanceName) -> DiscoveredAgent:
    agent_id = AgentId.generate()
    return DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName(f"agent-{agent_id}"),
        provider_name=provider_name,
        certified_data={"id": str(agent_id), "name": f"agent-{agent_id}", "work_dir": "/tmp/test"},
    )


def _make_healing_provider(
    temp_host_dir: Path,
    temp_mngr_ctx: MngrContext,
    persisted_records: list[dict],
) -> _HealingRecordingProvider:
    return _HealingRecordingProvider(
        name=ProviderInstanceName("test"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
        mock_agent_data=persisted_records,
    )


def test_heal_persists_live_agents_missing_from_the_store(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A live agent absent from the persisted store (e.g. bootstrap-created) gets persisted."""
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[])
    live_agent = _make_live_agent(host_id, provider.name)
    host = _HealingStubHost(host_id, fresh_agents=[live_agent], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [live_agent])

    assert provider.persisted_agent_data_calls == [(host_id, dict(live_agent.certified_data))]
    assert provider.removed_agent_ids == []


def test_heal_is_read_only_once_live_set_matches_last_healed(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """After a completed pass, an unchanged live set skips even the persisted-store read."""
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[])
    live_agent = _make_live_agent(host_id, provider.name)
    host = _HealingStubHost(host_id, fresh_agents=[live_agent], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [live_agent])
    reads_after_first_pass = provider.persisted_list_read_count
    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [live_agent])

    assert reads_after_first_pass == 1
    assert provider.persisted_list_read_count == reads_after_first_pass
    assert len(provider.persisted_agent_data_calls) == 1


def test_heal_removes_records_for_agents_that_no_longer_exist(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A persisted record with no matching live agent (post-probe) is deleted."""
    orphan_agent_id = AgentId.generate()
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[{"id": str(orphan_agent_id)}])
    host = _HealingStubHost(host_id, fresh_agents=[], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [])

    assert provider.removed_agent_ids == [(host_id, orphan_agent_id)]
    assert provider.persisted_agent_data_calls == []


def test_heal_warns_about_persisted_record_without_an_id(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An id-less persisted record (corrupt: writers refuse id-less data) is skipped loudly, not removed."""
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[{"name": "no-id-record"}])
    # A live agent missing from the store triggers the reconcile pass; the
    # id-less record itself is invisible to the diff.
    live_agent = _make_live_agent(host_id, provider.name)
    host = _HealingStubHost(host_id, fresh_agents=[live_agent], is_lock_held=False)

    with capture_loguru() as log_output:
        provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [live_agent])

    assert "persisted agent record without an id field" in log_output.getvalue()
    assert provider.removed_agent_ids == []


def test_heal_skips_all_writes_while_host_lock_is_held_and_retries_next_pass(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A held host lock means an in-flight mutation; healing stands down and retries later."""
    orphan_agent_id = AgentId.generate()
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[{"id": str(orphan_agent_id)}])
    host = _HealingStubHost(host_id, fresh_agents=[], is_lock_held=True)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [])
    assert provider.removed_agent_ids == []
    assert provider.persisted_agent_data_calls == []

    # The skipped pass must not be cached as healed: once the lock frees, the
    # next pass re-reads the store and applies the deletion.
    host.is_lock_held_value = False
    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [])
    assert provider.persisted_list_read_count == 2
    assert provider.removed_agent_ids == [(host_id, orphan_agent_id)]


def test_heal_keeps_record_when_agent_appears_in_post_probe_listing(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Deletion is decided against the post-probe listing, so a just-finished create's agent survives."""
    live_agent = _make_live_agent(host_id, ProviderInstanceName("test"))
    provider = _make_healing_provider(
        temp_host_dir, temp_mngr_ctx, persisted_records=[{"id": str(live_agent.agent_id)}]
    )
    # The initial listing missed the agent (raced with its create), but the
    # post-probe re-read sees it -- the record must NOT be deleted.
    host = _HealingStubHost(host_id, fresh_agents=[live_agent], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [])

    assert provider.removed_agent_ids == []


def test_heal_applies_writes_from_the_post_probe_listing_not_the_initial_one(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The pass heals against the post-probe listing, so the cached set matches the store.

    An agent that appears only in the post-probe listing (its create finished
    between the two listings) must be persisted, and a record whose agent was
    in the initial listing but is gone by the post-probe one must be removed --
    otherwise the cached fresh set would claim a consistency the store doesn't
    have, and the next (matching) pass would skip the healing forever.
    """
    raced_create_agent = _make_live_agent(host_id, ProviderInstanceName("test"))
    raced_destroy_agent = _make_live_agent(host_id, ProviderInstanceName("test"))
    # The store holds only the destroyed agent's record; a third orphan record
    # triggers the reconcile pass (the raced agents alone would not, since the
    # initial listing has no diff involving them).
    orphan_agent_id = AgentId.generate()
    provider = _make_healing_provider(
        temp_host_dir,
        temp_mngr_ctx,
        persisted_records=[{"id": str(raced_destroy_agent.agent_id)}, {"id": str(orphan_agent_id)}],
    )
    # Initial listing: the destroyed agent still shows; the created agent does
    # not yet. Post-probe listing: the created agent shows; the destroyed one
    # is gone.
    host = _HealingStubHost(host_id, fresh_agents=[raced_create_agent], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [raced_destroy_agent])

    assert provider.persisted_agent_data_calls == [(host_id, dict(raced_create_agent.certified_data))]
    assert sorted(provider.removed_agent_ids) == sorted(
        [(host_id, raced_destroy_agent.agent_id), (host_id, orphan_agent_id)]
    )
    # The cached set now truly reflects the store: a follow-up pass with the
    # post-probe set as the live listing is a no-op (no store re-read).
    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [raced_create_agent])
    assert provider.persisted_list_read_count == 1


def test_heal_bounds_the_post_probe_listing_with_the_discovery_timeout(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The healing re-read inherits the caller's per-host read bound, so bounded discovery stays bounded."""
    orphan_agent_id = AgentId.generate()
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[{"id": str(orphan_agent_id)}])
    host = _HealingStubHost(host_id, fresh_agents=[], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [], timeout_seconds=7.5)

    assert host.discover_timeouts == [7.5]


def test_heal_is_a_noop_for_providers_without_persisted_agent_data(
    host_id: HostId, provider: MockProviderInstance
) -> None:
    """The default provider (no persistence support) never probes the lock or reads the store."""
    live_agent = _make_live_agent(host_id, provider.name)
    host = _HealingStubHost(host_id, fresh_agents=[live_agent], is_lock_held=False)

    provider.heal_persisted_agent_data(cast(OnlineHostInterface, host), [live_agent])

    assert host.lock_probe_count == 0


def test_discover_agents_on_host_triggers_healing_for_online_hosts(
    host_id: HostId, temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Discovery's per-host agent read heals the persisted store from its live listing.

    Covers the wiring in ``_discover_agents_on_host`` (including its
    ``isinstance(host, OnlineHostInterface)`` gate): if healing silently
    stopped firing during discovery, bootstrap-created agents would never
    reach the persisted store again.
    """
    provider = _make_healing_provider(temp_host_dir, temp_mngr_ctx, persisted_records=[])
    live_agent = _make_live_agent(host_id, provider.name)
    mock_host = _make_mock_online_host(host_id)
    mock_host.discover_agents.return_value = [live_agent]
    provider.mock_hosts = [mock_host]

    host_read = _discover_agents_on_host(provider, host_id)

    assert host_read.agents == (live_agent,)
    assert host_read.ssh_info is None
    assert provider.persisted_agent_data_calls == [(host_id, dict(live_agent.certified_data))]


# Detail-collection dedup tests


def test_get_host_and_agent_details_populates_boot_time_and_uptime_from_one_probe(
    host_id: HostId, provider: MockProviderInstance
) -> None:
    """HostDetails boot time and uptime come from the single read_boot_info probe."""
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.return_value = []
    boot_time = datetime.now(timezone.utc) - timedelta(hours=3)
    online_host.read_boot_info.return_value = HostBootInfo(boot_time=boot_time, uptime_seconds=3 * 60 * 60)
    provider.mock_hosts = [online_host]
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )

    host_details, _agent_details_list = provider.get_host_and_agent_details(host_ref, [])

    assert host_details.boot_time == boot_time
    assert host_details.uptime_seconds == 3 * 60 * 60
    # A single probe answers both -- not one shell-out per value.
    online_host.read_boot_info.assert_called_once()


def test_get_host_and_agent_details_reports_the_host_objects_published_endpoints(
    host_id: HostId, provider: MockProviderInstance
) -> None:
    """HostDetails.published_endpoints is the host's get_published_endpoints answer, not the certified record's,
    so a provider whose host answers from a live source (Imbue Cloud's lease) lists the same endpoints everywhere.
    """
    online_host = _make_mock_online_host(host_id)
    online_host.get_agents.return_value = []
    endpoint = PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="203.0.113.5", host_port=22012)
    online_host.get_published_endpoints.return_value = [endpoint]
    provider.mock_hosts = [online_host]
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )

    host_details, _agent_details_list = provider.get_host_and_agent_details(host_ref, [])

    assert online_host.get_certified_data.return_value.published_endpoints == ()
    assert host_details.published_endpoints == [endpoint]


def test_discover_within_timeouts_adopts_a_young_in_flight_read_instead_of_skipping_it(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A read that a between-poll re-read started moments ago has not outlived the host timeout, so
    the poll waits for it and harvests it as its own listing of the host, starting no second read."""
    provider = _PerHostGatedProvider(
        name=ProviderInstanceName("gated"),
        host_dir=temp_host_dir,
        mngr_ctx=temp_mngr_ctx,
    )
    host = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("young"),
        provider_name=provider.name,
        host_state=HostState.RUNNING,
    )
    agent = _make_agent_ref(host.host_id, AgentId.generate(), provider.name)
    provider.mock_discovered_hosts = [host]
    provider.gated_host_id = host.host_id
    provider.agents_by_host_id = {str(host.host_id): [agent]}
    registry = HostDiscoveryReadRegistry()
    registry.start_read(
        temp_mngr_ctx.concurrency_group,
        host.host_id,
        lambda: provider._read_host_for_bounded_discovery(host, 30.0),
    )
    assert poll_until(lambda: provider.read_count_for_host(host.host_id) >= 1)
    results: list[BoundedProviderDiscoveryResult] = []

    def discover() -> None:
        results.append(
            provider.discover_hosts_and_agents_within_timeouts(
                cg=temp_mngr_ctx.concurrency_group,
                host_discovery_timeout_seconds=30.0,
                agent_discovery_timeout_seconds=30.0,
                registry=registry,
            )
        )

    # The gate is released only once the poll is waiting on the adopted read, so the poll
    # cannot have found the read already finished.
    discover_thread = threading.Thread(target=discover, daemon=True)
    try:
        with capture_loguru(level="DEBUG") as log_output:
            discover_thread.start()
            assert poll_until(lambda: "Adopted the in-flight read" in log_output.getvalue())
            provider.release()
            discover_thread.join(timeout=5.0)
    finally:
        provider.release()
    assert not discover_thread.is_alive()

    (result,) = results
    assert result.unknown_host_ids == ()
    assert result.hosts == (host,)
    assert {a.agent_id for a in result.agents} == {agent.agent_id}
    assert provider.read_count_for_host(host.host_id) == 1
    assert host.host_id not in registry.future_by_host_id
    assert "wedged past" not in log_output.getvalue()


def test_read_host_for_incremental_discovery_reads_the_host_live(
    provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    host_id = HostId.generate()
    agent_ref = _make_agent_ref(host_id, AgentId.generate(), provider.name)
    host = MagicMock(spec=HostInterface)
    host.id = host_id
    host.discover_agents.return_value = [agent_ref]
    provider.mock_hosts = [host]
    host_ref = DiscoveredHost(
        host_id=host_id, host_name=HostName("live"), provider_name=provider.name, host_state=HostState.RUNNING
    )

    first_read = provider.read_host_for_incremental_discovery(host_ref, 30.0)
    second_read = provider.read_host_for_incremental_discovery(host_ref, 30.0)

    assert first_read == BoundedHostRead(host=host_ref, agents=(agent_ref,), ssh_info=None)
    assert second_read == first_read
    # The host stays connected between re-reads: the next one reuses its transport
    # rather than paying a handshake, and only the full poll's read disconnects.
    host.disconnect.assert_not_called()
    assert host.discover_agents.call_count == 2
    assert provider.connection_errors_cleared == []


def test_read_host_for_incremental_discovery_raises_instead_of_answering_from_the_offline_view(
    provider: MockProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """The full poll answers a connection error with the host's offline agents so the host stays
    listed; a re-read must not, or the offline view would be diffed against the last live listing and
    every agent it lacks emitted as destroyed."""
    host_id = HostId.generate()
    broken_host = MagicMock(spec=HostInterface)
    broken_host.id = host_id
    broken_host.discover_agents.side_effect = HostConnectionError("Error reading SSH protocol banner")
    provider.mock_hosts = [broken_host]
    provider.mock_offline_hosts = {str(host_id): _make_offline_host(host_id, provider, temp_mngr_ctx)}
    provider.mock_agent_data = [{"id": str(AgentId.generate()), "name": "persisted-agent", "labels": {}}]
    host_ref = DiscoveredHost(
        host_id=host_id, host_name=HostName("ssh-dead"), provider_name=provider.name, host_state=HostState.RUNNING
    )

    with pytest.raises(HostConnectionError, match="protocol banner"):
        provider.read_host_for_incremental_discovery(host_ref, 30.0)

    broken_host.disconnect.assert_called_once()
    # The cached per-host handle is dropped, as the full poll's fallback does, so the
    # next read dials afresh rather than replaying the wedged connection.
    assert provider.connection_errors_cleared == [host_id]
