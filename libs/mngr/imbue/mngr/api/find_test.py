from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest
from inline_snapshot import snapshot
from pydantic import Field

from imbue.imbue_common.model_update import to_update
from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.api.address_parsers import parse_host_location_address
from imbue.mngr.api.find import AgentMatch
from imbue.mngr.api.find import START_HOST_LOCK_TIMEOUT_SECONDS
from imbue.mngr.api.find import _filter_all_agents
from imbue.mngr.api.find import _find_agents_by_identifiers_or_state
from imbue.mngr.api.find import _post_filter_matches_by_addresses
from imbue.mngr.api.find import build_ready_signal_removal_command
from imbue.mngr.api.find import determine_resolved_path
from imbue.mngr.api.find import ensure_agent_started
from imbue.mngr.api.find import filter_all_hosts
from imbue.mngr.api.find import filter_one_agent
from imbue.mngr.api.find import filter_one_host
from imbue.mngr.api.find import get_host_from_list_by_id
from imbue.mngr.api.find import get_unique_host_from_list_by_name
from imbue.mngr.api.find import group_agents_by_host
from imbue.mngr.api.find import order_agent_matches_as_named
from imbue.mngr.api.find import revive_done_agent
from imbue.mngr.api.find import start_agent_for_delivery
from imbue.mngr.api.find import start_agents_locked
from imbue.mngr.api.find import start_agents_locked_for_readiness_wait
from imbue.mngr.api.testing import LockRecordingHost
from imbue.mngr.api.testing import MarkerReadyCommandAgent
from imbue.mngr.api.testing import READY_MARKER_NAME
from imbue.mngr.cli.exit_codes import EXIT_CODE_ERROR
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import EXIT_CODE_TARGET_NOT_FOUND
from imbue.mngr.errors import LockNotHeldError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.background_tasks import CREATE_LOCK_GENERATION_FILE_NAME
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import HOST_LOCK_GENERATION_FILENAME
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.host import _START_AGENT_LAUNCH_TIMEOUT_SECONDS
from imbue.mngr.hosts.outer_host import SSH_TRANSIENT_RETRY_BACKOFFS_SECONDS
from imbue.mngr.hosts.outer_host import SSH_TRANSIENT_RETRY_MAX_ATTEMPTS
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import HostLifecycleSnapshot
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostLocationAddress
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostNameOrId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import allow_warnings
from imbue.mngr.utils.testing import make_local_host_of_class


def test_parse_host_location_address_with_agent_only() -> None:
    parsed = parse_host_location_address("my-agent")

    assert parsed == HostLocationAddress(agent=AgentName("my-agent"))


def test_parse_host_location_address_with_agent_and_host() -> None:
    parsed = parse_host_location_address("my-agent@my-host")

    assert parsed == HostLocationAddress(
        agent=AgentName("my-agent"),
        host=HostAddress(host=HostName("my-host")),
    )


def test_parse_host_location_address_with_agent_host_and_provider() -> None:
    parsed = parse_host_location_address("my-agent@my-host.modal")

    assert parsed == HostLocationAddress(
        agent=AgentName("my-agent"),
        host=HostAddress(host=HostName("my-host"), provider=ProviderInstanceName("modal")),
    )


def test_parse_host_location_address_with_agent_host_and_path() -> None:
    parsed = parse_host_location_address("my-agent@my-host:/path/to/dir")

    assert parsed == HostLocationAddress(
        agent=AgentName("my-agent"),
        host=HostAddress(host=HostName("my-host")),
        path=Path("/path/to/dir"),
    )


def test_parse_host_location_address_with_host_and_path() -> None:
    parsed = parse_host_location_address("@my-host:/path/to/dir")

    assert parsed == HostLocationAddress(
        host=HostAddress(host=HostName("my-host")),
        path=Path("/path/to/dir"),
    )


def test_parse_host_location_address_with_absolute_path() -> None:
    parsed = parse_host_location_address("/path/to/dir")

    assert parsed == HostLocationAddress(path=Path("/path/to/dir"))


def test_parse_host_location_address_with_relative_path() -> None:
    parsed = parse_host_location_address("./path/to/dir")

    assert parsed == HostLocationAddress(path=Path("./path/to/dir"))


def test_parse_host_location_address_with_home_path() -> None:
    parsed = parse_host_location_address("~/path/to/dir")

    assert parsed == HostLocationAddress(path=Path("~/path/to/dir"))


def test_parse_host_location_address_with_parent_path() -> None:
    parsed = parse_host_location_address("../path/to/dir")

    assert parsed == HostLocationAddress(path=Path("../path/to/dir"))


def test_parse_host_location_address_bare_name_is_agent_not_path() -> None:
    """A bare name like 'foo' refers to agent 'foo', not directory 'foo'."""
    parsed = parse_host_location_address("foo")

    assert parsed == HostLocationAddress(agent=AgentName("foo"))


def test_parse_host_location_address_colon_prefix_is_local_path() -> None:
    """:dirname is how to specify a relative local directory."""
    parsed = parse_host_location_address(":my-dir")

    assert parsed == HostLocationAddress(path=Path("my-dir"))


def test_filter_one_host_by_id() -> None:
    host_id = HostId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("local"),
    )

    result = filter_one_host(
        address=HostAddress(host=host_id),
        all_hosts=[host_ref],
    )

    assert result == host_ref


def test_filter_one_host_by_name() -> None:
    host_ref = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("local"),
    )

    result = filter_one_host(
        address=HostAddress(host=HostName("test-host")),
        all_hosts=[host_ref],
    )

    assert result == host_ref


def test_filter_one_host_raises_when_not_found() -> None:
    with pytest.raises(UserInputError, match="Could not find host with ID or name: nonexistent"):
        filter_one_host(
            address=HostAddress(host=HostName("nonexistent")),
            all_hosts=[],
        )


@pytest.mark.parametrize(
    ("host", "expected_exit_code"),
    [
        (HostName("nonexistent"), EXIT_CODE_ERROR),
        (HostId("host-fa29307a16734899aa77b0f0563c8c99"), EXIT_CODE_TARGET_NOT_FOUND),
    ],
    ids=["host_name", "host_id"],
)
def test_filter_one_host_reserves_the_gone_target_code_for_ids(host: HostNameOrId, expected_exit_code: int) -> None:
    """The host-target lookup makes the same id-vs-name split the agent one does.

    Host-addressed commands (`mngr event @HOST`, mngr file / limit / snapshot / wait) resolve
    here rather than through find_one_agent, so an exit code carried only by the agent path
    would mean the answer to "does this host exist" depends on which command was run.
    """
    with pytest.raises(MngrError) as exc_info:
        filter_one_host(address=HostAddress(host=host), all_hosts=[])

    assert exc_info.value.exit_code == expected_exit_code


_LIVE_AGENT_ELSEWHERE = AgentMatch(
    agent_id=AgentId("agent-fa29307a16734899aa77b0f0563c8c99"),
    agent_name=AgentName("some-machine"),
    host_id=HostId("host-11111111111111111111111111111111"),
    host_name=HostName("its-real-host"),
    provider_name=ProviderInstanceName("local"),
)


@pytest.mark.parametrize(
    ("host", "expected_exit_code"),
    [
        (HostName("some-other-host"), EXIT_CODE_ERROR),
        (HostId("host-22222222222222222222222222222222"), EXIT_CODE_TARGET_NOT_FOUND),
    ],
    ids=["host_name", "host_id"],
)
def test_the_host_qualified_bulk_lookup_reserves_the_gone_target_code_for_id_only_addresses(
    host: HostNameOrId, expected_exit_code: int
) -> None:
    """An agent id that is alive elsewhere plus a mistyped host *name* is not a gone target.

    `mngr stop <agent>@<host>` fails here rather than in the miss paths the other
    tests drive: the agent identifier already matched discovery, and it is the host
    constraint that rejects it. So the gone-target code has to depend on the host
    component too -- otherwise a typo'd host name reports an agent that is demonstrably
    running as permanently gone.
    """
    address = AgentAddress(agent=_LIVE_AGENT_ELSEWHERE.agent_id, host=HostAddress(host=host))

    with pytest.raises(MngrError) as exc_info:
        _post_filter_matches_by_addresses([address], [_LIVE_AGENT_ELSEWHERE])

    assert exc_info.value.exit_code == expected_exit_code


def test_filter_one_host_disambiguates_with_host_provider_form() -> None:
    """filter_one_host should pick the right host when 'host.provider' is given."""
    host_modal = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("m1"),
        provider_name=ProviderInstanceName("modal"),
    )
    host_docker = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("m1"),
        provider_name=ProviderInstanceName("docker"),
    )

    result = filter_one_host(
        address=HostAddress(host=HostName("m1"), provider=ProviderInstanceName("modal")),
        all_hosts=[host_modal, host_docker],
    )

    assert result == host_modal


def test_filter_one_host_raises_when_multiple_hosts_with_same_name() -> None:
    host_ref1 = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("local"),
    )
    host_ref2 = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("docker"),
    )

    with pytest.raises(UserInputError, match="Multiple hosts found with name: test-host"):
        filter_one_host(
            address=HostAddress(host=HostName("test-host")),
            all_hosts=[host_ref1, host_ref2],
        )


def test_filter_one_agent_by_id() -> None:
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("local"),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )

    result = filter_one_agent(
        agent=agent_id,
        resolved_host=None,
        agents_by_host={host_ref: [agent_ref]},
    )

    assert result == (host_ref, agent_ref)


def test_filter_one_agent_by_name() -> None:
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test-host"),
        provider_name=ProviderInstanceName("local"),
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )

    result = filter_one_agent(
        agent=AgentName("test-agent"),
        resolved_host=None,
        agents_by_host={host_ref: [agent_ref]},
    )

    assert result == (host_ref, agent_ref)


def test_filter_one_agent_with_resolved_host_filters_by_host() -> None:
    host_id1 = HostId.generate()
    host_id2 = HostId.generate()
    agent_id1 = AgentId.generate()
    agent_id2 = AgentId.generate()

    host_ref1 = DiscoveredHost(
        host_id=host_id1,
        host_name=HostName("host1"),
        provider_name=ProviderInstanceName("local"),
    )
    host_ref2 = DiscoveredHost(
        host_id=host_id2,
        host_name=HostName("host2"),
        provider_name=ProviderInstanceName("local"),
    )

    agent_ref1 = DiscoveredAgent(
        host_id=host_id1,
        agent_id=agent_id1,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )
    agent_ref2 = DiscoveredAgent(
        host_id=host_id2,
        agent_id=agent_id2,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )

    result = filter_one_agent(
        agent=AgentName("test-agent"),
        resolved_host=host_ref1,
        agents_by_host={
            host_ref1: [agent_ref1],
            host_ref2: [agent_ref2],
        },
    )

    assert result == (host_ref1, agent_ref1)


def test_filter_one_agent_raises_when_not_found() -> None:
    with pytest.raises(UserInputError, match="Could not find agent with ID or name: nonexistent"):
        filter_one_agent(
            agent=AgentName("nonexistent"),
            resolved_host=None,
            agents_by_host={},
        )


def test_filter_one_agent_raises_agent_not_found_for_unknown_id() -> None:
    """An unknown AgentId raises AgentNotFoundError (not UserInputError).

    The distinction lets callers detect "the specific agent you named no
    longer exists" separately from "your search term didn't match anything".
    """
    with pytest.raises(AgentNotFoundError):
        filter_one_agent(
            agent=AgentId.generate(),
            resolved_host=None,
            agents_by_host={},
        )


def test_filter_one_agent_raises_when_multiple_agents_match() -> None:
    host_id1 = HostId.generate()
    host_id2 = HostId.generate()
    agent_id1 = AgentId.generate()
    agent_id2 = AgentId.generate()

    host_ref1 = DiscoveredHost(
        host_id=host_id1,
        host_name=HostName("host1"),
        provider_name=ProviderInstanceName("local"),
    )
    host_ref2 = DiscoveredHost(
        host_id=host_id2,
        host_name=HostName("host2"),
        provider_name=ProviderInstanceName("local"),
    )

    agent_ref1 = DiscoveredAgent(
        host_id=host_id1,
        agent_id=agent_id1,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )
    agent_ref2 = DiscoveredAgent(
        host_id=host_id2,
        agent_id=agent_id2,
        agent_name=AgentName("test-agent"),
        provider_name=ProviderInstanceName("local"),
    )

    with pytest.raises(UserInputError, match="Multiple agents found with name 'test-agent'"):
        filter_one_agent(
            agent=AgentName("test-agent"),
            resolved_host=None,
            agents_by_host={
                host_ref1: [agent_ref1],
                host_ref2: [agent_ref2],
            },
        )


def test_parse_host_location_address_with_colons_in_path() -> None:
    parsed = parse_host_location_address("@my-host:/path/with:colons:in:it.txt")

    assert parsed == HostLocationAddress(
        host=HostAddress(host=HostName("my-host")),
        path=Path("/path/with:colons:in:it.txt"),
    )


def test_parse_host_location_address_with_agent_host_and_colons_in_path() -> None:
    parsed = parse_host_location_address("agent@host:/weird:path:file.txt")

    assert parsed == HostLocationAddress(
        agent=AgentName("agent"),
        host=HostAddress(host=HostName("host")),
        path=Path("/weird:path:file.txt"),
    )


def test_parse_host_location_address_with_empty_path_after_colon() -> None:
    parsed = parse_host_location_address("@my-host:")

    assert parsed == HostLocationAddress(host=HostAddress(host=HostName("my-host")))


def test_parse_host_location_address_with_agent_and_path() -> None:
    parsed = parse_host_location_address("my-agent:http://example.com/path")

    assert parsed == HostLocationAddress(agent=AgentName("my-agent"), path=Path("http://example.com/path"))


def test_parse_host_location_address_with_agent_host_provider() -> None:
    parsed = parse_host_location_address("my-agent@my-host.docker")

    assert parsed == HostLocationAddress(
        agent=AgentName("my-agent"),
        host=HostAddress(host=HostName("my-host"), provider=ProviderInstanceName("docker")),
    )


def test_parse_host_location_address_with_agent_host_provider_and_path() -> None:
    parsed = parse_host_location_address("my-agent@my-host.modal:/path/to/dir")

    assert parsed == HostLocationAddress(
        agent=AgentName("my-agent"),
        host=HostAddress(host=HostName("my-host"), provider=ProviderInstanceName("modal")),
        path=Path("/path/to/dir"),
    )


def test_parse_host_location_address_with_host_provider_and_path() -> None:
    parsed = parse_host_location_address("@my-host.docker:/path/to/dir")

    assert parsed == HostLocationAddress(
        host=HostAddress(host=HostName("my-host"), provider=ProviderInstanceName("docker")),
        path=Path("/path/to/dir"),
    )


def test_parse_host_location_address_with_agent_colon_path() -> None:
    """Agent name followed by colon and path (no host)."""
    parsed = parse_host_location_address("C:/Windows/path")

    assert parsed == HostLocationAddress(agent=AgentName("C"), path=Path("/Windows/path"))


def test_parse_host_location_address_rejects_multi_dot_host() -> None:
    """parse_host_location_address should reject HOST.PROVIDER strings with more than one dot."""
    with pytest.raises(UserInputError, match="contains more than one dot"):
        parse_host_location_address("@a.b.c:/path")


def test_get_host_from_list_by_id_returns_matching_host() -> None:
    """get_host_from_list_by_id should return matching host."""
    host_id = HostId.generate()
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("test"),
        provider_name=ProviderInstanceName("local"),
    )
    result = get_host_from_list_by_id(host_id, [host_ref])
    assert result == host_ref


def test_get_host_from_list_by_id_returns_none_when_not_found() -> None:
    """get_host_from_list_by_id should return None when not found."""
    result = get_host_from_list_by_id(HostId.generate(), [])
    assert result is None


def test_get_unique_host_from_list_by_name_returns_matching_host() -> None:
    """get_unique_host_from_list_by_name should return matching host."""
    host_name = HostName("test-host")
    host_ref = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=host_name,
        provider_name=ProviderInstanceName("local"),
    )
    result = get_unique_host_from_list_by_name(host_name, [host_ref])
    assert result == host_ref


def test_get_unique_host_from_list_by_name_returns_none_when_empty() -> None:
    """get_unique_host_from_list_by_name should return None for empty list."""
    result = get_unique_host_from_list_by_name(HostName("test"), [])
    assert result is None


def test_determine_resolved_path_uses_parsed_path_when_available() -> None:
    """determine_resolved_path should prefer parsed_path when available."""
    result = determine_resolved_path(
        parsed_path=Path("/explicit/path"),
        resolved_agent=None,
        agent_work_dir_if_available=None,
    )
    assert result == Path("/explicit/path")


def test_determine_resolved_path_uses_agent_work_dir_when_no_parsed_path() -> None:
    """determine_resolved_path should use agent work dir when no parsed path."""
    agent_ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
    )
    result = determine_resolved_path(
        parsed_path=None,
        resolved_agent=agent_ref,
        agent_work_dir_if_available=Path("/agent/work/dir"),
    )
    assert result == Path("/agent/work/dir")


def test_determine_resolved_path_keeps_absolute_parsed_path_over_agent_work_dir() -> None:
    """An absolute parsed path is honored verbatim even when an agent work dir is available."""
    agent_ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
    )
    result = determine_resolved_path(
        parsed_path=Path("/explicit/path"),
        resolved_agent=agent_ref,
        agent_work_dir_if_available=Path("/agent/work/dir"),
    )
    assert result == Path("/explicit/path")


def test_determine_resolved_path_joins_relative_parsed_path_onto_agent_work_dir() -> None:
    """A relative parsed path next to an agent resolves against that agent's work dir."""
    agent_ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
    )
    result = determine_resolved_path(
        parsed_path=Path("runtime/reports"),
        resolved_agent=agent_ref,
        agent_work_dir_if_available=Path("/agent/work/dir"),
    )
    assert result == Path("/agent/work/dir/runtime/reports")


def test_determine_resolved_path_keeps_relative_parsed_path_without_agent() -> None:
    """A relative parsed path with no agent is returned verbatim (resolved by the caller's cwd)."""
    result = determine_resolved_path(
        parsed_path=Path("runtime/reports"),
        resolved_agent=None,
        agent_work_dir_if_available=None,
    )
    assert result == Path("runtime/reports")


def test_determine_resolved_path_raises_when_agent_but_no_work_dir() -> None:
    """determine_resolved_path should raise when agent specified but work dir not found."""
    agent_ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
    )
    with pytest.raises(UserInputError, match="Could not find agent"):
        determine_resolved_path(
            parsed_path=None,
            resolved_agent=agent_ref,
            agent_work_dir_if_available=None,
        )


def test_determine_resolved_path_raises_when_no_path_and_no_agent() -> None:
    """determine_resolved_path should raise when neither path nor agent specified."""
    with pytest.raises(UserInputError, match="Must specify a path"):
        determine_resolved_path(
            parsed_path=None,
            resolved_agent=None,
            agent_work_dir_if_available=None,
        )


def test_parse_host_location_address_with_empty_prefix_before_colon() -> None:
    """parse_host_location_address should handle :path format (empty prefix before colon)."""
    parsed = parse_host_location_address(":/path/to/dir")
    assert parsed == HostLocationAddress(path=Path("/path/to/dir"))


def test_agent_match_construction() -> None:
    """AgentMatch should be constructable with required fields."""
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    match = AgentMatch(
        agent_id=agent_id,
        agent_name=AgentName("my-agent"),
        host_id=host_id,
        host_name=HostName("my-host"),
        provider_name=ProviderInstanceName("local"),
    )
    assert match.agent_id == agent_id
    assert match.agent_name == AgentName("my-agent")
    assert match.host_id == host_id
    assert match.host_name == HostName("my-host")
    assert match.provider_name == ProviderInstanceName("local")


def test_group_agents_by_host_empty_list() -> None:
    """group_agents_by_host should return empty dict for empty input."""
    result = group_agents_by_host([])
    assert result == {}


def test_group_agents_by_host_single_host() -> None:
    """group_agents_by_host should group agents on the same host."""
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("local")
    match1 = AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-1"),
        host_id=host_id,
        host_name=HostName("host"),
        provider_name=provider_name,
    )
    match2 = AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-2"),
        host_id=host_id,
        host_name=HostName("host"),
        provider_name=provider_name,
    )

    result = group_agents_by_host([match1, match2])
    key = f"{host_id}:{provider_name}"
    assert key in result
    assert len(result[key]) == 2
    assert result[key][0] == match1
    assert result[key][1] == match2


def test_group_agents_by_host_multiple_hosts() -> None:
    """group_agents_by_host should separate agents from different hosts."""
    host_id_1 = HostId.generate()
    host_id_2 = HostId.generate()
    provider_name = ProviderInstanceName("local")

    match1 = AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-1"),
        host_id=host_id_1,
        host_name=HostName("host-1"),
        provider_name=provider_name,
    )
    match2 = AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent-2"),
        host_id=host_id_2,
        host_name=HostName("host-2"),
        provider_name=provider_name,
    )

    result = group_agents_by_host([match1, match2])
    assert len(result) == 2

    key1 = f"{host_id_1}:{provider_name}"
    key2 = f"{host_id_2}:{provider_name}"
    assert key1 in result
    assert key2 in result
    assert result[key1] == [match1]
    assert result[key2] == [match2]


def test_group_agents_by_host_key_format() -> None:
    """group_agents_by_host should use '{host_id}:{provider_name}' as key format."""
    host_id = HostId.generate()
    provider_name = ProviderInstanceName("docker")
    match = AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName("agent"),
        host_id=host_id,
        host_name=HostName("host"),
        provider_name=provider_name,
    )

    result = group_agents_by_host([match])
    expected_key = f"{host_id}:docker"
    assert expected_key in result


def _local_match(agent_name: str, host_name: str) -> AgentMatch:
    return AgentMatch(
        agent_id=AgentId.generate(),
        agent_name=AgentName(agent_name),
        host_id=HostId.generate(),
        host_name=HostName(host_name),
        provider_name=ProviderInstanceName("local"),
    )


def test_order_agent_matches_as_named_follows_the_addresses_not_the_discovery_order() -> None:
    first, second, third = (_local_match(name, "host") for name in ("first", "second", "third"))
    addresses = [AgentAddress(agent=AgentName(name)) for name in ("third", "first", "second")]

    assert order_agent_matches_as_named(addresses, [first, second, third]) == [third, first, second]


def test_order_agent_matches_as_named_places_an_agent_named_twice_at_its_first_mention() -> None:
    first, second = (_local_match(name, "host") for name in ("first", "second"))
    addresses = [
        AgentAddress(agent=second.agent_id),
        AgentAddress(agent=AgentName("first")),
        AgentAddress(agent=AgentName("second")),
    ]

    assert order_agent_matches_as_named(addresses, [first, second]) == [second, first]


def test_order_agent_matches_as_named_tells_same_named_agents_apart_by_host() -> None:
    on_host_a, on_host_b, other = (
        _local_match("shared", "host-a"),
        _local_match("shared", "host-b"),
        _local_match("other", "host-a"),
    )
    addresses = [
        AgentAddress(agent=AgentName("shared"), host=HostAddress(host=HostName("host-b"))),
        AgentAddress(agent=AgentName("other")),
        AgentAddress(agent=AgentName("shared"), host=HostAddress(host=HostName("host-a"))),
    ]

    assert order_agent_matches_as_named(addresses, [on_host_a, other, on_host_b]) == [on_host_b, other, on_host_a]


def test_order_agent_matches_as_named_keeps_the_given_order_among_matches_of_one_address() -> None:
    on_host_a, on_host_b, other = (
        _local_match("shared", "host-a"),
        _local_match("shared", "host-b"),
        _local_match("other", "host-a"),
    )
    addresses = [AgentAddress(agent=AgentName("shared")), AgentAddress(agent=AgentName("other"))]

    assert order_agent_matches_as_named(addresses, [other, on_host_b, on_host_a]) == [on_host_b, on_host_a, other]


def test__find_agents_by_identifiers_or_state_no_agents_returns_empty(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_find_agents_by_identifiers_or_state should return empty list when no agents exist and filter_all is True."""
    result = _find_agents_by_identifiers_or_state(
        agent_identifiers=[],
        filter_all=True,
        target_state=None,
        mngr_ctx=temp_mngr_ctx,
    )
    assert result == []


def test__find_agents_by_identifiers_or_state_no_identifiers_and_not_all(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_find_agents_by_identifiers_or_state should return empty list when no identifiers and filter_all is False."""
    result = _find_agents_by_identifiers_or_state(
        agent_identifiers=[],
        filter_all=False,
        target_state=None,
        mngr_ctx=temp_mngr_ctx,
    )
    assert result == []


def test__find_agents_by_identifiers_or_state_raises_on_unknown_identifier(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_find_agents_by_identifiers_or_state should raise AgentNotFoundError for unrecognized identifiers."""
    # The not-found path logs a discovery-summary warning by design.
    with allow_warnings(match="Agent lookup failed"), pytest.raises(AgentNotFoundError, match="No agent"):
        _find_agents_by_identifiers_or_state(
            agent_identifiers=[AgentName("nonexistent-agent-xyz")],
            filter_all=False,
            target_state=None,
            mngr_ctx=temp_mngr_ctx,
        )


@pytest.mark.tmux
def test__find_agents_by_identifiers_or_state_finds_by_name(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """_find_agents_by_identifiers_or_state should find an agent by its name."""
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("find-by-name-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847310"),
        ),
    )

    results = _find_agents_by_identifiers_or_state(
        agent_identifiers=[AgentName("find-by-name-test")],
        filter_all=False,
        target_state=None,
        mngr_ctx=temp_mngr_ctx,
    )

    local_host.destroy_agent(agent)

    assert len(results) == 1
    assert results[0].agent_name == AgentName("find-by-name-test")


@pytest.mark.tmux
def test__find_agents_by_identifiers_or_state_finds_by_id(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """_find_agents_by_identifiers_or_state should find an agent by its ID."""
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("find-by-id-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847311"),
        ),
    )

    results = _find_agents_by_identifiers_or_state(
        agent_identifiers=[agent.id],
        filter_all=False,
        target_state=None,
        mngr_ctx=temp_mngr_ctx,
    )

    local_host.destroy_agent(agent)

    assert len(results) == 1
    assert results[0].agent_id == agent.id


@pytest.mark.tmux
def test__find_agents_by_identifiers_or_state_filter_all_returns_all(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """_find_agents_by_identifiers_or_state with filter_all=True, target_state=None returns all agents."""
    agent1 = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("find-all-1"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847312"),
        ),
    )
    agent2 = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("find-all-2"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847313"),
        ),
    )

    results = _find_agents_by_identifiers_or_state(
        agent_identifiers=[],
        filter_all=True,
        target_state=None,
        mngr_ctx=temp_mngr_ctx,
    )

    local_host.destroy_agent(agent1)
    local_host.destroy_agent(agent2)

    found_names = {str(r.agent_name) for r in results}
    assert "find-all-1" in found_names
    assert "find-all-2" in found_names


@pytest.mark.tmux
def test__find_agents_by_identifiers_or_state_filter_by_stopped_state(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_host: Host,
) -> None:
    """_find_agents_by_identifiers_or_state with target_state=STOPPED should only return stopped agents."""
    # Create an agent but don't start it (so it's stopped)
    agent = local_host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("find-stopped-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847314"),
        ),
    )

    results = _find_agents_by_identifiers_or_state(
        agent_identifiers=[],
        filter_all=True,
        target_state=AgentLifecycleState.STOPPED,
        mngr_ctx=temp_mngr_ctx,
    )

    local_host.destroy_agent(agent)

    found_names = {str(r.agent_name) for r in results}
    assert "find-stopped-test" in found_names


def test_filter_all_hosts_by_name() -> None:
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("my-host"), provider_name=ProviderInstanceName("local")
    )
    result = filter_all_hosts(HostAddress(host=HostName("my-host")), [host])
    assert result == [host]


def test_filter_all_hosts_by_id() -> None:
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("my-host"), provider_name=ProviderInstanceName("local")
    )
    result = filter_all_hosts(HostAddress(host=host.host_id), [host])
    assert result == [host]


def test_filter_all_hosts_no_match() -> None:
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("other"), provider_name=ProviderInstanceName("local")
    )
    assert filter_all_hosts(HostAddress(host=HostName("nonexistent")), [host]) == []


def test_filter_all_hosts_multiple() -> None:
    host1 = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("shared"), provider_name=ProviderInstanceName("local")
    )
    host2 = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("shared"), provider_name=ProviderInstanceName("local")
    )
    result = filter_all_hosts(HostAddress(host=HostName("shared")), [host1, host2])
    assert len(result) == 2


def test_filter_all_hosts_by_host_provider_form() -> None:
    """filter_all_hosts should match the 'host.provider' form."""
    host_modal = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("m1"), provider_name=ProviderInstanceName("modal")
    )
    host_docker = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("m1"), provider_name=ProviderInstanceName("docker")
    )
    result = filter_all_hosts(
        HostAddress(host=HostName("m1"), provider=ProviderInstanceName("modal")),
        [host_modal, host_docker],
    )
    assert result == [host_modal]


def test_filter_all_hosts_host_provider_form_no_match() -> None:
    """If the provider suffix does not match any host, return no matches."""
    host = DiscoveredHost(
        host_id=HostId.generate(), host_name=HostName("m1"), provider_name=ProviderInstanceName("modal")
    )
    assert (
        filter_all_hosts(
            HostAddress(host=HostName("m1"), provider=ProviderInstanceName("docker")),
            [host],
        )
        == []
    )


def test__filter_all_agents_by_name() -> None:
    host_id = HostId.generate()
    host = DiscoveredHost(host_id=host_id, host_name=HostName("h"), provider_name=ProviderInstanceName("local"))
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("my-agent"),
        provider_name=ProviderInstanceName("local"),
    )
    result = _filter_all_agents(AgentName("my-agent"), {host: [agent]})
    assert len(result) == 1
    assert result[0] == (host, agent)


def test__filter_all_agents_by_id() -> None:
    host_id = HostId.generate()
    host = DiscoveredHost(host_id=host_id, host_name=HostName("h"), provider_name=ProviderInstanceName("local"))
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("a"),
        provider_name=ProviderInstanceName("local"),
    )
    result = _filter_all_agents(agent.agent_id, {host: [agent]})
    assert len(result) == 1


def test__filter_all_agents_no_match() -> None:
    host_id = HostId.generate()
    host = DiscoveredHost(host_id=host_id, host_name=HostName("h"), provider_name=ProviderInstanceName("local"))
    agent = DiscoveredAgent(
        host_id=host_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("other"),
        provider_name=ProviderInstanceName("local"),
    )
    assert _filter_all_agents(AgentName("nonexistent"), {host: [agent]}) == []


def test__filter_all_agents_multiple() -> None:
    host1_id = HostId.generate()
    host2_id = HostId.generate()
    host1 = DiscoveredHost(host_id=host1_id, host_name=HostName("h1"), provider_name=ProviderInstanceName("local"))
    host2 = DiscoveredHost(host_id=host2_id, host_name=HostName("h2"), provider_name=ProviderInstanceName("local"))
    agent1 = DiscoveredAgent(
        host_id=host1_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared"),
        provider_name=ProviderInstanceName("local"),
    )
    agent2 = DiscoveredAgent(
        host_id=host2_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared"),
        provider_name=ProviderInstanceName("local"),
    )
    result = _filter_all_agents(AgentName("shared"), {host1: [agent1], host2: [agent2]})
    assert len(result) == 2


def test__filter_all_agents_filtered_by_host() -> None:
    host1_id = HostId.generate()
    host2_id = HostId.generate()
    host1 = DiscoveredHost(host_id=host1_id, host_name=HostName("h1"), provider_name=ProviderInstanceName("local"))
    host2 = DiscoveredHost(host_id=host2_id, host_name=HostName("h2"), provider_name=ProviderInstanceName("local"))
    agent1 = DiscoveredAgent(
        host_id=host1_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared"),
        provider_name=ProviderInstanceName("local"),
    )
    agent2 = DiscoveredAgent(
        host_id=host2_id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("shared"),
        provider_name=ProviderInstanceName("local"),
    )
    result = _filter_all_agents(AgentName("shared"), {host1: [agent1], host2: [agent2]}, resolved_host=host1)
    assert len(result) == 1
    assert result[0] == (host1, agent1)


class _TimeoutCapturingAgent(BaseAgent[AgentTypeConfig]):
    """Test agent that records the timeout passed to wait_for_ready_signal."""

    captured_timeouts: list[float | None] = Field(default_factory=list)

    def wait_for_ready_signal(
        self,
        is_readiness_awaited: bool,
        start_action: Callable[[], None],
        timeout: float | None = None,
    ) -> None:
        self.captured_timeouts.append(timeout)


@pytest.mark.tmux
def test_ensure_agent_started_uses_per_agent_ready_timeout(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """ensure_agent_started must use the agent's configured ready_timeout_seconds."""
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data={"ready_timeout_seconds": 42.0},
        agent_class=_TimeoutCapturingAgent,
    )
    assert isinstance(agent, _TimeoutCapturingAgent)
    assert agent.get_lifecycle_state() == AgentLifecycleState.STOPPED

    ensure_agent_started(agent, agent.host, is_start_desired=True)

    assert agent.captured_timeouts == [42.0]


@pytest.mark.tmux
def test_ensure_agent_started_respects_config_when_data_unset(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """ensure_agent_started must fall back to MngrConfig.agent_ready_timeout when data.json has no override."""
    base_ctx = local_provider.mngr_ctx
    new_config = base_ctx.config.model_copy_update(
        to_update(base_ctx.config.field_ref().agent_ready_timeout, 37.5),
    )
    new_ctx = base_ctx.model_copy_update(
        to_update(base_ctx.field_ref().config, new_config),
    )
    local_provider = local_provider.model_copy_update(
        to_update(local_provider.field_ref().mngr_ctx, new_ctx),
    )
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=_TimeoutCapturingAgent,
    )
    assert isinstance(agent, _TimeoutCapturingAgent)
    assert agent.get_lifecycle_state() == AgentLifecycleState.STOPPED

    ensure_agent_started(agent, agent.host, is_start_desired=True)

    assert agent.captured_timeouts == [37.5]


def _make_lock_recording_host(local_provider: LocalProviderInstance, is_lock_refused: bool) -> LockRecordingHost:
    return make_local_host_of_class(local_provider, LockRecordingHost, is_lock_refused=is_lock_refused)


def test_start_agents_locked_bounds_the_lock_wait_and_names_the_host_on_timeout(
    local_provider: LocalProviderInstance,
) -> None:
    """The start path waits a bounded time for the host lock and, on timeout, says which host and agents.

    Regression guard: the wait used to be unbounded, so a start queued behind a wedged
    holder hung silently forever -- for a boot-time oneshot, leaving the host's agents down for good.
    """
    host = _make_lock_recording_host(local_provider, is_lock_refused=True)
    agent_id = AgentId.generate()

    with pytest.raises(LockNotHeldError) as exc_info:
        start_agents_locked(host, [agent_id], is_restart=False)

    assert host.lock_timeouts == [START_HOST_LOCK_TIMEOUT_SECONDS]
    message = str(exc_info.value)
    assert str(host.id) in message
    assert str(agent_id) in message
    assert f"{START_HOST_LOCK_TIMEOUT_SECONDS:.0f}s" in message
    assert host.is_lock_held_at_start == []


def test_build_ready_signal_removal_command_removes_each_agents_markers_unless_its_session_is_up() -> None:
    command = build_ready_signal_removal_command(
        {
            "mngr-first": (Path("/host/agents/agent-1/session_started"), Path("/host/agents/agent-1/main pid")),
            "mngr-no-markers": (),
            "mngr-second": (Path("/host/agents/agent-2/ready"),),
        }
    )

    assert command == snapshot(
        "{ tmux has-session -t =mngr-first 2>/dev/null || rm -f /host/agents/agent-1/session_started '/host/agents/agent-1/main pid'; } && { tmux has-session -t =mngr-second 2>/dev/null || rm -f /host/agents/agent-2/ready; }"
    )


def test_build_ready_signal_removal_command_is_none_when_no_agent_has_markers() -> None:
    assert build_ready_signal_removal_command({"mngr-first": ()}) is None


def _create_marker_ready_agent(
    local_provider: LocalProviderInstance, temp_work_dir: Path, command: str
) -> tuple[BaseAgent[AgentTypeConfig], Path]:
    """A stopped ``MarkerReadyCommandAgent`` running ``command``, and the path of its readiness marker."""
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=AgentTypeConfig(command=CommandString(command)),
        agent_type=None,
        extra_data=None,
        agent_class=MarkerReadyCommandAgent,
    )
    return agent, get_agent_state_dir_path(local_provider.host_dir, agent.id) / READY_MARKER_NAME


@pytest.mark.tmux
def test_start_for_readiness_wait_removes_a_stopped_agents_marker_and_keeps_a_running_ones(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """A running agent's start no-ops, so its marker is its live one; only the stopped agent's is from a previous launch."""
    running_agent, running_marker = _create_marker_ready_agent(local_provider, temp_work_dir, "sleep 572914")
    stopped_agent, stopped_marker = _create_marker_ready_agent(local_provider, temp_work_dir, "sleep 572915")
    host = running_agent.host
    host.start_agents([running_agent.id])
    running_marker.touch()
    stopped_marker.touch()

    start_agents_locked_for_readiness_wait(host, [running_agent, stopped_agent], is_restart=False)
    is_running_marker_kept = running_marker.exists()
    is_stopped_marker_kept = stopped_marker.exists()
    stopped_agent_state = stopped_agent.get_lifecycle_state()

    host.destroy_agent(running_agent)
    host.destroy_agent(stopped_agent)
    assert is_running_marker_kept
    assert not is_stopped_marker_kept
    assert stopped_agent_state in (AgentLifecycleState.RUNNING, AgentLifecycleState.WAITING)


@pytest.mark.tmux
def test_restart_for_readiness_wait_removes_a_running_agents_marker(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    agent, marker = _create_marker_ready_agent(local_provider, temp_work_dir, "sleep 572916")
    host = agent.host
    host.start_agents([agent.id])
    marker.touch()

    start_agents_locked_for_readiness_wait(host, [agent], is_restart=True)
    is_marker_kept = marker.exists()
    agent_state = agent.get_lifecycle_state()

    host.destroy_agent(agent)
    assert not is_marker_kept
    assert agent_state in (AgentLifecycleState.RUNNING, AgentLifecycleState.WAITING)


def test_start_lock_wait_outlasts_the_launch_bound_ssh_worst_case() -> None:
    """The launch bound's SSH worst case (every transient retry plus backoff) ends before the lock wait does.

    Every start runs under the host lock, so a start queued behind one whose launch is
    wedged waits for that launch's retries to exhaust. Were the lock wait shorter, the
    queued start would fail with a misleading lock-timeout error while the holder was
    still legitimately retrying. Pins the relation between the three inputs (launch
    bound, SSH retry policy, lock wait), which live in three different modules.
    """
    worst_case_seconds = SSH_TRANSIENT_RETRY_MAX_ATTEMPTS * _START_AGENT_LAUNCH_TIMEOUT_SECONDS + sum(
        SSH_TRANSIENT_RETRY_BACKOFFS_SECONDS
    )
    assert worst_case_seconds < START_HOST_LOCK_TIMEOUT_SECONDS


class _StartThroughAgent(BaseAgent[AgentTypeConfig]):
    """Test agent that keeps the base readiness behavior (just run the start action)."""


@pytest.mark.tmux
def test_ensure_agent_started_starts_a_stopped_agent_under_the_host_lock(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Auto-starting a stopped agent (message/connect/exec paths) must take the host lock first.

    Regression guard: this path used to call start_agents unlocked, so two concurrent
    auto-starts of the same agent could both see "no session" and the slower one's
    pre-launch reap would kill the tree the faster one had just launched.
    """
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=_StartThroughAgent,
    )
    assert agent.get_lifecycle_state() == AgentLifecycleState.STOPPED
    host = _make_lock_recording_host(local_provider, is_lock_refused=False)

    ensure_agent_started(agent, host, is_start_desired=True)

    assert host.is_lock_held_at_start == [True]
    assert host.lock_timeouts == [START_HOST_LOCK_TIMEOUT_SECONDS]
    assert host.is_currently_locked is False


class _UnreadableLifecycleHost(LockRecordingHost):
    """Local host whose tmux panes and processes cannot be read, as on a host too loaded to answer."""

    def read_lifecycle_snapshot(self) -> HostLifecycleSnapshot | None:
        return None


@pytest.mark.parametrize(("is_start_desired", "expected_is_lock_held_at_start"), [(True, [True]), (False, [])])
def test_ensure_agent_started_starts_an_agent_whose_state_is_unreadable_only_when_desired(
    is_start_desired: bool,
    expected_is_lock_held_at_start: list[bool],
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """An unreadable state takes the start path when a start is wanted (it no-ops on a live session) and is otherwise left alone."""
    host = make_local_host_of_class(local_provider, _UnreadableLifecycleHost)
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=_StartThroughAgent,
    )
    agent = agent.model_copy_update(to_update(agent.field_ref().host, host))
    assert agent.get_lifecycle_state() == AgentLifecycleState.UNKNOWN

    ensure_agent_started(agent, host, is_start_desired=is_start_desired)

    assert host.is_lock_held_at_start == expected_is_lock_held_at_start


# The host lock generation a create of the test's agent holds.
_CREATE_LOCK_GENERATION: Final[int] = 52817


class _LockHeldByCreateHost(LockRecordingHost):
    """Local host whose lock a create holds at ``_CREATE_LOCK_GENERATION`` until the test's own caller takes it."""

    def read_held_lock_generation(self) -> int | None:
        return _CREATE_LOCK_GENERATION + 1 if self.is_currently_locked else _CREATE_LOCK_GENERATION


def _move_agent_into_a_create(
    agent: BaseAgent[AgentTypeConfig], local_provider: LocalProviderInstance
) -> tuple[_LockHeldByCreateHost, BaseAgent[AgentTypeConfig]]:
    """``agent`` on a host whose lock its create holds, with the create record that create wrote."""
    host = make_local_host_of_class(local_provider, _LockHeldByCreateHost)
    (get_agent_state_dir_path(host.host_dir, agent.id) / CREATE_LOCK_GENERATION_FILE_NAME).write_text(
        f"{_CREATE_LOCK_GENERATION}\n"
    )
    (host.host_dir / HOST_LOCK_GENERATION_FILENAME).write_text(f"{_CREATE_LOCK_GENERATION}\n")
    return host, agent.model_copy_update(to_update(agent.field_ref().host, host))


@pytest.mark.tmux
def test_ensure_agent_started_refuses_a_starting_agent_naming_its_state_when_no_start_is_wanted(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    host, agent = _move_agent_into_a_create(
        create_test_agent(
            local_provider,
            temp_work_dir,
            agent_config=None,
            agent_type=None,
            extra_data=None,
            agent_class=_StartThroughAgent,
        ),
        local_provider,
    )
    assert agent.get_lifecycle_state() == AgentLifecycleState.STARTING

    with pytest.raises(UserInputError, match="is starting and automatic starting is disabled"):
        ensure_agent_started(agent, host, is_start_desired=False)

    assert host.lock_timeouts == []


@pytest.mark.tmux
def test_a_delivery_start_of_a_starting_agent_starts_the_stopped_agent_it_reads_under_the_host_lock(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """A create that ended leaving its agent stopped: the send waits on the lock, then starts the agent, stopping nothing."""
    host, agent = _move_agent_into_a_create(
        create_test_agent(
            local_provider,
            temp_work_dir,
            agent_config=None,
            agent_type=None,
            extra_data=None,
            agent_class=_StartThroughAgent,
        ),
        local_provider,
    )
    assert agent.get_lifecycle_state() == AgentLifecycleState.STARTING

    start_agent_for_delivery(agent, host, AgentLifecycleState.STARTING)

    assert (host.lock_timeouts, host.is_lock_held_at_stop, host.is_lock_held_at_start) == (
        [START_HOST_LOCK_TIMEOUT_SECONDS],
        [],
        [True],
    )


@pytest.mark.tmux
def test_a_delivery_start_of_a_starting_agent_restarts_the_done_agent_it_reads_under_the_host_lock(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """A create whose agent exited by the time the send holds the lock: the agent is torn down and relaunched under it."""
    done_agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=AgentTypeConfig(command=CommandString("sleep 529163")),
        agent_type=None,
        extra_data=None,
        agent_class=_StartThroughAgent,
    )
    _start_agent_then_leave_it_done(done_agent, done_agent.host, local_provider.mngr_ctx)
    host, agent = _move_agent_into_a_create(done_agent, local_provider)
    state_before_delivery = agent.get_lifecycle_state()

    start_agent_for_delivery(agent, host, AgentLifecycleState.STARTING)

    done_agent.host.destroy_agent(done_agent)
    assert state_before_delivery == AgentLifecycleState.STARTING
    assert (host.is_lock_held_at_stop, host.is_lock_held_at_start) == ([True], [True])


def _start_agent_then_leave_it_done(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """Start ``agent``, then end its process with a ctrl-c so its tmux session lingers and it reads DONE."""
    host.start_agents([agent.id])
    wait_for(
        lambda: agent.get_lifecycle_state() in (AgentLifecycleState.RUNNING, AgentLifecycleState.WAITING),
        error_message="Expected the agent to be running before its process is killed",
    )
    window_target = TmuxWindowTarget(
        session_name=mngr_ctx.config.agent_session_name(agent.name),
        window=mngr_ctx.config.tmux.primary_window_name,
    )
    host.execute_idempotent_command(f"tmux send-keys -t {window_target.as_shell_arg()} C-c", timeout_seconds=5.0)
    wait_for(
        lambda: agent.get_lifecycle_state() == AgentLifecycleState.DONE,
        error_message="Expected the agent to read DONE after its process is killed",
    )


class _ReadinessFailingAgent(BaseAgent[AgentTypeConfig]):
    """Test agent whose start readiness wait fails, as codex's does while its daemon is down."""

    def wait_for_ready_signal(
        self,
        is_readiness_awaited: bool,
        start_action: Callable[[], None],
        timeout: float | None = None,
    ) -> None:
        start_action()
        raise AgentStartError(str(self.name), "the agent never became ready")


@pytest.mark.tmux
def test_ensure_agent_started_leaves_a_done_agent_as_it_is_without_awaiting_readiness(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """A DONE agent's start no-ops on its lingering session, so capture/connect/exec go ahead rather than wait for a readiness that cannot come."""
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=AgentTypeConfig(command=CommandString("sleep 638151")),
        agent_type=None,
        extra_data=None,
        agent_class=_ReadinessFailingAgent,
    )
    _start_agent_then_leave_it_done(agent, agent.host, local_provider.mngr_ctx)

    ensure_agent_started(agent, agent.host, is_start_desired=True)
    state_after_start = agent.get_lifecycle_state()

    agent.host.destroy_agent(agent)
    assert state_after_start == AgentLifecycleState.DONE


def _make_same_id_agents_on_two_hosts() -> tuple[AgentId, dict[DiscoveredHost, list[DiscoveredAgent]]]:
    """One shared agent id with an instance on each of two hosts (the migration-overlap setup).

    Returns ``(shared_agent_id, agents_by_host)`` with hosts named "host1" and "host2".
    """
    shared_agent_id = AgentId.generate()
    host_ref1 = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("host1"),
        provider_name=ProviderInstanceName("local"),
    )
    host_ref2 = DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName("host2"),
        provider_name=ProviderInstanceName("docker"),
    )
    agents_by_host = {
        host_ref: [
            DiscoveredAgent(
                host_id=host_ref.host_id,
                agent_id=shared_agent_id,
                agent_name=AgentName("migrating-agent"),
                provider_name=host_ref.provider_name,
            )
        ]
        for host_ref in (host_ref1, host_ref2)
    }
    return shared_agent_id, agents_by_host


def test_filter_one_agent_raises_with_id_disambiguation_when_id_exists_on_multiple_hosts() -> None:
    """A bare agent id matching instances on two hosts must error with ID@HOST guidance.

    Agent ids are unique per host, not globally (the migration-overlap case), so a
    bare id can be ambiguous and the user must pick the instance explicitly.
    """
    shared_agent_id, agents_by_host = _make_same_id_agents_on_two_hosts()

    with pytest.raises(UserInputError, match="exists on multiple hosts") as exc_info:
        filter_one_agent(
            agent=shared_agent_id,
            resolved_host=None,
            agents_by_host=agents_by_host,
        )
    assert "ID@HOST" in str(exc_info.value)
    # Both instances are listed so the user can pick one.
    assert "host1" in str(exc_info.value)
    assert "host2" in str(exc_info.value)


def test_filter_one_agent_by_id_scoped_to_host_resolves_one_instance() -> None:
    """With a resolved host, a duplicated agent id narrows to that host's instance."""
    shared_agent_id, agents_by_host = _make_same_id_agents_on_two_hosts()
    host_ref2 = next(host for host in agents_by_host if host.host_name == HostName("host2"))

    result = filter_one_agent(
        agent=shared_agent_id,
        resolved_host=host_ref2,
        agents_by_host=agents_by_host,
    )

    assert result == (host_ref2, agents_by_host[host_ref2][0])


@pytest.mark.tmux
def test_a_revive_the_agent_no_longer_needs_leaves_the_relaunched_agent_running(
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    local_provider: LocalProviderInstance,
) -> None:
    """A second caller that read DONE before the first caller's revive must not restart the agent again.

    Two sends to a shed agent both read DONE; the first revive relaunches it, and the second must find
    the agent running once it holds the host lock and leave it be, rather than kill the process the
    first revive just started.
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("revive-once-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847272"),
        ),
    )
    _start_agent_then_leave_it_done(agent, host, temp_mngr_ctx)

    revive_done_agent(agent, host)
    wait_for(
        lambda: agent.probe_lifecycle().pid is not None,
        error_message="Expected the first revive to relaunch the agent",
    )
    relaunched_pid = agent.probe_lifecycle().pid

    revive_done_agent(agent, host)
    after_second_revive = agent.probe_lifecycle()

    host.destroy_agent(agent)
    assert after_second_revive.pid == relaunched_pid
