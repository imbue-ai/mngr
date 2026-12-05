"""Unit tests for Host implementation."""

import io
import json
import os
import shlex
import socket
import stat as stat_module
import struct
import subprocess
import tempfile
import threading
from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from typing import IO
from typing import cast
from uuid import uuid4

import pluggy
import pytest
from loguru import logger
from paramiko import Channel
from paramiko import ChannelException
from paramiko import SFTPAttributes
from paramiko import SFTPClient
from paramiko import SFTPError
from paramiko import SSHException
from paramiko.common import cMSG_CHANNEL_REQUEST
from paramiko.message import Message
from paramiko.sftp import CMD_ATTRS
from paramiko.sftp import CMD_CLOSE
from paramiko.sftp import CMD_DATA
from paramiko.sftp import CMD_HANDLE
from paramiko.sftp import CMD_INIT
from paramiko.sftp import CMD_OPEN
from paramiko.sftp import CMD_READ
from paramiko.sftp import CMD_STAT
from paramiko.sftp import CMD_STATUS
from paramiko.sftp import CMD_VERSION
from paramiko.sftp import SFTP_EOF
from paramiko.sftp import SFTP_OK
from pydantic import Field
from pyinfra.api.command import StringCommand
from pyinfra.api.host import Host as PyinfraHost
from pyinfra.connectors.util import CommandOutput

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessTimeoutError
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.profiling import drain_events
from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import EnvVar
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import TmuxConfig
from imbue.mngr.config.data_types import WorkDirExtraPathMode
from imbue.mngr.errors import AgentError
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import CommandTimeoutError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostDataSchemaError
from imbue.mngr.errors import HostError
from imbue.mngr.errors import InvalidActivityTypeError
from imbue.mngr.errors import LockLostError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import NoCommandDefinedError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.host import ONBOARDING_TEXT
from imbue.mngr.hosts.host import ONBOARDING_TEXT_TMUX_USER
from imbue.mngr.hosts.host import _LOCK_ACQUIRED_MARKER
from imbue.mngr.hosts.host import _LOCK_TIMED_OUT_MARKER
from imbue.mngr.hosts.host import _MAX_SAFE_SEND_KEYS_LENGTH
from imbue.mngr.hosts.host import _START_AGENT_LAUNCH_TIMEOUT_SECONDS
from imbue.mngr.hosts.host import _TMUX_SET_TITLES_STRING
from imbue.mngr.hosts.host import _TMUX_STATUS_LEFT_LENGTH
from imbue.mngr.hosts.host import _build_generation_increment_fragment
from imbue.mngr.hosts.host import _build_remote_lock_command
from imbue.mngr.hosts.host import _build_sourced_launch_steps
from imbue.mngr.hosts.host import _build_start_agent_shell_command
from imbue.mngr.hosts.host import _format_env_file
from imbue.mngr.hosts.host import _increment_local_generation_counter
from imbue.mngr.hosts.host import _merge_agent_type_provisioning
from imbue.mngr.hosts.host import _parse_acquired_generation_token
from imbue.mngr.hosts.host import _parse_boot_info_output
from imbue.mngr.hosts.host import build_read_agent_data_files_command
from imbue.mngr.hosts.host import parse_agent_data_files_output
from imbue.mngr.hosts.outer_host import ActiveRemoteLock
from imbue.mngr.hosts.outer_host import EXEC_WRITE_STDIN_CHUNK_BYTES
from imbue.mngr.hosts.outer_host import SSH_CHANNEL_OPEN_TIMEOUT_SECONDS
from imbue.mngr.hosts.outer_host import SSH_KEEPALIVE_INTERVAL_SECONDS
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import CleanupFailureCategory
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import HostBootInfo
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.host import AgentEnvironmentOptions
from imbue.mngr.interfaces.host import AgentLabelOptions
from imbue.mngr.interfaces.host import AgentProvisioningOptions
from imbue.mngr.interfaces.host import AgentTmuxOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import NamedCommand
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TmuxHeight
from imbue.mngr.primitives import TmuxWidth
from imbue.mngr.primitives import TmuxWindowSize
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.command_logging import commands_kept_out_of_logs
from imbue.mngr.utils.progress import ProgressEvent
from imbue.mngr.utils.progress import ProgressEventKind
from imbue.mngr.utils.progress import ProgressEventSinkReporter
from imbue.mngr.utils.testing import HostSubclassT
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import get_cleanup_failures
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import make_command_failing_n_times
from imbue.mngr.utils.testing import make_local_host_of_class
from imbue.mngr.utils.testing import make_mngr_ctx
from imbue.mngr.utils.testing import make_test_agent_details


class _TestableAgent(BaseAgent):
    """Test agent with observable on_destroy behavior."""

    on_destroy_called: bool = False
    on_destroy_should_raise: bool = False

    def on_destroy(self, host: OnlineHostInterface) -> None:
        self.on_destroy_called = True
        if self.on_destroy_should_raise:
            raise AgentError("cleanup failed")


def _create_testable_agent(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
    *,
    on_destroy_should_raise: bool = False,
) -> tuple[_TestableAgent, Host]:
    """Create a _TestableAgent with proper filesystem setup."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent_id = AgentId.generate()
    agent_name = AgentName(f"test-agent-{get_short_random_string()}")

    create_time = datetime.now(timezone.utc)

    # Create agent directory and data.json
    agent_dir = local_provider.host_dir / "agents" / str(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "id": str(agent_id),
        "name": str(agent_name),
        "type": "generic",
        "command": "sleep 1000",
        "work_dir": str(temp_work_dir),
        "create_time": create_time.isoformat(),
    }
    (agent_dir / "data.json").write_text(json.dumps(data))

    agent = _TestableAgent(
        id=agent_id,
        name=agent_name,
        agent_type=AgentTypeName("generic"),
        work_dir=temp_work_dir,
        create_time=create_time,
        host_id=host.id,
        host=host,
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=AgentTypeConfig(command=CommandString("sleep 1000")),
        on_destroy_should_raise=on_destroy_should_raise,
    )
    return agent, host


@pytest.fixture
def host_with_agents_dir(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
) -> tuple[Host, Path]:
    """Create a Host with an agents directory for testing."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    agents_dir = local_provider.host_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    return host, agents_dir


def test_discover_agents_returns_refs_with_certified_data(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents returns refs with certified_data populated."""
    host, agents_dir = host_with_agents_dir

    # Create agent data
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    agent_data = {
        "id": str(agent_id),
        "name": "test-agent",
        "type": "claude",
        "work_dir": "/tmp/work",
    }
    (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert len(refs) == 1
    assert refs[0].agent_id == agent_id
    assert refs[0].agent_name == AgentName("test-agent")
    assert refs[0].host_id == host.id
    assert refs[0].certified_data == agent_data
    assert refs[0].agent_type == "claude"
    assert refs[0].work_dir == Path("/tmp/work")


def test_discover_agents_logs_nothing_at_debug(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """The observer calls discover_agents every few seconds forever, so it must not write the DEBUG file log."""
    host, agents_dir = host_with_agents_dir
    agent_id = AgentId.generate()
    (agents_dir / str(agent_id)).mkdir()
    (agents_dir / str(agent_id) / "data.json").write_text(
        json.dumps({"id": str(agent_id), "name": "test-agent", "type": "claude", "work_dir": "/tmp/work"})
    )

    messages: list[str] = []
    handler_id = logger.add(lambda msg: messages.append(msg.record["message"]), level="DEBUG", format="{message}")
    try:
        refs = host.discover_agents()
    finally:
        logger.remove(handler_id)

    assert len(refs) == 1
    assert messages == []


def test_discover_agents_returns_empty_when_no_agents_dir(
    local_host: Host,
) -> None:
    """Test that discover_agents returns empty list when no agents directory exists."""
    host = local_host
    # Don't create agents directory
    refs = host.discover_agents()

    assert refs == []


def test_discover_agents_skips_missing_data_json(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips agent dirs without data.json."""
    host, agents_dir = host_with_agents_dir

    # Create agent directory without data.json
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    # Don't create data.json

    refs = host.discover_agents()

    assert refs == []


@pytest.mark.allow_warnings(match=r"^Could not load agent reference from")
def test_discover_agents_skips_invalid_json(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips agent dirs with invalid JSON."""
    host, agents_dir = host_with_agents_dir

    # Create agent with invalid JSON
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    (agent_dir / "data.json").write_text("not valid json {{{")

    refs = host.discover_agents()

    assert refs == []


@pytest.mark.allow_warnings(match=r"^Skipping malformed agent record for host")
def test_discover_agents_skips_missing_id(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips records with missing id."""
    host, agents_dir = host_with_agents_dir

    # Create agent data without id
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    agent_data = {"name": "test-agent"}
    (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert refs == []


@pytest.mark.allow_warnings(match=r"^Skipping malformed agent record for host")
def test_discover_agents_skips_missing_name(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips records with missing name."""
    host, agents_dir = host_with_agents_dir

    # Create agent data without name
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    agent_data = {"id": str(agent_id)}
    (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert refs == []


@pytest.mark.allow_warnings(match=r"^Skipping malformed agent record for host")
def test_discover_agents_skips_invalid_id(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips records with invalid id format."""
    host, agents_dir = host_with_agents_dir

    # Create agent data with invalid id
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    agent_data = {"id": "", "name": "test-agent"}
    (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert refs == []


@pytest.mark.allow_warnings(match=r"^Skipping malformed agent record for host")
def test_discover_agents_skips_invalid_name(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips records with invalid name format."""
    host, agents_dir = host_with_agents_dir

    # Create agent data with invalid name
    agent_id = AgentId.generate()
    agent_dir = agents_dir / str(agent_id)
    agent_dir.mkdir()
    agent_data = {"id": str(agent_id), "name": ""}
    (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert refs == []


def test_discover_agents_loads_multiple_agents(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents loads all valid agents."""
    host, agents_dir = host_with_agents_dir

    # Create multiple agents
    agent_ids = [AgentId.generate() for _ in range(3)]
    for i, agent_id in enumerate(agent_ids):
        agent_dir = agents_dir / str(agent_id)
        agent_dir.mkdir()
        agent_data = {"id": str(agent_id), "name": f"agent-{i}"}
        (agent_dir / "data.json").write_text(json.dumps(agent_data))

    refs = host.discover_agents()

    assert len(refs) == 3
    ref_ids = {ref.agent_id for ref in refs}
    assert ref_ids == set(agent_ids)


@pytest.mark.allow_warnings(match=r"^Skipping malformed agent record for host")
def test_discover_agents_skips_bad_records_but_loads_good_ones(
    host_with_agents_dir: tuple[Host, Path],
) -> None:
    """Test that discover_agents skips bad records but still loads good ones."""
    host, agents_dir = host_with_agents_dir

    # Create a good agent
    good_id = AgentId.generate()
    good_dir = agents_dir / str(good_id)
    good_dir.mkdir()
    (good_dir / "data.json").write_text(json.dumps({"id": str(good_id), "name": "good-agent"}))

    # Create a bad agent (missing name)
    bad_id = AgentId.generate()
    bad_dir = agents_dir / str(bad_id)
    bad_dir.mkdir()
    (bad_dir / "data.json").write_text(json.dumps({"id": str(bad_id)}))

    # Create another good agent
    good_id_2 = AgentId.generate()
    good_dir_2 = agents_dir / str(good_id_2)
    good_dir_2.mkdir()
    (good_dir_2 / "data.json").write_text(json.dumps({"id": str(good_id_2), "name": "good-agent-2"}))

    refs = host.discover_agents()

    # Should have 2 good agents, bad one skipped
    assert len(refs) == 2
    ref_ids = {ref.agent_id for ref in refs}
    assert good_id in ref_ids
    assert good_id_2 in ref_ids
    assert bad_id not in ref_ids


@pytest.mark.tmux
def test_destroy_agent_calls_on_destroy(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that destroy_agent calls agent.on_destroy() before cleanup."""
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)

    agent_dir = local_provider.host_dir / "agents" / str(agent.id)
    assert agent_dir.exists()

    host.destroy_agent(agent)

    assert agent.on_destroy_called
    assert not agent_dir.exists()


@pytest.mark.tmux
def test_destroy_agent_continues_cleanup_when_on_destroy_raises(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """destroy_agent records an on_destroy failure but still completes the teardown.

    A MngrError raised by the on_destroy hook is captured as an OTHER cleanup failure
    (aggregated into the CleanupFailedGroup, not propagated immediately) so the remaining
    teardown steps still run.
    """
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir, on_destroy_should_raise=True)

    agent_dir = local_provider.host_dir / "agents" / str(agent.id)
    assert agent_dir.exists()

    # The hook failure is recorded and surfaced via CleanupFailedGroup rather than aborting.
    failures = get_cleanup_failures(lambda: host.destroy_agent(agent))

    assert agent.on_destroy_called
    # Exactly one failure: the on_destroy hook error, classified as OTHER and tagged
    # with the agent. The stop of a freshly-created agent with no live session is benign
    # and contributes no failures.
    assert len(failures) == 1
    on_destroy_failure = failures[0]
    assert on_destroy_failure.category == CleanupFailureCategory.OTHER
    assert on_destroy_failure.agent_name == agent.name
    assert "cleanup failed" in on_destroy_failure.message

    # State directory should still be cleaned up despite the hook failure.
    assert not agent_dir.exists()


# Tests for get_created_branch_name


def test_get_created_branch_name_returns_value_from_data_json(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that get_created_branch_name returns the value from data.json."""
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)

    agent_dir = local_provider.host_dir / "agents" / str(agent.id)
    data = json.loads((agent_dir / "data.json").read_text())
    data["created_branch_name"] = "mngr/test-branch"
    (agent_dir / "data.json").write_text(json.dumps(data))

    assert agent.get_created_branch_name() == "mngr/test-branch"


def test_get_created_branch_name_returns_none_when_absent(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that get_created_branch_name returns None for agents without it."""
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)

    assert agent.get_created_branch_name() is None


@pytest.mark.flaky
def test_create_agent_state_stores_created_branch_name(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that create_agent_state stores created_branch_name in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("test-branch-store"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options, created_branch_name="mngr/my-branch")

    assert agent.get_created_branch_name() == "mngr/my-branch"


def test_create_agent_state_records_a_checked_out_branch_it_did_not_create(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The two branch answers are persisted separately, and must stay separate.

    Teardown deletes the created branch, so that one has to stay null for a branch
    the user already had -- while the checked-out branch still names where this
    agent's work_dir sits.
    """
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("test-checked-out-branch-store"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options, checked_out_branch_name="already/mine")

    assert agent.get_created_branch_name() is None
    assert agent.get_checked_out_branch_name() == "already/mine"


def test_create_agent_state_uses_explicit_agent_id(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that create_agent_state uses the provided agent_id instead of generating one."""
    host = local_host
    explicit_id = AgentId()
    options = CreateAgentOptions(
        agent_id=explicit_id,
        name=AgentName("test-explicit-id"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options)

    assert agent.id == explicit_id


def test_create_agent_state_generates_id_when_not_provided(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that create_agent_state auto-generates an agent ID when none is provided."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("test-auto-id"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options)

    assert agent.id is not None
    assert str(agent.id).startswith("agent-")


def test_create_agent_state_stores_none_created_branch_name(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that create_agent_state stores null created_branch_name when not provided."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("test-no-branch"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options)

    assert agent.get_created_branch_name() is None


def test_create_agent_state_update_preserves_create_time(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """In update mode, create_agent_state preserves the original create_time."""
    host = local_host

    # First, create the agent normally
    original_options = CreateAgentOptions(
        name=AgentName("test-update-time"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    original_agent = host.create_agent_state(temp_work_dir, original_options)
    original_create_time = original_agent.create_time

    # Now update the agent with is_update=True
    update_options = CreateAgentOptions(
        agent_id=original_agent.id,
        name=AgentName("test-update-time"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 2"),
        is_update=True,
    )
    updated_agent = host.create_agent_state(temp_work_dir, update_options)

    assert updated_agent.id == original_agent.id
    assert updated_agent.create_time == original_create_time
    assert str(updated_agent.get_command()) == "sleep 2"


def test_create_agent_state_update_overwrites_data(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """In update mode, create_agent_state overwrites data.json with new values."""
    host = local_host

    # First, create the agent normally
    original_options = CreateAgentOptions(
        name=AgentName("test-update-data"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        label_options=AgentLabelOptions(labels={"project": "old-project"}),
    )
    original_agent = host.create_agent_state(temp_work_dir, original_options)

    # Now update with different labels
    update_options = CreateAgentOptions(
        agent_id=original_agent.id,
        name=AgentName("test-update-data"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        label_options=AgentLabelOptions(labels={"project": "new-project"}),
        is_update=True,
    )
    updated_agent = host.create_agent_state(temp_work_dir, update_options)

    assert updated_agent.get_labels() == {"project": "new-project"}


def test_get_created_branch_name_returns_none_when_null(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Test that get_created_branch_name returns None when value is null in data.json."""
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)

    agent_dir = local_provider.host_dir / "agents" / str(agent.id)
    data = json.loads((agent_dir / "data.json").read_text())
    data["created_branch_name"] = None
    (agent_dir / "data.json").write_text(json.dumps(data))

    assert agent.get_created_branch_name() is None


def test_check_agent_can_start_raises_for_an_agent_with_no_stored_command(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)
    data_path = get_agent_state_dir_path(host.host_dir, agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    del data["command"]
    data_path.write_text(json.dumps(data))

    with pytest.raises(NoCommandDefinedError, match="No command in data.json"):
        host.check_agent_can_start(agent)


def test_check_agent_can_start_raises_for_an_agent_whose_work_dir_is_gone(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    tmp_path: Path,
) -> None:
    agent, host = _create_testable_agent(local_provider, temp_host_dir, tmp_path / "gone-48213")

    with pytest.raises(AgentStartError, match="does not exist and no branch is recorded"):
        host.check_agent_can_start(agent)


# Tests for _ensure_work_dir_exists


def test_ensure_work_dir_exists_succeeds_when_dir_exists(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_ensure_work_dir_exists should be a no-op when the directory exists."""
    agent, host = _create_testable_agent(local_provider, temp_host_dir, temp_work_dir)
    host._ensure_work_dir_exists(agent)


def test_ensure_work_dir_exists_raises_when_no_branch(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    tmp_path: Path,
) -> None:
    """_ensure_work_dir_exists should raise with plain message when no branch is recorded."""
    missing_dir = tmp_path / "nonexistent"
    agent, host = _create_testable_agent(local_provider, temp_host_dir, missing_dir)

    with pytest.raises(AgentStartError, match="does not exist"):
        host._ensure_work_dir_exists(agent)


def test_ensure_work_dir_exists_raises_with_recovery_command(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    tmp_path: Path,
) -> None:
    """_ensure_work_dir_exists should include a git worktree add command when branch is known."""
    missing_dir = tmp_path / "worktrees" / "gone"
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    options = CreateAgentOptions(
        name=AgentName("test-recovery-cmd"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(missing_dir, options, created_branch_name="mngr/my-branch")

    with pytest.raises(AgentStartError, match="git worktree add.*mngr/my-branch"):
        host._ensure_work_dir_exists(agent)


def test_ensure_work_dir_exists_recovers_a_branch_mngr_did_not_create(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    tmp_path: Path,
) -> None:
    """The recovery command is owed to an agent attached to a pre-existing branch too.

    ``git worktree add`` restores the work_dir from that branch just as well, and the
    created-branch answer is deliberately None here -- so reading it would tell exactly
    these users that no branch is recorded while one is.
    """
    missing_dir = tmp_path / "worktrees" / "also-gone"
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    options = CreateAgentOptions(
        name=AgentName("test-recovery-cmd-existing-branch"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(missing_dir, options, checked_out_branch_name="already/mine")

    assert agent.get_created_branch_name() is None
    with pytest.raises(AgentStartError, match="git worktree add.*already/mine"):
        host._ensure_work_dir_exists(agent)


# Tests for _build_start_agent_shell_command


def _create_test_agent(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> BaseAgent:
    """Create a minimal test agent for command building tests."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent_id = AgentId.generate()
    agent_name = AgentName(f"test-agent-{get_short_random_string()}")

    # Create agent directory and data.json
    agent_dir = local_provider.host_dir / "agents" / str(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "id": str(agent_id),
        "name": str(agent_name),
        "type": "generic",
        "command": "sleep 1000",
        "work_dir": str(temp_work_dir),
    }
    (agent_dir / "data.json").write_text(json.dumps(data))

    return BaseAgent(
        id=agent_id,
        name=agent_name,
        agent_type=AgentTypeName("generic"),
        work_dir=temp_work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        host=host,
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=AgentTypeConfig(command=CommandString("sleep 1000")),
    )


def _build_command_with_defaults(
    agent: BaseAgent,
    host_dir: Path,
    additional_commands: list[NamedCommand] | None = None,
    unset_vars: list[str] | None = None,
    onboarding_text: str | None = None,
    primary_window_name: str = "agent",
    tmux_options: AgentTmuxOptions | None = None,
    command: str = "sleep 1000",
) -> str:
    """Call _build_start_agent_shell_command with standard test defaults."""
    return _build_start_agent_shell_command(
        agent=agent,
        session_name=f"mngr-{agent.name}",
        command=command,
        additional_commands=additional_commands if additional_commands is not None else [],
        env_shell_cmd="bash -c 'exec \"${MNGR_SAVED_DEFAULT_TMUX_COMMAND:-${SHELL:-bash}}\"'",
        tmux_config_path=Path("/tmp/tmux.conf"),
        unset_vars=unset_vars if unset_vars is not None else [],
        host_dir=host_dir,
        primary_window_name=primary_window_name,
        tmux_options=tmux_options if tmux_options is not None else AgentTmuxOptions(),
        onboarding_text=onboarding_text,
    )


def test_build_start_agent_shell_command_produces_single_command(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The function should produce a single &&-chained shell command."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    assert isinstance(result, str)

    # Should contain the core tmux commands chained with &&
    assert "tmux" in result
    assert "new-session" in result
    assert "set-option" in result
    assert "default-command" in result
    assert "send-keys" in result

    # Should contain activity recording
    assert "mkdir -p" in result
    assert "activity" in result

    # Should contain the process monitor
    assert "nohup" in result
    assert "pane_pid" in result


def test_build_start_agent_shell_command_names_primary_window_and_targets_it_by_name(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """new-session must name the primary window (-n) and all targets must use that name,
    not the literal :0, so mngr works regardless of the user's tmux base-index.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, primary_window_name="agent")

    session = f"mngr-{agent.name}"
    assert "new-session -d" in result
    assert " -n agent" in result
    # Targets address the window by name, never the literal :0 index.
    assert f"={session}:agent" in result
    assert f"={session}:0" not in result


def test_build_start_agent_shell_command_uses_custom_primary_window_name(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A custom tmux.primary_window_name flows into both -n and the window targets."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, primary_window_name="primary")

    session = f"mngr-{agent.name}"
    assert " -n primary" in result
    assert f"={session}:primary" in result
    assert f"={session}:agent" not in result


def test_build_start_agent_shell_command_uses_default_dimensions_when_unset(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """With default (all-None) tmux options, the window is pinned to the historical 200x50.

    tmux's default "latest" policy lets a degenerate client on the shared server collapse a
    freshly-created window regardless of new-session -x/-y, so the default is to pin window-size
    to "manual" and resize the window to 200x50 -- deterministic and immune to stray clients.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, tmux_options=AgentTmuxOptions())

    assert "-x 200 -y 50" in result
    assert f"set-option -t =mngr-{agent.name}:agent window-size manual" in result
    assert f"resize-window -t =mngr-{agent.name}:agent -x 200 -y 50" in result


def test_build_start_agent_shell_command_default_sigwinch_hook_is_fit_mode_with_client_size(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The default (pinned) policy installs the client-attached hook in "fit" mode.

    Fit mode re-fits the manual-pinned window to the attaching client, so the hook must pass the
    client geometry via tmux format tokens (expanded at hook-fire time to the attaching client).
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, tmux_options=AgentTmuxOptions())

    assert "sigwinch_panes.sh" in result
    assert "fit #{client_width} #{client_height}" in result
    # The pinned window would otherwise only re-fit on attach; a client-resized hook keeps it
    # tracking live terminal resizes (matching tmux's native continuous "latest").
    assert "client-resized[97]" in result


def test_build_start_agent_shell_command_explicit_window_size_uses_nudge_hook(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """An explicit window_size is honored verbatim and the hook runs in "nudge" mode.

    The caller owns the policy, so we do not pin/resize, pass client geometry, or install the
    resize-tracking hook; the attach hook only repaints (and leaves a truly-fixed, explicitly-
    manual window untouched).
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    options = AgentTmuxOptions(window_size=TmuxWindowSize.LATEST)
    result = _build_command_with_defaults(agent, temp_host_dir, tmux_options=options)

    assert f"set-option -t =mngr-{agent.name}:agent window-size latest" in result
    assert "sigwinch_panes.sh" in result
    assert "nudge" in result
    assert "#{client_width}" not in result
    assert "client-resized" not in result
    assert f"resize-window -t =mngr-{agent.name}:agent" not in result


def test_build_start_agent_shell_command_uses_custom_dimensions(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Custom width/height are passed to new-session's -x/-y."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    options = AgentTmuxOptions(width=TmuxWidth(2048), height=TmuxHeight(256))
    result = _build_command_with_defaults(agent, temp_host_dir, tmux_options=options)

    assert "-x 2048 -y 256" in result


def test_build_start_agent_shell_command_sets_manual_window_size_on_agent_window(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A manual window-size emits a set-option targeting the agent's named primary window."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    options = AgentTmuxOptions(window_size=TmuxWindowSize.MANUAL)
    result = _build_command_with_defaults(agent, temp_host_dir, tmux_options=options)

    assert f"set-option -t =mngr-{agent.name}:agent window-size manual" in result


def test_build_start_agent_shell_command_includes_unset_vars(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Unset vars should appear at the start of the command chain."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, unset_vars=["FOO_VAR", "BAR_VAR"])

    assert "unset FOO_VAR" in result
    assert "unset BAR_VAR" in result

    # Unset commands should come before tmux new-session
    unset_pos = result.index("unset")
    new_session_pos = result.index("new-session")
    assert unset_pos < new_session_pos


def test_build_start_agent_shell_command_sources_config_after_new_session(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """mngr's config is sourced at agent creation, after new-session.

    The user's own config is pulled in at tmux server start; mngr's is not, so it
    is sourced explicitly. The step is non-fatal: it is wrapped in a subshell that
    scopes '|| true' to this step alone, so a cosmetic-config error does not abort
    the agent-start chain (and a failure of an earlier step is not masked).
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    assert result.index("new-session") < result.index("source-file")
    # Wrapped in a subshell so '|| true' scopes to this step alone.
    assert "(tmux source-file" in result
    assert "|| true)" in result


def test_build_start_agent_shell_command_includes_additional_windows(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Additional commands should create new tmux windows."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    additional_commands = [
        NamedCommand(command=CommandString("tail -f /var/log/syslog"), window_name="logs"),
        NamedCommand(command=CommandString("htop"), window_name=None),
    ]
    result = _build_command_with_defaults(agent, temp_host_dir, additional_commands=additional_commands)

    # Should create new windows
    assert "new-window" in result
    assert "logs" in result
    assert "cmd-2" in result

    # Should select window 0 at the end (since we have additional commands)
    assert "select-window" in result

    # Should send keys for the additional commands
    assert "tail -f /var/log/syslog" in result
    assert "htop" in result


def test_build_start_agent_shell_command_escapes_trailing_semicolon_of_additional_window_command(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A window command ending in `;` is typed with its `;`, which tmux would otherwise take as a separator."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    additional_commands = [NamedCommand(command=CommandString("make watch;"), window_name="build")]
    result = _build_command_with_defaults(agent, temp_host_dir, additional_commands=additional_commands)

    assert "-l -- 'make watch\\;'" in result


def test_build_start_agent_shell_command_send_keys_uses_end_of_options_separator(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Every `tmux send-keys -l` invocation must include `--` before the literal payload.

    Without the `--` end-of-options separator, tmux's argv parser treats a leading
    dash in the payload as a flag and errors with `invalid flag --`. The `send-keys
    ... Enter` calls use a key name (not -l) and are unaffected.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    additional_commands = [
        NamedCommand(command=CommandString("--model gemma"), window_name="dash-cmd"),
    ]
    result = _build_start_agent_shell_command(
        agent=agent,
        session_name=f"mngr-{agent.name}",
        command="--flag-leading-command",
        additional_commands=additional_commands,
        env_shell_cmd="bash -c 'true'",
        tmux_config_path=Path("/tmp/tmux.conf"),
        unset_vars=[],
        host_dir=temp_host_dir,
        primary_window_name="agent",
        tmux_options=AgentTmuxOptions(),
    )

    send_keys_l_lines = [line for line in result.split(" && ") if "send-keys" in line and " -l " in line]
    assert send_keys_l_lines, "expected at least one `tmux send-keys -l` invocation"
    for line in send_keys_l_lines:
        assert " -l -- " in line, f"missing `--` end-of-options separator in: {line}"


def test_build_start_agent_shell_command_no_select_window_without_additional_commands(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """select-window should not appear when there are no additional commands."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    assert "select-window" not in result


def test_build_start_agent_shell_command_uses_and_chaining(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """All steps should be chained with && for fail-fast behavior."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    # The guard is joined with ";", the rest with "&&"
    # Split past the guard to check the && chain
    assert "; " in result
    after_guard = result.split("; ", 1)[1]
    parts = after_guard.split(" && ")
    assert len(parts) >= 7


def test_build_start_agent_shell_command_bails_if_session_exists(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The command should start with a guard that exits early if the tmux session already exists."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)
    session_name = f"mngr-{agent.name}"

    # Guard should be the first part (before the ";")
    guard, rest = result.split("; ", 1)
    assert "has-session" in guard
    assert session_name in guard
    assert "exit 0" in guard

    # The rest of the command (tmux new-session, etc.) comes after
    assert "new-session" in rest


def test_build_start_agent_shell_command_monitor_retries_pane_pid(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The process monitor should retry getting the pane PID instead of exiting immediately."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    # The monitor script should contain retry loop elements
    assert "TRIES=0" in result
    assert "TRIES=$((TRIES + 1))" in result
    assert "sleep 1" in result


def test_build_start_agent_shell_command_default_command_uses_user_shell(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The default-command should query the user's shell and exec into it."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    # Should query the user's original default-command via tmux show-option
    assert "show-option" in result

    # Should save the user's shell via tmux set-environment
    assert "MNGR_SAVED_DEFAULT_TMUX_COMMAND" in result

    # The default-command should exec into the saved user shell, falling back to $SHELL
    assert "MNGR_SAVED_DEFAULT_TMUX_COMMAND:-${SHELL:-bash}" in result


def test_build_start_agent_shell_command_includes_onboarding_hook(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """When onboarding_text is provided, the output should contain set-hook with display-popup."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, onboarding_text=ONBOARDING_TEXT)

    assert "set-hook" in result
    assert "display-popup" in result
    assert "client-attached[99]" in result


def test_build_start_agent_shell_command_no_onboarding_hook_by_default(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """When onboarding_text is None (default), the onboarding popup hook should not appear.

    The persistent SIGWINCH repaint hook (client-attached[98]) is always set, so only
    the onboarding popup and its [99] slot should be absent here.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    assert "display-popup" not in result
    assert "client-attached[99]" not in result


def test_build_start_agent_shell_command_includes_sigwinch_hook(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A persistent client-attached SIGWINCH repaint hook is always set, even with no
    onboarding text, so every attach (not just `mngr connect`) repaints the agent."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir)

    # Persistent hook in slot [98] (distinct from the one-shot onboarding [99]), running the
    # shipped script via if-shell -b with an empty command, so tmux never displays its result.
    assert "set-hook" in result
    assert "client-attached[98]" in result
    assert 'if-shell -b "bash ' in result
    assert 'fit #{client_width} #{client_height}" ""\'' in result
    assert "run-shell" not in result
    assert "commands/sigwinch_panes.sh" in result
    # It must be persistent: no self-removal (set-hook -u) like the onboarding hook has.
    assert "set-hook -u -t" not in result


def test_build_start_agent_shell_command_sigwinch_hook_targets_named_window(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The SIGWINCH hook passes the primary window name to the script (not the literal
    :0 index), so the manual-pin guard holds regardless of the user's tmux base-index, and
    the session as tmux expands it when the hook fires, so a rename cannot leave it stale."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, primary_window_name="primary")

    assert "sigwinch_panes.sh" in result
    assert "#{session_name}" in result
    assert " primary fit #{client_width} #{client_height}" in result
    assert f"mngr-{agent.name} primary" not in result


# Tests for onboarding helpers


def test_onboarding_text_contains_keybindings() -> None:
    """The onboarding text should contain all documented keybindings."""
    assert "Ctrl-b d" in ONBOARDING_TEXT
    assert "Ctrl-b [" in ONBOARDING_TEXT
    assert "Ctrl-q" in ONBOARDING_TEXT
    assert "Ctrl-t" in ONBOARDING_TEXT
    assert "mngr connect" in ONBOARDING_TEXT


def test_onboarding_text_tmux_user_contains_keybindings() -> None:
    """The tmux-user onboarding text should contain the custom keybindings and connect command."""
    assert "Ctrl-q" in ONBOARDING_TEXT_TMUX_USER
    assert "Ctrl-t" in ONBOARDING_TEXT_TMUX_USER
    assert "mngr connect" in ONBOARDING_TEXT_TMUX_USER


def test_build_start_agent_shell_command_includes_onboarding_hook_tmux_user(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """When onboarding_text is ONBOARDING_TEXT_TMUX_USER, the hook should use that text."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, onboarding_text=ONBOARDING_TEXT_TMUX_USER)

    assert "set-hook" in result
    assert "display-popup" in result
    assert "client-attached[99]" in result


def _get_send_keys_literal_payloads(built_command: str) -> list[str]:
    """The literal strings every `tmux send-keys -l -- <payload>` in a built command types."""
    payloads: list[str] = []
    for step in built_command.split(" && "):
        if "send-keys" not in step or " -l -- " not in step:
            continue
        payloads.append(shlex.split(step.split(" -l -- ", 1)[1])[0])
    return payloads


def _get_expected_launch_script_path(temp_host_dir: Path, agent: BaseAgent) -> Path:
    return get_agent_state_dir_path(temp_host_dir, agent.id) / "launch_agent.sh"


def test_build_start_agent_shell_command_typed_payload_does_not_scale_with_command_length(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """What send-keys types must not grow with the agent command, at any command length.

    A pane's shell is still in canonical mode when the launch keys arrive, and a pty silently
    discards input past its buffer (1KB on macOS) while still reporting success. If the typed
    payload tracked the command's length, a long command would land truncated mid-token and the
    shell would hang on an unterminated construct with no error anywhere.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    short_result = _build_command_with_defaults(agent, temp_host_dir, command="sleep 1000")
    long_command = "echo " + "x" * 4000
    long_result = _build_command_with_defaults(agent, temp_host_dir, command=long_command)

    expected_payloads = [f". {_get_expected_launch_script_path(temp_host_dir, agent)}"]
    assert _get_send_keys_literal_payloads(short_result) == expected_payloads
    assert _get_send_keys_literal_payloads(long_result) == expected_payloads

    # The command still has to reach the host intact -- just via the script, not the pty.
    assert long_command in long_result


def test_build_start_agent_shell_command_writes_agent_command_to_launch_script(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The agent's command is written to a launch script at the root of its state dir."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    result = _build_command_with_defaults(agent, temp_host_dir, command="sleep 1000")

    expected_script_path = _get_expected_launch_script_path(temp_host_dir, agent)
    assert f"printf '%s\\n' 'sleep 1000' > {expected_script_path}" in result
    assert f"mkdir -p {expected_script_path.parent}" in result


def test_build_start_agent_shell_command_types_short_additional_window_commands_directly(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Additional windows short enough to type have their commands typed, not sourced.

    Those windows inherit the user's tmux default-command, which need not be a POSIX shell --
    elvish, for instance, has no `.` builtin, so a sourced line would be a syntax error there.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    additional_commands = [
        NamedCommand(command=CommandString("tail -f /var/log/syslog"), window_name="logs"),
        NamedCommand(command=CommandString("htop"), window_name=None),
    ]
    result = _build_command_with_defaults(
        agent, temp_host_dir, command="sleep 1000", additional_commands=additional_commands
    )

    assert _get_send_keys_literal_payloads(result) == [
        "tail -f /var/log/syslog",
        "htop",
        f". {_get_expected_launch_script_path(temp_host_dir, agent)}",
    ]
    # Only the agent's command is written to a script.
    assert result.count("printf '%s\\n'") == 1


def test_build_start_agent_shell_command_sources_over_long_additional_window_commands(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Each additional window is judged on its own command's length, and scripts are named by index.

    A command past the pty's canonical-mode buffer cannot be typed at all: the pane keeps the
    first 1KB and drops the rest along with the Enter, leaving the truncated text sitting at the
    prompt.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    long_additional_command = "echo " + "y" * 4000
    additional_commands = [
        NamedCommand(command=CommandString(long_additional_command), window_name="terminal"),
        NamedCommand(command=CommandString("htop"), window_name=None),
    ]
    result = _build_command_with_defaults(
        agent, temp_host_dir, command="sleep 1000", additional_commands=additional_commands
    )

    state_dir = get_agent_state_dir_path(temp_host_dir, agent.id)
    window_script_path = state_dir / "launch_window_1.sh"
    assert _get_send_keys_literal_payloads(result) == [
        f". {window_script_path}",
        "htop",
        f". {_get_expected_launch_script_path(temp_host_dir, agent)}",
    ]
    assert f"printf '%s\\n' {shlex.quote(long_additional_command)} > {window_script_path}" in result


def test_build_start_agent_shell_command_measures_additional_window_commands_in_bytes(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The pty counts bytes, so a command of multi-byte characters must be judged in bytes.

    A command well under the bound in characters can be several times over it in bytes, and would
    be typed -- and truncated -- if the gate counted characters.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    multibyte_command = "echo " + "漢" * 400
    assert len(multibyte_command) < _MAX_SAFE_SEND_KEYS_LENGTH <= len(multibyte_command.encode())
    result = _build_command_with_defaults(
        agent,
        temp_host_dir,
        command="sleep 1000",
        additional_commands=[NamedCommand(command=CommandString(multibyte_command), window_name="wide")],
    )

    window_script_path = get_agent_state_dir_path(temp_host_dir, agent.id) / "launch_window_1.sh"
    assert _get_send_keys_literal_payloads(result)[0] == f". {window_script_path}"


def test_build_start_agent_shell_command_never_types_a_payload_the_pty_would_truncate(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """No window's typed payload may approach the pty's canonical-mode input buffer.

    Every pane's shell is still in canonical mode when these keys arrive, and a pty silently
    discards input past its buffer (1KB on macOS) -- including the trailing newline -- while both
    the write and tmux report success. Any window whose payload tracked its command's length
    would therefore be left holding a truncated line at its prompt, with nothing logged anywhere.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)
    additional_commands = [
        NamedCommand(command=CommandString("echo " + "y" * 4000), window_name="terminal"),
        NamedCommand(command=CommandString("htop"), window_name=None),
    ]
    result = _build_command_with_defaults(
        agent,
        temp_host_dir,
        command="echo " + "x" * 4000,
        additional_commands=additional_commands,
    )

    payloads = _get_send_keys_literal_payloads(result)
    assert len(payloads) == 3
    for payload in payloads:
        payload_length = len(payload.encode())
        assert payload_length < _MAX_SAFE_SEND_KEYS_LENGTH, f"typed payload of {payload_length} bytes risks truncation"


def test_build_sourced_launch_steps_writes_command_verbatim(tmp_path: Path) -> None:
    """Running the generated write steps must reproduce the command byte-for-byte.

    Launch commands carry shell metacharacters, quotes, and backslashes that a careless
    write step would mangle (`echo` interpreting escapes, quoting collapsing a `$(...)`),
    which would corrupt the command silently rather than fail loudly.
    """
    launch_script_path = tmp_path / "state" / "launch_agent.sh"
    command = (
        '( $DIR/tasks.sh a b ) & S=$(cat "$DIR/id" 2>/dev/null || true);'
        ' export X="${S:-fallback}" && { test -s "$D/f.jsonl" || find "$D" -name \'*.jsonl\' | grep -q . ; }'
        r" && printf 'literal \n not newline' && claude --resume \"$X\""
    )
    steps = _build_sourced_launch_steps(
        launch_script_path=launch_script_path,
        command=command,
        quoted_exact_window=shlex.quote("=mngr-test:=agent"),
    )

    # Run only the mkdir and printf steps; the two tmux send-keys steps need a live server.
    write_steps = [step for step in steps if "send-keys" not in step]
    assert len(write_steps) == 2
    subprocess.run(" && ".join(write_steps), shell=True, check=True)

    assert launch_script_path.read_text() == command + "\n"


# Tests for _parse_boot_info_output


def test_parse_boot_info_output_both_values() -> None:
    """Line 1 is the boot epoch, line 2 the host-measured uptime (integer or float)."""
    result = _parse_boot_info_output("1700000000\n3600\n")
    assert result.boot_time == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert result.uptime_seconds == 3600.0

    linux = _parse_boot_info_output("1700000000\n12345.67\n")
    assert linux.boot_time == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert linux.uptime_seconds == 12345.67


def test_parse_boot_info_output_empty() -> None:
    """Empty output leaves both fields unknown."""
    assert _parse_boot_info_output("") == HostBootInfo()
    assert _parse_boot_info_output("\n\n") == HostBootInfo()


def test_parse_boot_info_output_boot_only() -> None:
    """A boot line with an empty uptime line leaves uptime unknown."""
    result = _parse_boot_info_output("1700000000\n\n")
    assert result.boot_time == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert result.uptime_seconds is None


def test_parse_boot_info_output_uptime_only_is_positional() -> None:
    """An empty boot line does not shift the uptime into the boot slot (positional read)."""
    result = _parse_boot_info_output("\n12345.67\n")
    assert result.boot_time is None
    assert result.uptime_seconds == 12345.67


def test_parse_boot_info_output_non_numeric() -> None:
    """Non-numeric values leave the corresponding field unknown."""
    assert _parse_boot_info_output("not_a_number\nalso_bad\n") == HostBootInfo()
    partial = _parse_boot_info_output("1700000000\nnot_a_number\n")
    assert partial.boot_time == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert partial.uptime_seconds is None


# Tests for socket closed retry logic


class _FakePyinfraHost:
    """Test double for pyinfra Host that simulates configurable file operation behavior."""

    def __init__(
        self,
        get_file_results: list[bool | Exception] | None = None,
        put_file_results: list[bool | Exception] | None = None,
        run_shell_command_results: list[tuple[bool, CommandOutput] | Exception] | None = None,
    ) -> None:
        self.connected = True
        self.name = "fake-ssh-host"
        self.connector_cls = type("SSHConnector", (), {})
        self.data: dict[str, str] = {}
        self._get_file_results: list[bool | Exception] = get_file_results or []
        self._put_file_results: list[bool | Exception] = put_file_results or []
        self._run_shell_command_results: list[tuple[bool, CommandOutput] | Exception] = run_shell_command_results or []
        self._get_file_call_count = 0
        self._put_file_call_count = 0
        self._run_shell_command_call_count = 0
        self.disconnect_call_count = 0

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False
        self.disconnect_call_count += 1

    def get_file(
        self,
        remote_filename: str,
        filename_or_io: str | IO[bytes],
        remote_temp_filename: str | None = None,
    ) -> bool:
        idx = self._get_file_call_count
        self._get_file_call_count += 1
        if idx < len(self._get_file_results):
            result = self._get_file_results[idx]
            if isinstance(result, Exception):
                raise result
            return result
        return True

    def put_file(
        self,
        filename_or_io: str | IO[str] | IO[bytes],
        remote_filename: str,
        remote_temp_filename: str | None = None,
    ) -> bool:
        idx = self._put_file_call_count
        self._put_file_call_count += 1
        if idx < len(self._put_file_results):
            result = self._put_file_results[idx]
            if isinstance(result, Exception):
                raise result
            return result
        return True

    def run_shell_command(
        self,
        command: StringCommand,
        **kwargs: Any,
    ) -> tuple[bool, CommandOutput]:
        idx = self._run_shell_command_call_count
        self._run_shell_command_call_count += 1
        if idx < len(self._run_shell_command_results):
            result = self._run_shell_command_results[idx]
            if isinstance(result, Exception):
                raise result
            return result
        return True, CommandOutput([])


def _create_host_of_class_with_fake_connector(
    local_provider: LocalProviderInstance,
    fake_host: _FakePyinfraHost,
    host_class: type[HostSubclassT],
) -> HostSubclassT:
    """Create a ``Host`` subclass instance on a fake (remote-looking) pyinfra connector."""
    connector = PyinfraConnector(cast(PyinfraHost, fake_host))
    return host_class(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )


def _create_host_with_fake_connector(
    local_provider: LocalProviderInstance,
    fake_host: _FakePyinfraHost,
) -> Host:
    """Create a Host with a fake pyinfra connector for testing retry behavior."""
    return _create_host_of_class_with_fake_connector(local_provider, fake_host, Host)


class _HostWithImmediateTimeout(Host):
    """Host whose command runner reports an exhausted-retries read timeout on every command."""

    def _run_shell_command_with_transient_retry(
        self,
        command: StringCommand,
        pyinfra_kwargs: dict[str, Any],
    ) -> tuple[bool, CommandOutput]:
        raise TimeoutError("Timed out reading output")


def _make_command_intercepting_host_class(
    agent: AgentInterface,
    command_handler: Callable[[str], CommandResult],
    recorded_timeouts_out: list[tuple[str, float | None]],
) -> type[Host]:
    """Build a Host subclass whose shell commands are served by ``command_handler``.

    The class's ``execute_idempotent_command`` records every ``(command,
    timeout_seconds)`` pair into ``recorded_timeouts_out`` (so callers can assert on
    the bounds passed) and delegates the actual result to ``command_handler``, which
    is free to return canned output or raise to simulate a wedged command.
    ``_get_agent_by_id`` is stubbed to return ``agent`` so the start/stop paths walk
    their full sequence without touching real tmux or processes.
    """

    class _CommandInterceptingHost(Host):
        def execute_idempotent_command(
            self,
            command: str,
            user: str | None = None,
            cwd: Path | None = None,
            env: Any = None,
            timeout_seconds: float | None = None,
            raise_on_timeout: bool = False,
        ) -> CommandResult:
            recorded_timeouts_out.append((command, timeout_seconds))
            return command_handler(command)

        def _get_agent_by_id(self, agent_id: AgentId) -> AgentInterface | None:
            return agent

    return _CommandInterceptingHost


def _make_stop_agents_test_host(
    local_provider: LocalProviderInstance,
    agent: AgentInterface,
    command_handler: Callable[[str], CommandResult],
) -> tuple[Host, list[tuple[str, float | None]]]:
    """Build a Host (on a fake remote connector) whose stop-path shell commands are served by ``command_handler``.

    See ``_make_command_intercepting_host_class`` for what is intercepted and recorded.
    """
    recorded_timeouts: list[tuple[str, float | None]] = []
    host_class = _make_command_intercepting_host_class(agent, command_handler, recorded_timeouts)
    host = _create_host_of_class_with_fake_connector(local_provider, _FakePyinfraHost(), host_class)
    return host, recorded_timeouts


def test_stop_agents_bounds_every_command_with_a_timeout(
    local_provider: LocalProviderInstance,
) -> None:
    """stop_agents must pass a timeout to every shell command it runs.

    Regression for an offload hang: a wedged ``tmux list-panes`` client (tmux
    occasionally fails to return under CI load) blocked the unbounded command in
    the stop path forever, stalling the whole test batch. Every step in the
    stop/cleanup path must carry a timeout so a wedged command can't hang
    cleanup. This records the timeout passed to each command and asserts none is
    unbounded.
    """
    agent = make_test_agent_details("cleanup-timeout-agent")
    fake_pid = "12345"

    def handle(command: str) -> CommandResult:
        # Canned output (a window index for list-windows and a pane PID for
        # list-panes) so stop_agents walks its full collect-then-kill sequence.
        if "list-windows" in command:
            stdout = "0"
        elif "list-panes" in command:
            stdout = fake_pid
        else:
            stdout = ""
        return CommandResult(stdout=stdout, stderr="", success=True)

    host, recorded = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)

    host.stop_agents([agent.id])

    # Sanity: we actually exercised the tmux pid-collection path and the kill step.
    assert any("list-panes" in command for command, _ in recorded)
    assert any("kill-session" in command for command, _ in recorded)
    # The regression guard: no command in the stop path may be unbounded.
    unbounded = [command for command, timeout in recorded if timeout is None]
    assert unbounded == [], f"stop_agents ran command(s) without a timeout: {unbounded}"


@pytest.mark.allow_warnings(match=r"^Cleanup step timed out on host")
def test_stop_agents_records_timeout_failure_and_continues(
    local_provider: LocalProviderInstance,
) -> None:
    """A timed-out stop-path command is recorded as a TIMEOUT failure and returned,
    not silently swallowed -- and cleanup continues (aggregate, not fail-fast).

    Simulates execute_idempotent_command raising CommandTimeoutError (which
    _run_classified_cleanup_command catches and converts to a TIMEOUT failure).
    The wedged list-panes does not abort: the session teardown is still attempted.
    """
    agent = make_test_agent_details("cleanup-timeout-agent")

    def handle(command: str) -> CommandResult:
        if "list-panes" in command:
            raise CommandTimeoutError(f"Command timed out after 10.0s: {command}")
        stdout = "0" if "list-windows" in command else ""
        return CommandResult(stdout=stdout, stderr="", success=True)

    host, recorded = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)

    failures = get_cleanup_failures(lambda: host.stop_agents([agent.id]))

    assert [f.category for f in failures] == [CleanupFailureCategory.TIMEOUT]
    commands = [command for command, _ in recorded]
    assert any("list-panes" in command for command in commands)
    # Aggregate-and-continue: the timeout does not abort; kill-session is still attempted.
    assert any("kill-session" in command for command in commands)


@pytest.mark.allow_warnings(match=r"^Cleanup step left a resource behind on host")
def test_stop_agents_classifies_real_vs_benign_stderr(
    local_provider: LocalProviderInstance,
) -> None:
    """Stderr signalling 'already gone' (tmux can't-find-session, kill ESRCH) is benign
    (no failure); any other stderr line is a real failure.
    """
    agent = make_test_agent_details("cleanup-classify-agent")

    def handle_benign(command: str) -> CommandResult:
        # Session already gone (list-windows) and the server going away during teardown
        # (kill-session racing with the local tmux server exiting) are both benign.
        if "list-windows" in command:
            return CommandResult(stdout="", stderr="can't find session: mngr_x", success=False)
        if "kill-session" in command:
            return CommandResult(stdout="", stderr="lost server", success=False)
        return CommandResult(stdout="", stderr="", success=True)

    benign_host, _ = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle_benign)
    assert get_cleanup_failures(lambda: benign_host.stop_agents([agent.id])) == []

    def handle_real(command: str) -> CommandResult:
        if "list-windows" in command:
            return CommandResult(stdout="0", stderr="", success=True)
        if "list-panes" in command:
            return CommandResult(stdout="999", stderr="", success=True)
        if "kill -TERM" in command or "kill -KILL" in command:
            # A process that cannot be killed -> a real PROCESSES_REMAIN failure.
            return CommandResult(stdout="", stderr="kill: (999): Operation not permitted", success=False)
        return CommandResult(stdout="", stderr="", success=True)

    real_host, _ = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle_real)
    failures = get_cleanup_failures(lambda: real_host.stop_agents([agent.id]))
    assert [f.category for f in failures] == [CleanupFailureCategory.PROCESSES_REMAIN]


def test_stop_agents_treats_tmux_no_current_target_as_benign(
    local_provider: LocalProviderInstance,
) -> None:
    """tmux 'no current target' on kill-session is benign, not a LOCAL_STATE_REMAINS failure.

    When several agents are destroyed at once, killing the last session makes the tmux server
    exit; a concurrent kill-session against the already-gone session then reports "no current
    target". The session is gone either way, so this must not surface as a spurious cleanup
    failure (it did, flakily, before "no current target" was whitelisted).
    """
    agent = make_test_agent_details("cleanup-no-current-target-agent")

    def handle(command: str) -> CommandResult:
        if "kill-session" in command:
            return CommandResult(stdout="", stderr="no current target", success=False)
        return CommandResult(stdout="", stderr="", success=True)

    host, _ = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)
    assert get_cleanup_failures(lambda: host.stop_agents([agent.id])) == []


def test_reap_agent_process_tree_kills_pane_and_env_marked_orphans_but_not_the_session(
    local_provider: LocalProviderInstance,
) -> None:
    """reap_agent_process_tree kills the pane descendants AND the MNGR_AGENT_ID-tagged
    orphans (reparented to PID 1), with SIGTERM then SIGKILL, but does NOT kill the
    tmux session itself.

    Regression: a long-lived daemon launched under an agent (the DEFAULT_WORKSPACE_TEMPLATE bootstrap's
    supervisord and its ttyd) could be orphaned to PID 1 on an abrupt teardown and
    outlive the agent, holding a fixed port (EADDRINUSE on the next relaunch). The
    shared reap must catch such orphans via the env marker, which a pane/tree walk
    misses. It must NOT kill the session, so callers can reap-then-relaunch in place.
    """
    agent = make_test_agent_details("reap-tree-agent")
    pane_pid = "55502"
    orphan_pid = "55501"

    def handle(command: str) -> CommandResult:
        if "list-windows" in command:
            return CommandResult(stdout="0", stderr="", success=True)
        if "list-panes" in command:
            return CommandResult(stdout=pane_pid, stderr="", success=True)
        # The env-marker /proc scan that finds orphans reparented to PID 1.
        if "MNGR_AGENT_ID" in command:
            return CommandResult(stdout=orphan_pid, stderr="", success=True)
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)

    failures = host.reap_agent_process_tree(cast(AgentInterface, agent))

    assert failures == []
    commands = [command for command, _ in recorded]
    # It ran the env-marker orphan scan.
    assert any("MNGR_AGENT_ID" in command for command in commands)
    # It killed BOTH the pane pid and the env-marked orphan, via SIGTERM and SIGKILL.
    kill_commands = " ".join(c for c in commands if "kill -TERM" in c or "kill -KILL" in c)
    assert "kill -TERM" in kill_commands and "kill -KILL" in kill_commands
    assert pane_pid in kill_commands and orphan_pid in kill_commands
    # It must NOT kill the tmux session -- that's stop_agents' job, not the reap's.
    assert not any("kill-session" in command for command in commands)


def _kill_command_pids(commands: list[str]) -> set[str]:
    """The pids named in the recorded SIGTERM/SIGKILL loop."""
    kill_command = next(command for command in commands if "kill -TERM" in command)
    return set(kill_command.split(";", 1)[0].removeprefix("for p in ").split())


def test_reap_agent_process_tree_kills_every_pane_descendant_from_one_ps_snapshot(
    local_provider: LocalProviderInstance,
) -> None:
    agent = make_test_agent_details("reap-ps-snapshot-agent")
    ps_output = "\n".join(
        [
            "1 0 init",
            "41001 1 bash",
            "41002 41001 claude",
            "41003 41002 node",
            "42001 1 bash",
            "42002 42001 tee",
            "43001 1 sshd",
            "43002 43001 bash",
        ]
    )

    def handle(command: str) -> CommandResult:
        if "list-windows" in command:
            return CommandResult(stdout="0\n1", stderr="", success=True)
        if "list-panes" in command:
            pane_pid = "41001" if ":0" in command else "42001"
            return CommandResult(stdout=pane_pid, stderr="", success=True)
        if command.startswith("ps -e"):
            return CommandResult(stdout=ps_output, stderr="", success=True)
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)

    failures = host.reap_agent_process_tree(cast(AgentInterface, agent))

    assert failures == []
    commands = [command for command, _ in recorded]
    assert sum(1 for command in commands if command.startswith("ps -e")) == 1
    assert _kill_command_pids(commands) == {"41001", "41002", "41003", "42001", "42002"}


@pytest.mark.allow_warnings(match=r"^Cleanup step left a resource behind on host")
def test_reap_agent_process_tree_records_a_ps_error_and_still_kills_the_pane(
    local_provider: LocalProviderInstance,
) -> None:
    agent = make_test_agent_details("reap-ps-error-agent")

    def handle(command: str) -> CommandResult:
        if "list-windows" in command:
            return CommandResult(stdout="0", stderr="", success=True)
        if "list-panes" in command:
            return CommandResult(stdout="44001", stderr="", success=True)
        if command.startswith("ps -e"):
            return CommandResult(stdout="", stderr="ps: cannot read /proc", success=False)
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_stop_agents_test_host(local_provider, cast(AgentInterface, agent), handle)

    failures = host.reap_agent_process_tree(cast(AgentInterface, agent))

    assert [failure.category for failure in failures] == [CleanupFailureCategory.PROCESSES_REMAIN]
    assert "ps: cannot read /proc" in failures[0].message
    assert _kill_command_pids([command for command, _ in recorded]) == {"44001"}


def _make_local_command_intercepting_host(
    local_provider: LocalProviderInstance,
    agent: AgentInterface,
    command_handler: Callable[[str], CommandResult],
) -> tuple[Host, list[tuple[str, float | None]]]:
    """Build a *local* Host whose shell commands are served by ``command_handler``.

    Unlike ``_make_stop_agents_test_host`` (a fake remote connector), this host keeps the
    real local connector, so the start path's file reads and writes (the agent's data.json,
    the host tmux config) hit the real temp host dir. Only ``execute_idempotent_command``
    is intercepted, recording every ``(command, timeout_seconds)`` pair, and
    ``_get_agent_by_id`` returns ``agent``.
    """
    recorded_timeouts: list[tuple[str, float | None]] = []
    host_class = _make_command_intercepting_host_class(agent, command_handler, recorded_timeouts)
    return make_local_host_of_class(local_provider, host_class), recorded_timeouts


def _is_session_probe(command: str) -> bool:
    """Whether ``command`` is the pre-launch ``tmux has-session`` probe (not the launch batch, which starts with the same guard)."""
    return command.startswith("tmux has-session") and "tmux new-session" not in command


def _is_reap_step(command: str) -> bool:
    """Whether ``command`` belongs to the process-tree reap (pid collection or the kill loop)."""
    return "tmux list-windows" in command or "/proc/[0-9]*/environ" in command or "kill -TERM" in command


# What tmux prints for a session that does not exist on a running server.
_NO_SESSION_PROBE_RESULT: Final[CommandResult] = CommandResult(
    stdout="", stderr="can't find session: mngr-agent\n", success=False
)


@pytest.mark.parametrize("is_probe_timed_out", [True, False], ids=["timeout", "tmux-failure"])
def test_start_agents_raises_and_reaps_nothing_when_the_session_probe_cannot_answer(
    is_probe_timed_out: bool,
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A session probe that times out or fails without saying the session is absent aborts the start.

    It must never be read as "no session": start_agents would then reap the LIVE agent's whole
    process tree (for a minds services agent: supervisord and every service under it).
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)

    def handle(command: str) -> CommandResult:
        if _is_session_probe(command):
            if is_probe_timed_out:
                raise CommandTimeoutError(f"Command timed out after 10.0s: {command}")
            return CommandResult(stdout="", stderr="lost server\n", success=False)
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_local_command_intercepting_host(local_provider, agent, handle)

    with pytest.raises(HostError):
        host.start_agents([agent.id])

    commands = [command for command, _ in recorded]
    assert any(_is_session_probe(command) for command in commands)
    assert [command for command in commands if _is_reap_step(command)] == []
    assert not any("tmux new-session" in command for command in commands)


def test_start_agents_reaps_then_launches_on_a_definitive_no_session_answer(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """A definitive "no session" probe answer still triggers the stale-tree reap before the launch."""
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)

    def handle(command: str) -> CommandResult:
        if _is_session_probe(command):
            return _NO_SESSION_PROBE_RESULT
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_local_command_intercepting_host(local_provider, agent, handle)

    host.start_agents([agent.id])

    commands = [command for command, _ in recorded]
    reap_idx = next(idx for idx, command in enumerate(commands) if _is_reap_step(command))
    launch_idx = next(idx for idx, command in enumerate(commands) if "tmux new-session" in command)
    assert reap_idx < launch_idx


class _CliCheckingAgent(BaseAgent):
    """A BaseAgent whose installed-CLI check counts its runs and raises ``cli_check_error_message`` when set."""

    cli_check_error_message: str | None = Field(default=None, description="When set, the check raises with it")
    cli_check_count: int = Field(default=0, description="How many times the check ran")

    def verify_installed_cli_is_supported(self, host: OnlineHostInterface) -> None:
        self.cli_check_count += 1
        if self.cli_check_error_message is not None:
            raise AgentError(self.cli_check_error_message)


def _as_cli_checking_agent(agent: BaseAgent, cli_check_error_message: str | None) -> _CliCheckingAgent:
    return _CliCheckingAgent(
        id=agent.id,
        name=agent.name,
        agent_type=agent.agent_type,
        work_dir=agent.work_dir,
        create_time=agent.create_time,
        host_id=agent.host_id,
        host=agent.host,
        mngr_ctx=agent.mngr_ctx,
        agent_config=agent.agent_config,
        cli_check_error_message=cli_check_error_message,
    )


def test_start_agents_reaps_and_launches_nothing_when_the_agent_s_installed_cli_check_raises(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    agent = _as_cli_checking_agent(
        _create_test_agent(local_provider, temp_host_dir, temp_work_dir), "unsupported cli 71934"
    )
    data_path = get_agent_state_dir_path(local_provider.host_dir, agent.id) / "data.json"
    data_before = data_path.read_text()

    def handle(command: str) -> CommandResult:
        if _is_session_probe(command):
            return _NO_SESSION_PROBE_RESULT
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_local_command_intercepting_host(local_provider, agent, handle)

    with pytest.raises(AgentError, match="unsupported cli 71934"):
        host.start_agents([agent.id])

    commands = [command for command, _ in recorded]
    assert [command for command in commands if _is_reap_step(command)] == []
    assert not any("tmux new-session" in command for command in commands)
    assert data_path.read_text() == data_before


@pytest.mark.parametrize(
    ("is_session_up", "expected_cli_check_count"), [(False, 1), (True, 0)], ids=["no-session", "session-up"]
)
def test_start_agents_checks_the_installed_cli_only_of_an_agent_with_no_session_up(
    is_session_up: bool,
    expected_cli_check_count: int,
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    agent = _as_cli_checking_agent(_create_test_agent(local_provider, temp_host_dir, temp_work_dir), None)

    def handle(command: str) -> CommandResult:
        if _is_session_probe(command) and not is_session_up:
            return _NO_SESSION_PROBE_RESULT
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_local_command_intercepting_host(local_provider, agent, handle)

    host.start_agents([agent.id])

    assert agent.cli_check_count == expected_cli_check_count
    assert any("tmux new-session" in command for command, _ in recorded)


def test_start_agents_bounds_the_launch_batch_and_fails_loudly_when_it_times_out(
    local_provider: LocalProviderInstance,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """The launch batch carries a timeout, and a timeout is an AgentStartError, not a hang or a bare failure.

    Regression guard: the batch used to run unbounded, so a wedged tmux client blocked
    ``mngr start`` forever -- and, under the host lock, every start queued behind it.
    """
    agent = _create_test_agent(local_provider, temp_host_dir, temp_work_dir)

    def handle(command: str) -> CommandResult:
        if _is_session_probe(command):
            return _NO_SESSION_PROBE_RESULT
        if "tmux new-session" in command:
            raise CommandTimeoutError(f"Command timed out after {_START_AGENT_LAUNCH_TIMEOUT_SECONDS}s: {command}")
        return CommandResult(stdout="", stderr="", success=True)

    host, recorded = _make_local_command_intercepting_host(local_provider, agent, handle)

    with pytest.raises(AgentStartError, match=rf"did not complete within {_START_AGENT_LAUNCH_TIMEOUT_SECONDS:.0f}s"):
        host.start_agents([agent.id])

    launch_timeouts = [timeout for command, timeout in recorded if "tmux new-session" in command]
    assert launch_timeouts == [_START_AGENT_LAUNCH_TIMEOUT_SECONDS]


def test_execute_idempotent_command_raises_command_timeout_error_on_local_timeout(
    local_host: Host,
) -> None:
    """raise_on_timeout normalizes a local timeout into a loud CommandTimeoutError.

    Exercises the real local backend: a command that outlives its timeout is
    killed and, with raise_on_timeout=True, surfaces as CommandTimeoutError
    (a MngrError) rather than the default failed CommandResult. The default
    (raise_on_timeout=False) path is asserted too, to confirm existing callers
    still see success=False on a timeout.
    """
    # Default: a local timeout is reported as a failed result, not raised.
    result = local_host.execute_idempotent_command("sleep 10", timeout_seconds=1)
    assert result.success is False

    # Opt-in: the same timeout is raised loudly as CommandTimeoutError.
    with pytest.raises(CommandTimeoutError):
        local_host.execute_idempotent_command("sleep 10", timeout_seconds=1, raise_on_timeout=True)


def test_execute_stateful_command_runs_inside_a_host_exec_span(local_host: Host, collecting_profiler: None) -> None:
    result = local_host.execute_stateful_command("echo traced-73190")

    [span] = [event for event in drain_events() if event["ph"] == "X" and event["name"] == "host.exec"]
    assert result.success
    assert span["args"] == {"host_id": str(local_host.id), "provider": "local", "is_success": True}


def test_host_keeps_a_secret_bearing_command_and_its_parameters_out_of_the_logs(local_host: Host) -> None:
    """Neither the command body nor the env it resolved is traced inside the scope."""
    secret_command = "echo marker-27594"
    with capture_loguru(level="TRACE") as log_output:
        with commands_kept_out_of_logs("a script carrying a key"):
            result = local_host.execute_idempotent_command(secret_command, env={"SECRET_KEY": "marker-73160"})
    assert result.success
    logged = log_output.getvalue()
    assert "marker-27594" not in logged
    assert "marker-73160" not in logged
    assert f"<a script carrying a key, {len(secret_command)} bytes, not logged>" in logged


def test_a_timeout_error_names_the_stand_in_rather_than_the_command_it_withholds(local_host: Host) -> None:
    """The loud timeout error carries the command's text, so the scope has to reach it too."""
    secret_command = "echo marker-63108 >/dev/null && sleep 10"
    with commands_kept_out_of_logs("a script carrying a key"):
        with pytest.raises(CommandTimeoutError) as timeout_error:
            local_host.execute_idempotent_command(secret_command, timeout_seconds=1, raise_on_timeout=True)
    stand_in = f"<a script carrying a key, {len(secret_command)} bytes, not logged>"
    assert "marker-63108" not in str(timeout_error.value)
    assert stand_in in str(timeout_error.value)
    # The backend's own timeout error is chained onto this one, so a traceback render or a
    # Sentry report reaches it too -- it has to withhold the command just as loudly.
    cause = timeout_error.value.__cause__
    assert isinstance(cause, ProcessTimeoutError)
    assert "marker-63108" not in str(cause)
    assert cause.display_command == stand_in


class _FakeLockChannel:
    """Fake paramiko Channel for the SSH host-lock exec path.

    ``recv`` yields the acquired marker followed by the acquisition counter token so
    ``_wait_for_remote_lock_acquired`` returns it immediately; ``shutdown_write`` /
    ``close`` are counted so tests can assert the lock is released on exit, and
    ``closed`` reflects channel liveness for the reconnect-safety checks.
    """

    def __init__(self, *, token: int = 1) -> None:
        self.exec_command_call_count = 0
        self.shutdown_write_call_count = 0
        self.close_call_count = 0
        self.closed = False
        self._recv_chunks = [_LOCK_ACQUIRED_MARKER.encode() + f" {token}\n".encode()]
        self._recv_call_count = 0

    def exec_command(self, command: str) -> None:
        self.exec_command_call_count += 1

    def recv(self, size: int) -> bytes:
        idx = self._recv_call_count
        self._recv_call_count += 1
        if idx < len(self._recv_chunks):
            return self._recv_chunks[idx]
        return b""

    def shutdown_write(self) -> None:
        self.shutdown_write_call_count += 1

    def close(self) -> None:
        self.close_call_count += 1
        self.closed = True


class _FakeStalledHolderChannel:
    """Channel that accepts the exec but never answers the read, as a wedged sshd's would."""

    def __init__(self) -> None:
        self.timeout: float | None = None
        self.close_call_count = 0

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def exec_command(self, command: str) -> None:
        pass

    def recv(self, size: int) -> bytes:
        raise TimeoutError("timed out")

    def close(self) -> None:
        self.close_call_count += 1


class _FakeTransport:
    """Fake paramiko transport for testing."""

    def __init__(self, *, is_active: bool = True, open_session_results: list[object] | None = None) -> None:
        self._is_active = is_active
        self._open_session_results: list[object] = open_session_results if open_session_results is not None else []
        self.open_session_call_count = 0
        self.keepalive_interval: int | None = None
        self.sock: object = object()

    def is_active(self) -> bool:
        return self._is_active

    def set_keepalive(self, interval: int) -> None:
        self.keepalive_interval = interval

    def open_session(self, timeout: float | None = None) -> object:
        idx = self.open_session_call_count
        self.open_session_call_count += 1
        if idx < len(self._open_session_results):
            result = self._open_session_results[idx]
            if isinstance(result, Exception):
                raise result
            return result
        raise AssertionError("open_session called more times than configured")


class _BaseFakeSFTP:
    """Base class for fake SFTP clients used in tests."""

    def close(self) -> None:
        pass

    def stat(self, path: str) -> object:
        """Answer as a server does for a path it cannot describe.

        A read failure is classified by asking the server what the path is, so a
        fake standing in for one has to answer that question too; raising is the
        answer that leaves the original read error in place.
        """
        raise IOError(f"No such file: {path}")


class _FakeSSHClient:
    """Minimal fake paramiko SSHClient for testing the paramiko upload path."""

    def __init__(self, transport_return: object = None) -> None:
        self._transport = transport_return
        self.close_call_count = 0

    def get_transport(self) -> object:
        return self._transport

    def close(self) -> None:
        self.close_call_count += 1


class _FakeSSHConnector:
    """Minimal fake SSH connector with a client attribute."""

    def __init__(self, client: _FakeSSHClient | None = None) -> None:
        self.client = client


class _FakeHostWithSSH(_FakePyinfraHost):
    """Fake pyinfra host that has a connector with an SSH client."""

    def __init__(
        self,
        ssh_client: _FakeSSHClient | None = None,
        get_file_results: list[bool | Exception] | None = None,
        put_file_results: list[bool | Exception] | None = None,
        run_shell_command_results: list[tuple[bool, CommandOutput] | Exception] | None = None,
    ) -> None:
        super().__init__(
            get_file_results=get_file_results,
            put_file_results=put_file_results,
            run_shell_command_results=run_shell_command_results,
        )
        self.connector = _FakeSSHConnector(client=ssh_client)


def _create_host_with_custom_sftp(
    local_provider: LocalProviderInstance,
    sftp_factory: Callable[[], object],
) -> Host:
    """Create a Host that uses a custom SFTP client factory for testing paramiko paths.

    The sftp_factory callable is invoked each time _create_sftp_client is called,
    allowing tests to inject fake SFTP behavior without monkeypatching.
    """
    host, _ = _create_host_with_custom_sftp_and_fake(local_provider, sftp_factory)
    return host


def _create_host_with_custom_sftp_and_fake(
    local_provider: LocalProviderInstance,
    sftp_factory: Callable[[], object],
) -> tuple[Host, _FakeHostWithSSH]:
    """Like _create_host_with_custom_sftp but also returns the underlying fake pyinfra host.

    This is useful for tests that need to inspect the fake host's state
    (e.g. disconnect_call_count) after exercising the Host.
    """

    class _HostWithCustomSFTP(Host):
        def _create_sftp_client(self, transport: object) -> Any:
            return sftp_factory()

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithCustomSFTP(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )
    return host, fake


@pytest.mark.parametrize(
    "exception",
    [OSError("Socket is closed"), SSHException("SSH session not active"), EOFError()],
    ids=["socket-closed", "ssh-exception", "eof-error"],
)
def test_get_file_retries_on_transient_error_and_returns_result(
    local_provider: LocalProviderInstance,
    exception: Exception,
) -> None:
    """Transient SSH errors should be transparently retried on get_file."""
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise exception

    host = _create_host_with_custom_sftp(local_provider, _FailOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2


def test_get_file_raises_file_not_found_immediately_without_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """FileNotFoundError should propagate immediately without retrying."""

    class _NotFoundSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            raise IOError("No such file: /missing.txt")

    host = _create_host_with_custom_sftp(local_provider, _NotFoundSFTP)

    with pytest.raises(FileNotFoundError, match="File not found"):
        host._get_file("/missing.txt", io.BytesIO())


@pytest.mark.parametrize(
    "exception",
    [OSError("Socket is closed"), SSHException("SSH session not active"), EOFError()],
    ids=["socket-closed", "ssh-exception", "eof-error"],
)
def test_put_file_retries_on_transient_error_and_returns_result(
    local_provider: LocalProviderInstance,
    exception: Exception,
) -> None:
    """Transient SSH errors should be transparently retried on put_file."""
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise exception

    host = _create_host_with_custom_sftp(local_provider, _FailOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2


def test_get_file_reconnects_after_the_peer_resets_the_connection(
    local_provider: LocalProviderInstance,
) -> None:
    """A reset read is retried on a rebuilt connection, not on the one that was reset.

    Retrying is not enough on its own: ``_ensure_connected`` returns at once
    while pyinfra still believes it is connected, which after a reset it does.
    Without the disconnect every attempt re-reads over the same dead transport
    and the retry budget buys nothing. The shape a transport cached across a
    laptop sleep presents when it is next used.
    """
    call_count = 0

    class _ResetOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ConnectionResetError(54, "Connection reset by peer")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _ResetOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


def test_put_file_reconnects_after_the_peer_resets_the_connection(
    local_provider: LocalProviderInstance,
) -> None:
    """The write half of the same rule -- see the read test above for why the disconnect is the point."""
    call_count = 0

    class _ResetOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ConnectionResetError(54, "Connection reset by peer")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _ResetOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


# Length, type, request id, and data-length fields that precede the data in an SFTP DATA reply.
_SFTP_DATA_REPLY_HEADER_BYTES: Final[int] = 13


class _StallingSFTPServerChannel(Channel):
    """A channel with an SFTP server serving one file on its far end, for a real ``SFTPClient`` to read.

    With ``stall_offset_in_first_data_reply`` set, ``recv`` stops at that offset into the
    first DATA reply and raises ``socket.timeout`` once, as paramiko's ``Channel.recv`` does
    when its timeout elapses; the rest of the stream then arrives as if the stall had cleared.
    """

    def __init__(self, content: bytes, stall_offset_in_first_data_reply: int | None) -> None:
        super().__init__(0)
        self._content = content
        self._stall_offset = stall_offset_in_first_data_reply
        self._stall_at: int | None = None
        self._inbound = b""
        self._outbound = bytearray()
        self._delivered = 0
        self._condition = threading.Condition()
        self.timeout_count = 0

    def send(self, s: bytes | bytearray) -> int:
        with self._condition:
            self._inbound += s
            while len(self._inbound) >= 4:
                size = struct.unpack(">I", self._inbound[:4])[0]
                if len(self._inbound) < 4 + size:
                    break
                packet = self._inbound[4 : 4 + size]
                self._inbound = self._inbound[4 + size :]
                self._answer(packet[0], Message(packet[1:]))
            self._condition.notify_all()
        return len(s)

    def recv(self, nbytes: int) -> bytes:
        with self._condition:
            has_reply = self._condition.wait_for(lambda: self._delivered < len(self._outbound), timeout=5.0)
            assert has_reply, "the SFTP client waited for a reply the fake server never queued"
            if self._stall_at is not None and self._delivered >= self._stall_at:
                self._stall_at = None
                self.timeout_count += 1
                raise socket.timeout()
            end = len(self._outbound) if self._stall_at is None else self._stall_at
            chunk = bytes(self._outbound[self._delivered : min(end, self._delivered + nbytes)])
            self._delivered += len(chunk)
            return chunk

    def _answer(self, packet_type: int, request: Message) -> None:
        reply = Message()
        if packet_type == CMD_INIT:
            reply.add_int(3)
            self._queue_reply(CMD_VERSION, reply)
            return
        reply.add_int(request.get_int())
        if packet_type == CMD_STAT:
            reply.add_int(SFTPAttributes.FLAG_SIZE)
            reply.add_int64(len(self._content))
            self._queue_reply(CMD_ATTRS, reply)
        elif packet_type == CMD_OPEN:
            reply.add_string(b"handle")
            self._queue_reply(CMD_HANDLE, reply)
        elif packet_type == CMD_READ:
            request.get_binary()
            offset = request.get_int64()
            chunk = self._content[offset : offset + request.get_int()]
            if chunk:
                reply.add_string(chunk)
                reply_start = self._queue_reply(CMD_DATA, reply)
                if self._stall_offset is not None:
                    self._stall_at = reply_start + self._stall_offset
                    self._stall_offset = None
            else:
                self._queue_status_reply(reply, SFTP_EOF)
        elif packet_type == CMD_CLOSE:
            self._queue_status_reply(reply, SFTP_OK)
        else:
            raise AssertionError(f"unexpected SFTP request type {packet_type}")

    def _queue_status_reply(self, reply: Message, status_code: int) -> None:
        reply.add_int(status_code)
        reply.add_string("")
        reply.add_string("")
        self._queue_reply(CMD_STATUS, reply)

    def _queue_reply(self, packet_type: int, reply: Message) -> int:
        body = bytes([packet_type]) + reply.asbytes()
        reply_start = len(self._outbound)
        self._outbound += struct.pack(">I", len(body)) + body
        return reply_start


class _GetfoErrorRecordingSFTPClient(SFTPClient):
    """A real ``SFTPClient`` that records what each ``getfo`` raised."""

    def __init__(self, channel: _StallingSFTPServerChannel, getfo_errors_out: list[SFTPError | OSError]) -> None:
        super().__init__(channel)
        self._getfo_errors_out = getfo_errors_out

    def getfo(self, remotepath: str, fl: IO[bytes], *args: Any, **kwargs: Any) -> int:
        try:
            return super().getfo(remotepath, fl, *args, **kwargs)
        except (SFTPError, OSError) as e:
            self._getfo_errors_out.append(e)
            raise


def test_get_file_recovers_when_a_read_times_out_partway_through_an_sftp_reply(
    local_provider: LocalProviderInstance,
) -> None:
    """A read whose timeout fires mid-packet is retried on a fresh connection instead of escaping.

    paramiko reports that timeout as ``SFTPError("Garbage packet received")``, which is
    neither an ``OSError`` nor an ``SSHException``: closing the file reads the close reply
    from the middle of the interrupted packet, and that error replaces the timeout.
    """
    content = "".join(f'{{"event_id": "{uuid4().hex}"}}\n' for _ in range(40)).encode()
    stall_offset = _SFTP_DATA_REPLY_HEADER_BYTES + len(content) // 2
    channels: list[_StallingSFTPServerChannel] = []
    getfo_errors: list[SFTPError | OSError] = []

    def create_sftp_client() -> SFTPClient:
        channel = _StallingSFTPServerChannel(content, stall_offset if not channels else None)
        channels.append(channel)
        return _GetfoErrorRecordingSFTPClient(channel, getfo_errors)

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, create_sftp_client)
    output = io.BytesIO()
    result = host._get_file("/remote/events.jsonl", output)

    assert result is True
    assert output.getvalue() == content
    assert [channel.timeout_count for channel in channels] == [1, 0]
    assert [repr(error) for error in getfo_errors] == ["SFTPError('Garbage packet received')"]
    assert isinstance(getfo_errors[0].__context__, TimeoutError)
    assert fake.disconnect_call_count == 1


def test_get_file_resets_output_io_between_retry_attempts(
    local_provider: LocalProviderInstance,
) -> None:
    """Output IO should be seek(0)/truncate(0) before each retry to clear partial data."""
    io_sizes_at_call_time: list[int] = []

    class _PartialWriteThenSucceedSFTP(_BaseFakeSFTP):
        _call_count = 0

        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            self.__class__._call_count += 1
            if self.__class__._call_count == 1:
                fl.write(b"partial data")
                io_sizes_at_call_time.append(fl.tell())
                raise OSError("Socket is closed")
            io_sizes_at_call_time.append(fl.tell())

    host = _create_host_with_custom_sftp(local_provider, _PartialWriteThenSucceedSFTP)
    host._get_file("/remote/file.txt", io.BytesIO())

    # First call: partial write advanced position to 12, then socket closed
    # Second call: seek(0) + truncate(0) reset position to 0 before creating new SFTP
    assert io_sizes_at_call_time == [12, 0]


def test_put_file_resets_input_io_position_between_retry_attempts(
    local_provider: LocalProviderInstance,
) -> None:
    """Input IO should be seek(0) before each retry so the full content is re-read."""
    io_positions_at_call_time: list[int] = []

    class _PartialReadThenSucceedSFTP(_BaseFakeSFTP):
        _call_count = 0

        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            self.__class__._call_count += 1
            if self.__class__._call_count == 1:
                fl.read(5)
                io_positions_at_call_time.append(fl.tell())
                raise OSError("Socket is closed")
            io_positions_at_call_time.append(fl.tell())

    host = _create_host_with_custom_sftp(local_provider, _PartialReadThenSucceedSFTP)
    host._put_file(io.BytesIO(b"file content here"), "/remote/file.txt")

    # First call: partial read advanced position to 5, then socket closed
    # Second call: seek(0) reset position to 0 before creating new SFTP
    assert io_positions_at_call_time == [5, 0]


def test_get_file_channel_exception_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """ChannelException should retry without calling disconnect on the connector.

    When the server refuses to open a new channel (e.g. MaxSessions limit),
    the transport is still alive.  Disconnecting would kill other threads'
    in-flight SFTP operations on the shared transport.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ChannelException(2, "open failed")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 0


def test_put_file_channel_exception_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """ChannelException should retry without calling disconnect on the connector.

    When the server refuses to open a new channel (e.g. MaxSessions limit),
    the transport is still alive.  Disconnecting would kill other threads'
    in-flight SFTP operations on the shared transport.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ChannelException(2, "open failed")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 0


def test_get_file_ssh_exception_disconnects_before_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """Non-ChannelException SSHException should disconnect before retrying.

    This contrasts with ChannelException which should NOT disconnect.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise SSHException("SSH session not active")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


def test_put_file_ssh_exception_disconnects_before_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """Non-ChannelException SSHException should disconnect before retrying.

    This contrasts with ChannelException which should NOT disconnect.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise SSHException("SSH session not active")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


def test_put_file_propagates_non_socket_closed_os_error(
    local_provider: LocalProviderInstance,
) -> None:
    """Non-socket-closed OSErrors should propagate without retry."""

    class _PermissionDeniedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            raise OSError("Permission denied")

    host = _create_host_with_custom_sftp(local_provider, _PermissionDeniedSFTP)

    with pytest.raises(OSError, match="Permission denied"):
        host._put_file(io.BytesIO(b"content"), "/remote/file.txt")


def test_get_file_timeout_error_disconnects_before_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """TimeoutError (pyinfra/paramiko read timeout) should disconnect before retrying.

    ``TimeoutError`` is an ``OSError`` subclass on Python 3, so the inner
    retry handler must branch on it BEFORE the generic OSError branch --
    otherwise the file-not-found / socket-closed string-matches would run
    against the timeout exception, miss, and re-raise without disconnect,
    leaving the retry to reuse the same dead SSH channel.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("Timed out reading output")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


def test_put_file_timeout_error_disconnects_before_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """TimeoutError (pyinfra/paramiko write timeout) should disconnect before retrying.

    Parallel to ``test_get_file_timeout_error_disconnects_before_retry``;
    see that docstring for the ordering rationale.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("Timed out writing output")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 1


def test_get_file_wraps_timeout_error_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """After retries are exhausted, TimeoutError must be wrapped in HostConnectionError.

    Without an explicit TimeoutError branch in ``_get_file``'s outer
    handler, the post-retry timeout would fall into the generic OSError
    branch and re-raise as raw ``OSError`` (since "Socket is closed"
    won't match a timeout message), leaking the underlying class to
    callers.
    """

    class _HostWithImmediateTimeout(Host):
        def _get_file_with_transient_retry(
            self,
            remote_filename: str,
            filename_or_io: str | IO[bytes],
            remote_temp_filename: str | None = None,
            timeout_seconds: float | None = None,
        ) -> bool:
            raise TimeoutError("Timed out reading output")

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithImmediateTimeout(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="timed out while reading file"):
        host._get_file("/remote/file.txt", io.BytesIO())


def test_run_shell_command_wraps_a_surviving_reset_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """A reset that outlives the retries leaves as a domain error, like every other kind.

    Callers that isolate one unreachable host from many -- the mapreduce
    orchestrator launching an agent per task -- do so by catching ``MngrError``.
    A raw ``ConnectionResetError`` is not one, so it aborts the whole operation
    instead of failing the single host it describes.

    Exercised at the translation boundary rather than through the retry, like
    its ``outer_host_test.py`` sibling: the override replaces the very method
    ``retry_on_transient_ssh_error`` decorates, so what is asserted here is
    ``_run_shell_command``'s translation and not the retry budget. That the
    retry rebuilds the connection first is pinned by
    ``test_get_file_reconnects_after_the_peer_resets_the_connection``.
    """

    class _HostWithImmediateReset(Host):
        def _run_shell_command_with_transient_retry(
            self,
            command: StringCommand,
            pyinfra_kwargs: dict[str, Any],
        ) -> tuple[bool, CommandOutput]:
            raise ConnectionResetError(54, "Connection reset by peer")

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    host = _HostWithImmediateReset(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="closed while running command"):
        host._run_shell_command(StringCommand("true"))


def test_discover_agents_reads_a_remote_host_in_one_command_bounded_by_the_timeout(
    local_provider: LocalProviderInstance,
) -> None:
    """A remote host's agents come back from ONE command, and a per-host timeout bounds it.

    One round trip per agent is what made every command against a host with dozens of
    agents slow; an unbounded read is what leaves an abandoned discovery thread running forever.
    """
    agent_id = AgentId.generate()
    agent_data = {
        "id": str(agent_id),
        "name": "recorded-agent",
        "type": "claude",
        "work_dir": "/tmp/work",
    }
    recorded_timeouts: list[float | None] = []

    class _RecordingReadHost(Host):
        def execute_idempotent_command(
            self,
            command: str,
            user: str | None = None,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            timeout_seconds: float | None = None,
            raise_on_timeout: bool = False,
        ) -> CommandResult:
            recorded_timeouts.append(timeout_seconds)
            stdout = f"---MNGR_AGENT_DATA_FILE:{agent_id}/data.json\n{json.dumps(agent_data, indent=2)}\n"
            return CommandResult(stdout=stdout, stderr="", success=True)

        def _get_file(
            self,
            remote_filename: str,
            filename_or_io: str | IO[bytes],
            remote_temp_filename: str | None = None,
            timeout_seconds: float | None = None,
        ) -> bool:
            raise AssertionError("agent data must come from the one batched command, not per-file reads")

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _RecordingReadHost(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    refs = host.discover_agents(timeout_seconds=7.0)

    assert [ref.agent_id for ref in refs] == [agent_id]
    assert refs[0].certified_data == agent_data
    assert recorded_timeouts == [7.0]


def test_get_file_applies_timeout_to_sftp_channel(
    local_provider: LocalProviderInstance,
) -> None:
    """A bounded ``_get_file`` must set the SFTP channel's socket timeout, so a stalled transfer cannot hang forever."""
    recorded_settimeouts: list[float] = []
    file_contents = b'{"hello": "world"}'

    class _RecordingChannel:
        def settimeout(self, timeout_seconds: float) -> None:
            recorded_settimeouts.append(timeout_seconds)

    class _TimeoutRecordingSFTP(_BaseFakeSFTP):
        def get_channel(self) -> _RecordingChannel:
            return _RecordingChannel()

        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            fl.write(file_contents)

    host = _create_host_with_custom_sftp(local_provider, _TimeoutRecordingSFTP)

    output = io.BytesIO()
    host._get_file("/remote/data.json", output, timeout_seconds=7.0)

    assert output.getvalue() == file_contents
    assert recorded_settimeouts == [7.0]


def test_put_file_wraps_timeout_error_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """After retries are exhausted, TimeoutError must be wrapped in HostConnectionError.

    Parallel to ``test_get_file_wraps_timeout_error_in_host_connection_error``.
    """

    class _HostWithImmediateTimeout(Host):
        def _put_file_with_transient_retry(
            self,
            filename_or_io: str | IO[str] | IO[bytes],
            remote_filename: str,
            remote_temp_filename: str | None = None,
        ) -> bool:
            raise TimeoutError("Timed out writing output")

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithImmediateTimeout(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="timed out while writing file"):
        host._put_file(io.BytesIO(b"content"), "/remote/file.txt")


def test_get_paramiko_transport_raises_for_host_without_connector(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_paramiko_transport should raise when pyinfra host has no connector attribute."""
    fake = _FakePyinfraHost()
    host = _create_host_with_fake_connector(local_provider, fake)

    with pytest.raises(HostConnectionError, match="does not support SSH"):
        host._get_paramiko_transport()


@pytest.mark.parametrize("method", ["get", "put"])
def test_file_op_raises_for_remote_host_without_ssh_client(
    local_provider: LocalProviderInstance,
    method: str,
) -> None:
    """Non-local hosts without an SSH client should fail loudly, not silently deadlock."""
    fake = _FakePyinfraHost()
    host = _create_host_with_fake_connector(local_provider, fake)

    with pytest.raises(HostConnectionError):
        if method == "get":
            host._get_file("/remote/file.txt", io.BytesIO())
        else:
            host._put_file(io.BytesIO(b"content"), "/remote/file.txt")


@pytest.mark.parametrize("method", ["get", "put"])
def test_paramiko_raises_when_no_transport(
    local_provider: LocalProviderInstance,
    method: str,
) -> None:
    """_get/put_file_via_paramiko should raise HostConnectionError when transport is None."""
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=None))
    host = _create_host_with_fake_connector(local_provider, fake)

    with pytest.raises(HostConnectionError, match="No active SSH transport"):
        if method == "get":
            host._get_file_via_paramiko("/remote/file.txt", io.BytesIO())
        else:
            host._put_file_via_paramiko(io.BytesIO(b"content"), "/remote/file.txt")


def test_get_file_via_paramiko_downloads_successfully(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_file_via_paramiko should create a fresh SFTP channel and download."""

    class _FakeSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            fl.write(b"file contents")

    host = _create_host_with_custom_sftp(local_provider, _FakeSFTP)
    output = io.BytesIO()
    result = host._get_file_via_paramiko("/remote/file.txt", output)

    assert result is True
    assert output.getvalue() == b"file contents"


def test_get_file_via_paramiko_raises_file_not_found(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_file_via_paramiko should convert IOError to FileNotFoundError."""

    class _FakeSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            raise IOError("No such file")

    host = _create_host_with_custom_sftp(local_provider, _FakeSFTP)

    with pytest.raises(FileNotFoundError, match="File not found"):
        host._get_file_via_paramiko("/remote/missing.txt", io.BytesIO())


def test_get_paramiko_transport_succeeds_for_ssh_host(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_paramiko_transport should return the transport when available."""
    expected_transport = object()
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=expected_transport))
    host = _create_host_with_fake_connector(local_provider, fake)

    assert host._get_paramiko_transport() is expected_transport


def test_get_paramiko_transport_raises_when_client_is_none(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_paramiko_transport should raise when client is None."""
    fake = _FakeHostWithSSH(ssh_client=None)
    host = _create_host_with_fake_connector(local_provider, fake)

    with pytest.raises(HostConnectionError, match="does not support SSH"):
        host._get_paramiko_transport()


def test_get_paramiko_transport_raises_for_non_ssh_connector(
    local_provider: LocalProviderInstance,
) -> None:
    """_get_paramiko_transport should raise when connector has no client attribute."""

    class _FakeHostWithNonSSHConnector(_FakePyinfraHost):
        connector = object()

    fake = _FakeHostWithNonSSHConnector()
    host = _create_host_with_fake_connector(local_provider, fake)

    with pytest.raises(HostConnectionError, match="does not support SSH"):
        host._get_paramiko_transport()


def test_put_file_via_paramiko_uploads_via_fresh_sftp_channel(
    local_provider: LocalProviderInstance,
) -> None:
    """_put_file_via_paramiko should create a fresh SFTP channel and upload."""
    uploaded: dict[str, bytes] = {}

    class _FakeSFTP(_BaseFakeSFTP):
        def putfo(self, fl: io.BytesIO, remote_path: str) -> None:
            uploaded[remote_path] = fl.read()

    host = _create_host_with_custom_sftp(local_provider, _FakeSFTP)
    result = host._put_file_via_paramiko(io.BytesIO(b"hello world"), "/tmp/test.txt")

    assert result is True
    assert uploaded["/tmp/test.txt"] == b"hello world"


class _FakeExecChannel:
    """Fake paramiko session channel that records what an exec write sends it."""

    def __init__(
        self,
        transport: object,
        exit_code: int = 0,
        stderr: bytes = b"",
        exit_status_error: Exception | None = None,
        closes_after_bytes: int | None = None,
    ) -> None:
        """``closes_after_bytes`` makes the far side close the channel once that much stdin has been sent, as paramiko reports it."""
        self.transport = transport
        self.remote_chanid = 7
        self.sent = b""
        self.sendall_call_count = 0
        self.is_eof_sent = False
        self.is_closed = False
        self.is_closed_by_peer = False
        self._exit_code = exit_code
        self._stderr = stderr
        self._exit_status_error = exit_status_error
        self._closes_after_bytes = closes_after_bytes

    def settimeout(self, timeout: float | None) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sendall_call_count += 1
        if self._closes_after_bytes is not None and len(self.sent) >= self._closes_after_bytes:
            self.is_closed_by_peer = True
            raise OSError("Socket is closed")
        self.sent += data

    def exit_status_ready(self) -> bool:
        return self.is_closed_by_peer

    def shutdown_write(self) -> None:
        self.is_eof_sent = True

    def makefile(self, mode: str) -> IO[bytes]:
        return io.BytesIO(b"")

    def makefile_stderr(self, mode: str) -> IO[bytes]:
        return io.BytesIO(self._stderr)

    def recv_exit_status(self) -> int:
        if self._exit_status_error is not None:
            raise self._exit_status_error
        return self._exit_code

    def close(self) -> None:
        self.is_closed = True


class _FakeExecTransport(_FakeTransport):
    """Fake transport that hands out prepared exec channels and keeps the raw messages sent on it."""

    def __init__(self, *, is_active: bool = True) -> None:
        super().__init__(is_active=is_active, open_session_results=[])
        self.messages: list[Message] = []

    def add_channel(self, channel: _FakeExecChannel) -> None:
        self._open_session_results.append(channel)

    def _send_user_message(self, message: Message) -> None:
        self.messages.append(message)


def _create_host_with_exec_transport_and_fake(
    local_provider: LocalProviderInstance, transport: _FakeExecTransport
) -> tuple[Host, _FakeHostWithSSH]:
    """Create a Host whose SSH connection is backed by the given fake transport, along with its fake pyinfra host."""
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=transport))
    host = Host(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )
    return host, fake


def _create_host_with_exec_transport(local_provider: LocalProviderInstance, transport: _FakeExecTransport) -> Host:
    """Create a Host whose SSH connection is backed by the given fake transport."""
    host, _fake = _create_host_with_exec_transport_and_fake(local_provider, transport)
    return host


def _parse_exec_request(message: Message) -> tuple[int, str, bool, str]:
    """Decode a sent channel request into (channel id, request type, want_reply, command)."""
    parsed = Message(message.asbytes())
    assert parsed.get_byte() == cMSG_CHANNEL_REQUEST
    return parsed.get_int(), parsed.get_text(), parsed.get_boolean(), parsed.get_text()


def test_write_file_sends_the_command_and_the_bytes_on_one_exec_channel_without_waiting_for_the_exec_reply(
    local_provider: LocalProviderInstance,
) -> None:
    """The whole remote write is one channel: exec request with no reply asked, the bytes as stdin, then EOF."""
    transport = _FakeExecTransport()
    channel = _FakeExecChannel(transport)
    transport.add_channel(channel)
    host = _create_host_with_exec_transport(local_provider, transport)
    content = bytes(range(256))

    host.write_file(Path("/srv/app dir/config.json"), content, mode="0600", is_atomic=True)

    assert transport.open_session_call_count == 1
    (message,) = transport.messages
    channel_id, request_type, want_reply, command = _parse_exec_request(message)
    assert (channel_id, request_type, want_reply) == (7, "exec", False)
    shell, flag, chain = shlex.split(command)
    assert (shell, flag) == ("sh", "-c")
    assert chain.startswith("mkdir -p '/srv/app dir' && (umask 077 && cat > '/srv/app dir/.config.json.")
    assert "chmod 0600 '/srv/app dir/.config.json." in chain
    assert chain.endswith("'/srv/app dir/config.json'")
    assert channel.sent == content
    assert channel.is_eof_sent
    assert channel.is_closed


def test_write_file_raises_the_command_stderr_when_the_remote_write_fails(
    local_provider: LocalProviderInstance,
) -> None:
    """A non-zero exit surfaces as one structured error carrying what the command said."""
    transport = _FakeExecTransport()
    transport.add_channel(_FakeExecChannel(transport, exit_code=1, stderr=b"/srv/config.json: Is a directory\n"))
    host = _create_host_with_exec_transport(local_provider, transport)

    with pytest.raises(
        MngrError,
        match=r"^Failed to write file '/srv/config.json' on outer host .* \(exit 1\): /srv/config.json: Is a directory$",
    ):
        host.write_file(Path("/srv/config.json"), b"fresh", is_atomic=True)


def test_write_file_re_sends_the_bytes_when_a_transient_error_hits_the_exit_status(
    local_provider: LocalProviderInstance,
) -> None:
    """The retry unit is the whole write, so a replay opens a fresh channel and sends the content again."""
    transport = _FakeExecTransport()
    first = _FakeExecChannel(transport, exit_status_error=SSHException("Channel closed"))
    second = _FakeExecChannel(transport)
    transport.add_channel(first)
    transport.add_channel(second)
    host = _create_host_with_exec_transport(local_provider, transport)

    host.write_file(Path("/srv/config.json"), b"fresh")

    assert first.sent == b"fresh"
    assert first.is_closed
    assert second.sent == b"fresh"
    assert transport.open_session_call_count == 2


def test_write_file_sends_a_large_payload_in_bounded_chunks_that_arrive_whole_and_in_order(
    local_provider: LocalProviderInstance,
) -> None:
    """A big file goes out as many bounded sends (so paramiko never re-copies the whole remainder per packet), intact."""
    transport = _FakeExecTransport()
    channel = _FakeExecChannel(transport)
    transport.add_channel(channel)
    host = _create_host_with_exec_transport(local_provider, transport)
    content = bytes(range(256)) * (5 * 1024)

    host.write_file(Path("/srv/blob.bin"), content)

    assert channel.sent == content
    assert channel.sendall_call_count > 1


def test_write_file_retries_when_the_transport_died_before_the_command_reported_its_status(
    local_provider: LocalProviderInstance,
) -> None:
    """A channel closed by a dropped connection reads as a failed command; it is retried as a connection error."""
    transport = _FakeExecTransport(is_active=False)
    transport.add_channel(_FakeExecChannel(transport, exit_code=-1))
    transport.add_channel(_FakeExecChannel(transport))
    host, fake = _create_host_with_exec_transport_and_fake(local_provider, transport)

    host.write_file(Path("/srv/config.json"), b"fresh")

    assert transport.open_session_call_count == 2
    assert fake.disconnect_call_count == 1


def test_write_file_reports_a_command_that_exited_before_reading_all_of_its_stdin(
    local_provider: LocalProviderInstance,
) -> None:
    """A far side that fails before consuming the bytes closes the channel mid-send; its verdict wins over the send error."""
    transport = _FakeExecTransport()
    channel = _FakeExecChannel(
        transport,
        exit_code=1,
        stderr=b"mkdir: cannot create directory '/srv': Permission denied\n",
        closes_after_bytes=EXEC_WRITE_STDIN_CHUNK_BYTES,
    )
    transport.add_channel(channel)
    host, fake = _create_host_with_exec_transport_and_fake(local_provider, transport)
    content = bytes(range(256)) * (5 * 1024)

    with pytest.raises(MngrError, match=r"\(exit 1\): mkdir: cannot create directory '/srv': Permission denied$"):
        host.write_file(Path("/srv/blob.bin"), content)

    assert len(channel.sent) == EXEC_WRITE_STDIN_CHUNK_BYTES
    assert channel.is_closed
    assert transport.open_session_call_count == 1
    assert fake.disconnect_call_count == 0


def test_write_file_retries_when_the_channel_closes_mid_send_without_an_exit_status(
    local_provider: LocalProviderInstance,
) -> None:
    """A channel that closes without a status while the bytes are still going out is a dropped connection, not a verdict."""
    transport = _FakeExecTransport()
    first = _FakeExecChannel(transport, exit_code=-1, closes_after_bytes=EXEC_WRITE_STDIN_CHUNK_BYTES)
    second = _FakeExecChannel(transport)
    transport.add_channel(first)
    transport.add_channel(second)
    host, fake = _create_host_with_exec_transport_and_fake(local_provider, transport)
    content = bytes(range(256)) * (5 * 1024)

    host.write_file(Path("/srv/blob.bin"), content)

    assert first.is_closed
    assert second.sent == content
    assert transport.open_session_call_count == 2
    assert fake.disconnect_call_count == 1


def test_get_file_wraps_ssh_exception_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """SSHException should be wrapped in HostConnectionError.

    Overrides _get_file_with_transient_retry to raise SSHException directly
    (bypassing the retry decorator) so this test stays fast while still
    exercising _get_file's wrapping logic.
    """

    class _HostWithImmediateSSHFailure(Host):
        def _get_file_with_transient_retry(
            self,
            remote_filename: str,
            filename_or_io: str | IO[bytes],
            remote_temp_filename: str | None = None,
            timeout_seconds: float | None = None,
        ) -> bool:
            raise SSHException("connection lost")

    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=_FakeTransport()))
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithImmediateSSHFailure(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="Could not read file"):
        host._get_file("/remote/file.txt", io.BytesIO())


def test_get_file_channel_closed_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """SSHException("Channel closed.") should retry without calling disconnect.

    "Channel closed" means a specific channel died, not the whole transport.
    Disconnecting would kill other threads' in-flight operations.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise SSHException("Channel closed.")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._get_file("/remote/file.txt", io.BytesIO())

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 0


def test_put_file_channel_closed_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """SSHException("Channel closed.") should retry without calling disconnect.

    "Channel closed" means a specific channel died, not the whole transport.
    Disconnecting would kill other threads' in-flight operations.
    """
    call_count = 0

    class _FailOnceThenSucceedSFTP(_BaseFakeSFTP):
        def putfo(self, fl: IO[bytes], remote_path: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise SSHException("Channel closed.")

    host, fake = _create_host_with_custom_sftp_and_fake(local_provider, _FailOnceThenSucceedSFTP)
    result = host._put_file(io.BytesIO(b"content"), "/remote/file.txt")

    assert result is True
    assert call_count == 2
    assert fake.disconnect_call_count == 0


@pytest.mark.parametrize(
    "exception",
    [OSError("Socket is closed"), SSHException("SSH session not active"), EOFError()],
    ids=["socket-closed", "ssh-exception", "eof-error"],
)
def test_run_shell_command_retries_on_transient_error(
    local_provider: LocalProviderInstance,
    exception: Exception,
) -> None:
    """Transient SSH errors should be transparently retried on _run_shell_command."""
    ok_result = (True, CommandOutput([]))
    fake = _FakePyinfraHost(run_shell_command_results=[exception, ok_result])
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("echo hello"))

    assert success is True
    assert fake._run_shell_command_call_count == 2


def test_run_shell_command_channel_exception_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """ChannelException should retry without calling disconnect on the connector."""
    ok_result = (True, CommandOutput([]))
    fake = _FakePyinfraHost(run_shell_command_results=[ChannelException(2, "open failed"), ok_result])
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("echo hello"))

    assert success is True
    assert fake._run_shell_command_call_count == 2
    assert fake.disconnect_call_count == 0


def test_run_shell_command_channel_closed_retries_without_disconnect(
    local_provider: LocalProviderInstance,
) -> None:
    """SSHException("Channel closed.") should retry without calling disconnect.

    "Channel closed" means a specific channel died, not the whole transport.
    Disconnecting would kill other threads' in-flight operations.
    """
    ok_result = (True, CommandOutput([]))
    fake = _FakePyinfraHost(run_shell_command_results=[SSHException("Channel closed."), ok_result])
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("echo hello"))

    assert success is True
    assert fake._run_shell_command_call_count == 2
    assert fake.disconnect_call_count == 0


def test_run_shell_command_ssh_exception_disconnects_before_retry(
    local_provider: LocalProviderInstance,
) -> None:
    """Non-ChannelException, non-channel-closed SSHException should disconnect before retrying."""
    ok_result = (True, CommandOutput([]))
    fake = _FakePyinfraHost(run_shell_command_results=[SSHException("SSH session not active"), ok_result])
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("echo hello"))

    assert success is True
    assert fake._run_shell_command_call_count == 2
    assert fake.disconnect_call_count == 1


def test_run_shell_command_retries_on_dead_transport_ghost_failure(
    local_provider: LocalProviderInstance,
) -> None:
    """When run_shell_command returns (False, output) and the SSH transport is dead, retry.

    This happens when another thread disconnects the shared SSH connection:
    paramiko's recv_exit_status() returns -1 for the dead channel, and pyinfra
    returns (False, empty_output) without raising an exception.
    """
    dead_transport = _FakeTransport(is_active=False)
    ok_result = (True, CommandOutput([]))
    # First call: command "fails" (exit -1 from dead channel) with dead transport.
    # Second call: command succeeds after retry reconnects.
    ghost_failure = (False, CommandOutput([]))
    fake = _FakeHostWithSSH(
        ssh_client=_FakeSSHClient(transport_return=dead_transport),
        run_shell_command_results=[ghost_failure, ok_result],
    )
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("mkdir -p /some/dir"))

    assert success is True
    assert fake._run_shell_command_call_count == 2
    assert fake.disconnect_call_count >= 1


def test_run_shell_command_does_not_retry_real_failure_with_live_transport(
    local_provider: LocalProviderInstance,
) -> None:
    """When run_shell_command returns (False, output) but the transport is alive, do not retry.

    This is a genuine command failure (e.g. permission denied), not a ghost failure.
    """
    live_transport = _FakeTransport(is_active=True)
    real_failure = (False, CommandOutput([]))
    fake = _FakeHostWithSSH(
        ssh_client=_FakeSSHClient(transport_return=live_transport),
        run_shell_command_results=[real_failure],
    )
    host = _create_host_with_fake_connector(local_provider, fake)

    success, _ = host._run_shell_command(StringCommand("false"))

    assert success is False
    assert fake._run_shell_command_call_count == 1
    assert fake.disconnect_call_count == 0


def test_run_shell_command_wraps_ssh_exception_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """After all retries are exhausted, SSHException should be wrapped in HostConnectionError."""

    class _HostWithImmediateSSHFailure(Host):
        def _run_shell_command_with_transient_retry(
            self,
            command: StringCommand,
            pyinfra_kwargs: dict[str, Any],
        ) -> tuple[bool, CommandOutput]:
            raise SSHException("connection lost")

    fake = _FakePyinfraHost()
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithImmediateSSHFailure(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="Could not execute command"):
        host._run_shell_command(StringCommand("echo hello"))


def test_run_shell_command_wraps_timeout_error_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """After all retries are exhausted, TimeoutError must be wrapped in HostConnectionError.

    ``TimeoutError`` is an ``OSError`` subclass on Python 3, so the outer
    handler's ordering matters: the TimeoutError branch must precede the
    narrow "Socket is closed" OSError check, otherwise post-retry timeouts
    leak to callers as raw ``OSError`` rather than the structured
    ``HostConnectionError`` wrapper.
    """
    host = _create_host_of_class_with_fake_connector(local_provider, _FakePyinfraHost(), _HostWithImmediateTimeout)

    with pytest.raises(HostConnectionError, match="timed out reading output"):
        host._run_shell_command(StringCommand("echo hello"))


def test_execute_idempotent_command_raises_command_timeout_error_on_remote_timeout(
    local_provider: LocalProviderInstance,
) -> None:
    """raise_on_timeout normalizes a post-retry remote (SSH) timeout into CommandTimeoutError.

    Regression guard: the SSH path folds a post-retry ``TimeoutError`` into
    ``HostConnectionError`` with the other connection failures, which used to happen
    even for opt-in callers -- so the start path's "launch timed out" and "session
    probe timed out" handlers never fired on remote hosts. The default path must keep
    reporting the timeout as a ``HostConnectionError``.
    """
    host = _create_host_of_class_with_fake_connector(local_provider, _FakePyinfraHost(), _HostWithImmediateTimeout)

    with pytest.raises(CommandTimeoutError, match="Command timed out after 5.0s: echo hello"):
        host.execute_idempotent_command("echo hello", timeout_seconds=5.0, raise_on_timeout=True)

    with pytest.raises(HostConnectionError, match="timed out reading output"):
        host.execute_idempotent_command("echo hello", timeout_seconds=5.0)


# Tests for disconnect / _close_paramiko_client


def test_connecting_sets_transport_keepalives(
    local_provider: LocalProviderInstance,
) -> None:
    """Every transport mngr builds gets keepalives, set at the _ensure_connected chokepoint.

    Without them a connection whose network path dies silently leaves any blocked
    reader waiting forever: paramiko generates no traffic of its own, so TCP never
    has a write to fail on.
    """
    transport = _FakeTransport()
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=transport))
    fake.connected = False
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = Host(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    host._ensure_connected()

    assert transport.keepalive_interval == SSH_KEEPALIVE_INTERVAL_SECONDS


def test_disconnect_closes_paramiko_client(
    local_provider: LocalProviderInstance,
) -> None:
    """Host.disconnect() must call close() on the underlying paramiko SSH client.

    pyinfra's disconnect() only clears its SFTP cache and sets connected=False.
    It does not close the paramiko SSHClient, which would leak the TCP socket.
    """
    ssh_client = _FakeSSHClient(transport_return=_FakeTransport())
    fake = _FakeHostWithSSH(ssh_client=ssh_client)
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = Host(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    host.disconnect()

    assert ssh_client.close_call_count == 1


def test_disconnect_is_safe_without_paramiko_client(
    local_provider: LocalProviderInstance,
) -> None:
    """Host.disconnect() must not raise when the pyinfra host has no SSH client."""
    fake = _FakeHostWithSSH(ssh_client=None)
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = Host(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    # Should not raise
    host.disconnect()


# Tests for _format_env_file


def test_format_env_file_simple_values() -> None:
    """Simple values without special characters should be unquoted."""
    result = _format_env_file({"KEY": "value", "FOO": "bar"})
    assert "KEY=value" in result
    assert "FOO=bar" in result
    assert result.endswith("\n")


def test_format_env_file_leaves_variable_references_unquoted() -> None:
    """A value may reference an earlier variable; sourcing the file must expand it, so it stays unquoted."""
    result = _format_env_file({"MNGR_AGENT_NAME": "agent-1", "VENV": "${HOME}/venvs/${MNGR_AGENT_NAME}"})
    assert "VENV=${HOME}/venvs/${MNGR_AGENT_NAME}\n" in result


def test_format_env_file_quotes_values_with_spaces() -> None:
    """Values with spaces should be double-quoted."""
    result = _format_env_file({"MSG": "hello world"})
    assert 'MSG="hello world"' in result


def test_format_env_file_escapes_double_quotes() -> None:
    """Values containing double quotes should have them escaped."""
    result = _format_env_file({"MSG": 'say "hello"'})
    assert r'MSG="say \"hello\""' in result


def test_format_env_file_quotes_values_with_single_quotes() -> None:
    """Values with single quotes should be double-quoted."""
    result = _format_env_file({"MSG": "it's fine"})
    assert """MSG="it's fine\"""" in result


def test_format_env_file_quotes_values_with_newlines() -> None:
    """Values with newlines should be double-quoted."""
    result = _format_env_file({"MSG": "line1\nline2"})
    assert 'MSG="line1\nline2"' in result


def test_format_env_file_empty_dict() -> None:
    """Empty dict should produce just a newline."""
    result = _format_env_file({})
    assert result == "\n"


# Tests for Host environment methods (local host)


def test_host_get_env_vars_returns_empty_when_not_set(
    local_host: Host,
) -> None:
    """get_env_vars should return {} when no env file exists."""
    host = local_host
    assert host.get_env_vars() == {}


def test_host_set_and_get_env_vars(
    local_host: Host,
) -> None:
    """set_env_vars and get_env_vars should round-trip correctly."""
    host = local_host
    env = {"API_KEY": "secret", "DEBUG": "true"}
    host.set_env_vars(env)

    result = host.get_env_vars()
    assert result == env


def test_host_get_env_var_returns_value(
    local_host: Host,
) -> None:
    """get_env_var should return a specific env variable."""
    host = local_host
    host.set_env_vars({"FOO": "bar", "BAZ": "qux"})
    assert host.get_env_var("FOO") == "bar"
    assert host.get_env_var("NONEXISTENT") is None


def test_host_set_env_var_adds_to_existing(
    local_host: Host,
) -> None:
    """set_env_var should add a variable without clobbering existing ones."""
    host = local_host
    host.set_env_vars({"EXISTING": "value"})
    host.set_env_var("NEW_KEY", "new_value")

    assert host.get_env_var("EXISTING") == "value"
    assert host.get_env_var("NEW_KEY") == "new_value"


# Tests for Host activity methods


def test_host_record_and_get_boot_activity(
    local_host: Host,
) -> None:
    """record_activity BOOT should write a file and get_reported_activity_time should read its mtime."""
    host = local_host
    # create_host already records BOOT activity, so it should be present
    result = host.get_reported_activity_time(ActivitySource.BOOT)
    assert result is not None

    # Record again and verify the timestamp is still present
    host.record_activity(ActivitySource.BOOT)
    new_result = host.get_reported_activity_time(ActivitySource.BOOT)
    assert new_result is not None


def test_host_record_activity_rejects_non_boot(
    local_host: Host,
) -> None:
    """record_activity should reject non-BOOT activity types on a host."""
    host = local_host
    with pytest.raises(InvalidActivityTypeError, match="Only BOOT"):
        host.record_activity(ActivitySource.USER)


def test_host_get_reported_activity_content_returns_json(
    local_host: Host,
) -> None:
    """get_reported_activity_content should return JSON string with expected fields."""
    host = local_host
    host.record_activity(ActivitySource.BOOT)
    content = host.get_reported_activity_content(ActivitySource.BOOT)
    assert content is not None
    data = json.loads(content)
    assert "time" in data
    assert "host_id" in data


def test_host_get_reported_activity_content_returns_none_for_non_boot_type(
    local_host: Host,
) -> None:
    """get_reported_activity_content should return None for activity types not yet recorded."""
    host = local_host
    # SSH activity is not recorded by create_host, so it should be None
    assert host.get_reported_activity_content(ActivitySource.SSH) is None


# Tests for Host.get_name()


def test_host_get_connector_host_name_strips_at_prefix_for_local_host(
    local_host: Host,
) -> None:
    """get_connector_host_name() should strip pyinfra's internal '@' prefix from local host names."""
    assert local_host.get_connector_host_name() == HostName("local")


def test_host_get_name_returns_host_name(
    local_host: Host,
) -> None:
    """get_name() returns the explicit host_name supplied at Host construction.

    The local provider passes the name its host record carries ("localhost"
    until a record is written, as here) rather than relying on the pyinfra
    connector's "@local" string.
    """
    assert local_host.get_name() == HostName(LOCAL_HOST_NAME)


# Tests for Host certified data methods


def test_host_get_certified_data_returns_defaults_when_no_file(
    local_host: Host,
) -> None:
    """get_certified_data should return defaults when data.json doesn't exist."""
    host = local_host
    data = host.get_certified_data()
    assert data.host_id == str(host.id)
    assert data.host_name == LOCAL_HOST_NAME


def test_host_set_and_get_certified_data(
    local_host: Host,
) -> None:
    """set_certified_data and get_certified_data should round-trip correctly."""
    host = local_host
    initial_data = host.get_certified_data()
    host.set_certified_data(initial_data)

    result = host.get_certified_data()
    assert result.host_id == initial_data.host_id
    assert result.host_name == initial_data.host_name


# Tests for Host plugin data methods


def test_host_set_and_get_plugin_data(
    local_host: Host,
) -> None:
    """set_plugin_data and get_plugin_data should round-trip via certified data."""
    host = local_host
    plugin_data = {"key1": "value1", "nested": {"a": 1}}
    host.set_plugin_data("my-plugin", plugin_data)

    # Plugin data is stored in certified_data.plugin
    certified = host.get_certified_data()
    assert "my-plugin" in certified.plugin
    assert certified.plugin["my-plugin"] == plugin_data


# Tests for Host reported plugin state files


def test_host_set_and_get_reported_plugin_state_file(
    local_host: Host,
) -> None:
    """set_reported_plugin_state_file_data and get should round-trip."""
    host = local_host
    host.set_reported_plugin_state_file_data("test-plugin", "config.json", '{"hello": "world"}')
    result = host.get_reported_plugin_state_file_data("test-plugin", "config.json")
    assert result == '{"hello": "world"}'


def test_host_get_reported_plugin_state_files_returns_empty_when_no_dir(
    local_host: Host,
) -> None:
    """get_reported_plugin_state_files should return [] when no plugin dir exists."""
    host = local_host
    assert host.get_reported_plugin_state_files("nonexistent-plugin") == []


def test_host_get_reported_plugin_state_files_lists_files(
    local_host: Host,
) -> None:
    """get_reported_plugin_state_files should list all files for a plugin."""
    host = local_host
    host.set_reported_plugin_state_file_data("test-plugin", "file1.txt", "content1")
    host.set_reported_plugin_state_file_data("test-plugin", "file2.json", "content2")

    result = sorted(host.get_reported_plugin_state_files("test-plugin"))
    assert result == ["file1.txt", "file2.json"]


# Tests for Host generated work dir tracking


def test_host_add_and_check_generated_work_dir(
    local_host: Host,
) -> None:
    """_add_generated_work_dir and _is_generated_work_dir should track correctly."""
    host = local_host
    work_dir = Path("/tmp/test-workdir")
    assert host._is_generated_work_dir(work_dir) is False

    host._add_generated_work_dir(work_dir)
    assert host._is_generated_work_dir(work_dir) is True


def test_host_remove_generated_work_dir(
    local_host: Host,
) -> None:
    """_remove_generated_work_dir should remove the tracked directory."""
    host = local_host
    work_dir = Path("/tmp/test-workdir")
    host._add_generated_work_dir(work_dir)
    assert host._is_generated_work_dir(work_dir) is True

    host._remove_generated_work_dir(work_dir)
    assert host._is_generated_work_dir(work_dir) is False


# Tests for Host lock methods


def test_host_is_lock_held_returns_false_when_no_lock_file(
    local_host: Host,
) -> None:
    """is_lock_held should return False when no lock file exists."""
    host = local_host
    assert host.is_lock_held() is False


def test_host_lock_cooperatively_acquires_and_releases(
    local_host: Host,
) -> None:
    """lock_cooperatively should acquire and release the lock."""
    host = local_host
    with host.lock_cooperatively(timeout_seconds=5.0):
        assert host.is_lock_held() is True

    # After exiting the context, the lock should be released
    assert host.is_lock_held() is False


def test_build_remote_lock_command_blocking_holds_flock_until_stdin_closes() -> None:
    """The blocking remote lock command must be valid shell, flock the path, and signal acquisition."""
    cmd = _build_remote_lock_command(Path("/mngr/host_lock"), timeout_seconds=None)
    assert subprocess.run(["sh", "-n", "-c", cmd], capture_output=True).returncode == 0
    assert "flock 9" in cmd
    assert "/mngr/host_lock" in cmd
    assert _LOCK_ACQUIRED_MARKER in cmd
    # It must increment the acquisition counter beside the lock file, under the flock.
    assert "/mngr/host_lock.generation" in cmd
    # It must wait on stdin (so closing the channel releases the lock).
    assert "read" in cmd


def test_build_remote_lock_command_with_timeout_uses_flock_wait() -> None:
    """A bounded remote lock command must use ``flock -w`` and emit the timeout marker."""
    cmd = _build_remote_lock_command(Path("/mngr/host_lock"), timeout_seconds=12.0)
    assert subprocess.run(["sh", "-n", "-c", cmd], capture_output=True).returncode == 0
    assert "flock -w 12 9" in cmd
    assert _LOCK_ACQUIRED_MARKER in cmd
    assert _LOCK_TIMED_OUT_MARKER in cmd


def test_generation_increment_fragment_increments_and_reports_counter() -> None:
    """The increment fragment must read-modify-write the counter file and report the new value in ``$gen``.

    Exercised directly (rather than via the full lock command) because ``flock`` is
    Linux-only and absent on macOS; the increment arithmetic itself is portable.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        generation_file_path = Path(temp_dir) / "host_lock.generation"
        fragment = _build_generation_increment_fragment(shlex.quote(str(generation_file_path)))
        script = f"{fragment} && printf '%s' \"$gen\""
        first = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        assert first.returncode == 0, first.stderr
        assert first.stdout == "1"
        assert generation_file_path.read_text().strip() == "1"
        # A second run observes the counter advance to 2 (monotonic).
        second = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        assert second.stdout == "2"
        assert generation_file_path.read_text().strip() == "2"


def test_host_lock_cooperatively_acquires_and_releases_blocking(
    local_host: Host,
) -> None:
    """lock_cooperatively with an indefinite timeout should acquire and release the lock."""
    host = local_host
    with host.lock_cooperatively(timeout_seconds=None):
        assert host.is_lock_held() is True
    # The lock file persists (stable inode) but is no longer held.
    assert (host.host_dir / "host_lock").exists()
    assert host.is_lock_held() is False


def test_hold_remote_host_lock_retries_transient_ssh_error_and_reconnects(
    local_provider: LocalProviderInstance,
) -> None:
    """A dropped connection during lock acquisition should disconnect, reconnect, and retry.

    Reproduces the CI failure where a mapper host's SSH transport died
    ("Connection reset by peer" -> "SSH session not active"): the first
    ``open_session`` raises, we disconnect so the retry rebuilds the connection,
    and the second attempt acquires the lock.
    """
    channel = _FakeLockChannel()
    transport = _FakeTransport(open_session_results=[SSHException("SSH session not active"), channel])
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=transport))
    host = _create_host_with_fake_connector(local_provider, fake)

    with host.lock_cooperatively(timeout_seconds=None):
        pass

    assert transport.open_session_call_count == 2
    assert fake.disconnect_call_count == 1
    # The acquired channel is released (EOF + close) when the block exits.
    assert channel.shutdown_write_call_count == 1
    assert channel.close_call_count == 1


@pytest.mark.allow_warnings(match=r"^Detached host-lock holder did not confirm launch")
def test_detached_lock_holder_launch_gives_up_when_the_channel_stalls(
    local_provider: LocalProviderInstance,
) -> None:
    """A wedged sshd must not hang the detached lock holder's launch confirmation.

    The confirmation is one round trip on a healthy host, so the read is bounded
    and a stall degrades to the same tolerated "did not confirm launch" outcome
    as a channel that closes early -- the retain flag is a debugging aid, not a
    reason to block forever.
    """
    channel = _FakeStalledHolderChannel()
    transport = _FakeTransport(open_session_results=[channel])
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=transport))
    host = _create_host_with_fake_connector(local_provider, fake)

    host._launch_detached_lock_holder(host.host_dir / "host_lock")

    assert channel.timeout == SSH_CHANNEL_OPEN_TIMEOUT_SECONDS
    assert channel.close_call_count == 1


def test_hold_remote_host_lock_wraps_persistent_ssh_error_in_host_connection_error(
    local_provider: LocalProviderInstance,
) -> None:
    """A lock-acquisition SSH error that survives the retries must surface as HostConnectionError.

    Wrapping the raw paramiko ``SSHException`` in an ``MngrError`` subclass is what
    lets a many-host caller (the mapreduce orchestrator) isolate one unreachable
    host instead of crashing the whole run. ``_open_remote_lock_channel`` is
    overridden to raise immediately so the test does not pay the real retry backoff.
    """

    class _HostWithImmediateLockSSHFailure(Host):
        def _open_remote_lock_channel(
            self, lock_file_path: Path, timeout_seconds: float | None
        ) -> tuple[Channel, int]:
            raise SSHException("SSH session not active")

    fake = _FakePyinfraHost()
    connector = PyinfraConnector(cast(PyinfraHost, fake))
    host = _HostWithImmediateLockSSHFailure(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="Could not acquire host lock"):
        with host.lock_cooperatively(timeout_seconds=None):
            pass


# Reconnect-safety for a held remote host lock (acquisition counter)


def _make_locked_remote_host(
    local_provider: LocalProviderInstance,
    *,
    held_token: int,
    # Values served, in order, to execute_idempotent_command (i.e. the counter reads).
    counter_reads: list[str],
    reacquire_open_session_results: list[object] | None = None,
    is_held_channel_closed: bool = False,
    is_transport_active: bool = True,
) -> tuple[Host, _FakeLockChannel, _FakeTransport]:
    """Build a remote Host that already holds a cooperative lock at ``held_token``.

    ``execute_idempotent_command`` is overridden to serve the canned ``counter_reads``
    (the generation-file reads), so tests drive the reconnect-safety paths without the
    full command-output plumbing. ``reacquire_open_session_results`` feed the fake
    transport's ``open_session`` for the authoritative re-acquire.
    """
    counter_read_state = {"index": 0}

    class _LockedRemoteHost(Host):
        def execute_idempotent_command(
            self,
            command: str,
            user: str | None = None,
            cwd: Path | None = None,
            env: Any = None,
            timeout_seconds: float | None = None,
            raise_on_timeout: bool = False,
        ) -> CommandResult:
            index = counter_read_state["index"]
            counter_read_state["index"] += 1
            stdout = counter_reads[index] if index < len(counter_reads) else "MISSING"
            return CommandResult(stdout=stdout + "\n", stderr="", success=True)

    transport = _FakeTransport(
        is_active=is_transport_active,
        open_session_results=reacquire_open_session_results if reacquire_open_session_results is not None else [],
    )
    fake = _FakeHostWithSSH(ssh_client=_FakeSSHClient(transport_return=transport))
    host = _LockedRemoteHost(
        id=HostId.generate(),
        host_name=HostName("test"),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
    )
    held_channel = _FakeLockChannel(token=held_token)
    held_channel.closed = is_held_channel_closed
    host._active_lock = ActiveRemoteLock(
        lock_file_path=Path("/mngr/host_lock"),
        generation_file_path=Path("/mngr/host_lock.generation"),
        token=held_token,
        channel=cast(Channel, held_channel),
    )
    return host, held_channel, transport


def test_parse_acquired_generation_token_reads_full_line_only() -> None:
    """The token parser must return the integer only once the marker line's newline has arrived."""
    marker = _LOCK_ACQUIRED_MARKER.encode()
    assert _parse_acquired_generation_token(marker + b" 7\n") == 7
    # Marker present but the terminating newline (and possibly more digits) not yet received.
    assert _parse_acquired_generation_token(marker + b" 7") is None
    assert _parse_acquired_generation_token(b"no marker yet") is None
    with pytest.raises(HostError, match="malformed acquisition token"):
        _parse_acquired_generation_token(marker + b" notanumber\n")


def test_reacquire_and_verify_lock_continues_when_uncontended(
    local_provider: LocalProviderInstance,
) -> None:
    """An uncontended reconnect re-acquires (counter token+1) and transparently continues."""
    reacquired_channel = _FakeLockChannel(token=6)
    host, _held, _transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["5"],
        reacquire_open_session_results=[reacquired_channel],
    )
    host._reacquire_and_verify_lock()
    assert host._active_lock is not None
    assert host._active_lock.token == 6
    # The freshly-acquired channel replaces the dead one.
    assert host._active_lock.channel is reacquired_channel


def test_reacquire_and_verify_lock_raises_when_another_actor_acquired(
    local_provider: LocalProviderInstance,
) -> None:
    """A reconnect where the counter jumped by more than one (token+2) must raise LockLostError."""
    reacquired_channel = _FakeLockChannel(token=7)
    host, _held, _transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["5"],
        reacquire_open_session_results=[reacquired_channel],
    )
    with pytest.raises(LockLostError):
        host._reacquire_and_verify_lock()
    # The newly-opened channel is closed rather than leaked.
    assert reacquired_channel.close_call_count == 1


def test_reacquire_and_verify_lock_fast_fails_without_blocking_when_counter_advanced(
    local_provider: LocalProviderInstance,
) -> None:
    """When the counter is already advanced on reconnect, fast-fail without a blocking re-acquire."""
    host, _held, transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["8"],
        reacquire_open_session_results=[],
    )
    with pytest.raises(LockLostError):
        host._reacquire_and_verify_lock()
    # The blocking re-acquire (open_session) must not run behind the current holder.
    assert transport.open_session_call_count == 0


def test_reverify_lock_if_channel_died_reacquires_on_dead_channel(
    local_provider: LocalProviderInstance,
) -> None:
    """An independently-dead lock channel (transport alive) triggers re-acquire-and-verify."""
    reacquired_channel = _FakeLockChannel(token=6)
    host, _held, _transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["5"],
        reacquire_open_session_results=[reacquired_channel],
        is_held_channel_closed=True,
    )
    host._reverify_lock_if_channel_died()
    assert host._active_lock is not None
    assert host._active_lock.token == 6


def test_reverify_lock_if_channel_died_is_noop_when_channel_live(
    local_provider: LocalProviderInstance,
) -> None:
    """A live lock channel on an active transport needs no re-acquire."""
    host, _held, transport = _make_locked_remote_host(local_provider, held_token=5, counter_reads=[])
    host._reverify_lock_if_channel_died()
    assert host._active_lock is not None
    assert host._active_lock.token == 5
    assert transport.open_session_call_count == 0


def test_release_backstop_is_cheap_when_channel_live(
    local_provider: LocalProviderInstance,
) -> None:
    """The release backstop returns without a remote read when the lock channel is still live."""
    host, _held, transport = _make_locked_remote_host(local_provider, held_token=5, counter_reads=[])
    host._verify_lock_still_held_at_release()
    # A live channel means no counter read is needed; open_session is untouched.
    assert transport.open_session_call_count == 0


def test_release_backstop_passes_on_uncontended_loss(
    local_provider: LocalProviderInstance,
) -> None:
    """A momentary loss with an unchanged counter (no intervening acquisition) is safe at release."""
    host, _held, _transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["5"],
        is_held_channel_closed=True,
    )
    host._verify_lock_still_held_at_release()


def test_release_backstop_raises_when_lock_lost(
    local_provider: LocalProviderInstance,
) -> None:
    """A dead lock channel plus an advanced counter must raise LockLostError at release."""
    host, _held, _transport = _make_locked_remote_host(
        local_provider,
        held_token=5,
        counter_reads=["6"],
        is_held_channel_closed=True,
    )
    with pytest.raises(LockLostError):
        host._verify_lock_still_held_at_release()


def test_disconnect_for_retry_preserves_live_transport_while_locked(
    local_provider: LocalProviderInstance,
) -> None:
    """While holding the lock, a still-active transport must not be torn down on retry."""
    host, _held, _transport = _make_locked_remote_host(local_provider, held_token=5, counter_reads=[])
    host._disconnect_for_retry()
    assert cast(_FakeHostWithSSH, host.connector.host).disconnect_call_count == 0


def test_disconnect_for_retry_disconnects_dead_transport_while_locked(
    local_provider: LocalProviderInstance,
) -> None:
    """A confirmed-dead transport is disconnected even while locked (its reconnect re-verifies)."""
    host, _held, _transport = _make_locked_remote_host(
        local_provider, held_token=5, counter_reads=[], is_transport_active=False
    )
    host._disconnect_for_retry()
    assert cast(_FakeHostWithSSH, host.connector.host).disconnect_call_count == 1


def test_increment_local_generation_counter_is_monotonic_and_resets_on_garbage(
    tmp_path: Path,
) -> None:
    """The local counter increments from 0, stays monotonic, and resets cleanly on a non-integer file."""
    generation_file_path = tmp_path / "host_lock.generation"
    _increment_local_generation_counter(generation_file_path)
    assert generation_file_path.read_text().strip() == "1"
    _increment_local_generation_counter(generation_file_path)
    assert generation_file_path.read_text().strip() == "2"
    generation_file_path.write_text("garbage")
    _increment_local_generation_counter(generation_file_path)
    assert generation_file_path.read_text().strip() == "1"


def test_local_lock_cooperatively_increments_generation_counter(
    local_host: Host,
) -> None:
    """Holding the local cooperative lock must bump the shared acquisition counter each time."""
    host = local_host
    generation_file_path = host.host_dir / "host_lock.generation"
    with host.lock_cooperatively(timeout_seconds=None):
        assert generation_file_path.read_text().strip() == "1"
    with host.lock_cooperatively(timeout_seconds=None):
        assert generation_file_path.read_text().strip() == "2"


def test_host_lock_cooperatively_is_mutually_exclusive(
    local_host: Host,
) -> None:
    """A second lock_cooperatively must block until the first releases (real flock)."""
    host = local_host
    first_acquired = threading.Event()
    allow_first_release = threading.Event()
    second_acquired = threading.Event()

    def hold_first() -> None:
        with host.lock_cooperatively(timeout_seconds=None):
            first_acquired.set()
            # Hold the lock until the test signals release.
            allow_first_release.wait(timeout=30.0)

    def acquire_second() -> None:
        # Only attempt once the first holder is established.
        first_acquired.wait(timeout=30.0)
        with host.lock_cooperatively(timeout_seconds=None):
            second_acquired.set()

    first_thread = threading.Thread(target=hold_first)
    second_thread = threading.Thread(target=acquire_second)
    first_thread.start()
    second_thread.start()
    try:
        assert first_acquired.wait(timeout=30.0)
        # The second acquisition must not succeed while the first holds the lock.
        assert not second_acquired.wait(timeout=1.0)
        # Releasing the first lets the second proceed.
        allow_first_release.set()
        assert second_acquired.wait(timeout=30.0)
    finally:
        allow_first_release.set()
        first_thread.join(timeout=30.0)
        second_thread.join(timeout=30.0)


def test_host_get_reported_lock_time_returns_none_when_no_lock(
    local_host: Host,
) -> None:
    """get_reported_lock_time should return None when no lock file."""
    host = local_host
    assert host.get_reported_lock_time() is None


def test_host_get_reported_lock_time_returns_time_when_locked(
    local_host: Host,
) -> None:
    """get_reported_lock_time should return a datetime when lock file exists."""
    host = local_host
    with host.lock_cooperatively(timeout_seconds=5.0):
        result = host.get_reported_lock_time()
        assert result is not None


# Tests for Host create_agent_state with various options


def test_host_create_agent_state_with_initial_message(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """create_agent_state should store initial_message in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("msg-test-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        initial_message="Hello from test",
    )

    agent = host.create_agent_state(temp_work_dir, options)
    assert agent.get_initial_message() == "Hello from test"


def test_host_create_agent_state_with_labels(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """create_agent_state should store labels in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("label-test-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        label_options=AgentLabelOptions(labels={"env": "test", "team": "backend"}),
    )

    agent = host.create_agent_state(temp_work_dir, options)
    labels = agent.get_labels()
    assert labels == {"env": "test", "team": "backend"}


def test_host_create_agent_state_with_resume_message(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """create_agent_state should store resume_message in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("resume-msg-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        resume_message="Resume this!",
    )

    agent = host.create_agent_state(temp_work_dir, options)
    assert agent.get_resume_message() == "Resume this!"


def test_host_create_agent_state_with_ready_timeout(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """create_agent_state should store ready_timeout_seconds in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("timeout-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        ready_timeout_seconds=30.0,
    )

    agent = host.create_agent_state(temp_work_dir, options)
    assert agent.get_ready_timeout_seconds() == 30.0


def test_host_create_agent_state_with_additional_commands(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """create_agent_state should store additional_commands in data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("extra-cmd-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        additional_commands=(NamedCommand(command=CommandString("tail -f /var/log/syslog"), window_name="logs"),),
    )

    agent = host.create_agent_state(temp_work_dir, options)

    # Verify the data.json has the additional commands
    agent_dir = temp_host_dir / "agents" / str(agent.id)
    data = json.loads((agent_dir / "data.json").read_text())
    assert len(data["additional_commands"]) == 1
    assert data["additional_commands"][0]["command"] == "tail -f /var/log/syslog"
    assert data["additional_commands"][0]["window_name"] == "logs"


# Tests for Host.get_agents


def test_host_get_agents_returns_agents(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """get_agents should return all agents on the host."""
    host = local_host
    # Create two agents
    options1 = CreateAgentOptions(
        name=AgentName("agent-one"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    options2 = CreateAgentOptions(
        name=AgentName("agent-two"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 2"),
    )
    host.create_agent_state(temp_work_dir, options1)
    host.create_agent_state(temp_work_dir, options2)

    agents = host.get_agents()
    agent_names = {str(a.name) for a in agents}
    assert "agent-one" in agent_names
    assert "agent-two" in agent_names


@pytest.mark.allow_warnings(match=r"^Agent .* has type .* which is no longer registered")
def test_host_get_agents_tolerates_agent_with_unregistered_type(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """get_agents must not blow up when an on-disk agent's type is no longer registered.

    Simulates the "plugin was uninstalled after the agent was created" case:
    write an agent state directory whose data.json names a type that does not
    appear in any registry or in user config. Loading should degrade to
    BaseAgent and produce an entry instead of raising UnknownAgentTypeError.
    Without this tolerance, every mngr command that lists agents (destroy,
    cleanup, gc, list, ...) would break for affected users.
    """
    host = local_host
    # Plant a data.json by hand so we control the type string without going
    # through host.create_agent_state (which validates the type).
    agent_id = AgentId.generate()
    agent_dir = temp_host_dir / "agents" / str(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "data.json").write_text(
        json.dumps(
            {
                "id": str(agent_id),
                "name": "orphan-agent",
                "type": "uninstalled-plugin-type",
                "work_dir": str(temp_work_dir),
                "create_time": "2026-01-01T00:00:00+00:00",
            }
        )
    )

    agents = host.get_agents()
    agents_by_name = {str(a.name): a for a in agents}
    assert "orphan-agent" in agents_by_name
    # The docstring promises we degrade to BaseAgent; pin that explicitly so a
    # regression that returns the wrong fallback class would be caught here.
    assert isinstance(agents_by_name["orphan-agent"], BaseAgent)


def test_read_agent_data_files_command_returns_every_agents_data_json_verbatim(
    local_host: Host,
    tmp_path: Path,
) -> None:
    """The batched read, run through a real shell, returns each agent dir's data.json and skips dirs without one."""
    agents_dir = tmp_path / "agents"
    pretty_data = {"id": "agent-pretty", "name": "pretty", "labels": {"a": "b"}}
    compact_data = {"id": "agent-compact", "name": "compact"}
    (agents_dir / "agent-pretty").mkdir(parents=True)
    (agents_dir / "agent-pretty" / "data.json").write_text(json.dumps(pretty_data, indent=2))
    (agents_dir / "agent-compact").mkdir()
    (agents_dir / "agent-compact" / "data.json").write_text(json.dumps(compact_data) + "\n")
    (agents_dir / "agent-empty").mkdir()
    (agents_dir / "agent-empty" / "data.json").write_text("")
    (agents_dir / "agent-without-data").mkdir()

    result = local_host.execute_idempotent_command(build_read_agent_data_files_command(agents_dir, None))
    content_by_agent_dir_name = parse_agent_data_files_output(result.stdout)

    assert result.success
    assert content_by_agent_dir_name is not None
    assert {name: content for name, content in content_by_agent_dir_name.items() if content} == {
        "agent-pretty": json.dumps(pretty_data, indent=2),
        "agent-compact": json.dumps(compact_data),
    }
    assert content_by_agent_dir_name["agent-empty"] == ""
    assert "agent-without-data" not in content_by_agent_dir_name


def test_read_agent_data_files_command_tells_a_missing_agents_dir_from_an_empty_one(
    local_host: Host,
    tmp_path: Path,
) -> None:
    missing_result = local_host.execute_idempotent_command(
        build_read_agent_data_files_command(tmp_path / "absent", None)
    )
    (tmp_path / "empty").mkdir()
    empty_result = local_host.execute_idempotent_command(build_read_agent_data_files_command(tmp_path / "empty", None))

    assert parse_agent_data_files_output(missing_result.stdout) is None
    assert parse_agent_data_files_output(empty_result.stdout) == {}


def test_read_agent_data_files_command_reads_only_the_named_agents_and_skips_missing_ones(
    local_host: Host,
    tmp_path: Path,
) -> None:
    agents_dir = tmp_path / "agents"
    requested_id = AgentId.generate()
    unrelated_id = AgentId.generate()
    for agent_id in (requested_id, unrelated_id):
        (agents_dir / str(agent_id)).mkdir(parents=True)
        (agents_dir / str(agent_id) / "data.json").write_text(json.dumps({"id": str(agent_id)}))

    # The missing agent comes first so a check of only the first file would stop the read
    command = build_read_agent_data_files_command(agents_dir, [AgentId.generate(), requested_id])
    result = local_host.execute_idempotent_command(command)

    assert result.success
    assert parse_agent_data_files_output(result.stdout) == {str(requested_id): json.dumps({"id": str(requested_id)})}


def test_read_agent_data_files_command_reads_nothing_when_no_named_agent_exists(
    local_host: Host,
    tmp_path: Path,
) -> None:
    (tmp_path / "agents").mkdir()

    result = local_host.execute_idempotent_command(
        build_read_agent_data_files_command(tmp_path / "agents", [AgentId.generate()])
    )

    assert result.success
    assert parse_agent_data_files_output(result.stdout) == {}


def _create_generic_agent_state(host: Host, work_dir: Path) -> AgentInterface:
    return host.create_agent_state(
        work_dir,
        CreateAgentOptions(
            name=AgentName(f"agent-{get_short_random_string()}"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 48213"),
        ),
    )


def test_load_agents_from_refs_returns_only_the_requested_agents_in_ref_order(
    local_host: Host,
    temp_work_dir: Path,
) -> None:
    first_agent, _unrequested_agent, third_agent = (
        _create_generic_agent_state(local_host, temp_work_dir) for _ in range(3)
    )
    ref_by_agent_id = {ref.agent_id: ref for ref in local_host.discover_agents()}

    agents = local_host.load_agents_from_refs([ref_by_agent_id[third_agent.id], ref_by_agent_id[first_agent.id]])

    assert [(agent.id, agent.name, agent.agent_type, agent.work_dir) for agent in agents] == [
        (third_agent.id, third_agent.name, third_agent.agent_type, third_agent.work_dir),
        (first_agent.id, first_agent.name, first_agent.agent_type, first_agent.work_dir),
    ]


def test_load_agents_from_refs_builds_agents_from_certified_data_without_reading_the_host(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    agent = _create_generic_agent_state(local_host, temp_work_dir)
    refs = local_host.discover_agents()
    (get_agent_state_dir_path(temp_host_dir, agent.id) / "data.json").unlink()

    agents = local_host.load_agents_from_refs(refs)

    assert [(loaded.id, loaded.name) for loaded in agents] == [(agent.id, agent.name)]


def test_load_agents_from_refs_reads_data_json_for_a_ref_without_its_record(
    local_host: Host,
    temp_work_dir: Path,
) -> None:
    agent = _create_generic_agent_state(local_host, temp_work_dir)
    stub_ref = DiscoveredAgent(
        host_id=local_host.id, agent_id=agent.id, agent_name=agent.name, provider_name=ProviderInstanceName("local")
    )
    gone_ref = DiscoveredAgent(
        host_id=local_host.id,
        agent_id=AgentId.generate(),
        agent_name=AgentName("gone-agent"),
        provider_name=ProviderInstanceName("local"),
    )

    agents = local_host.load_agents_from_refs([gone_ref, stub_ref])

    assert [(loaded.id, loaded.name, loaded.agent_type) for loaded in agents] == [
        (agent.id, agent.name, agent.agent_type)
    ]


def test_load_agents_from_refs_rejects_a_ref_to_another_host(local_host: Host) -> None:
    other_host_ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("elsewhere"),
        provider_name=ProviderInstanceName("local"),
    )

    with pytest.raises(HostError, match="not on host"):
        local_host.load_agents_from_refs([other_host_ref])


def _make_agent_record(agent_id: AgentId, name: str) -> dict[str, str]:
    return {
        "id": str(agent_id),
        "name": name,
        "type": "generic",
        "work_dir": "/tmp/work",
        "create_time": "2026-01-01T00:00:00+00:00",
    }


def _make_shell_running_host_class(recorded_commands_out: list[str]) -> type[Host]:
    """A Host subclass that records each idempotent command into ``recorded_commands_out`` and runs it with ``sh``."""

    class _ShellRunningHost(Host):
        def execute_idempotent_command(
            self,
            command: str,
            user: str | None = None,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            timeout_seconds: float | None = None,
            raise_on_timeout: bool = False,
        ) -> CommandResult:
            recorded_commands_out.append(command)
            completed = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
            return CommandResult(stdout=completed.stdout, stderr=completed.stderr, success=completed.returncode == 0)

    return _ShellRunningHost


def test_load_agents_from_refs_on_a_remote_host_reads_only_refs_without_a_record_in_one_command(
    local_provider: LocalProviderInstance,
) -> None:
    recorded_agent_id = AgentId.generate()
    unrecorded_agent_id = AgentId.generate()
    recorded_commands: list[str] = []
    host = _create_host_of_class_with_fake_connector(
        local_provider, _FakePyinfraHost(), _make_shell_running_host_class(recorded_commands)
    )
    unrecorded_state_dir = get_agent_state_dir_path(host.host_dir, unrecorded_agent_id)
    unrecorded_state_dir.mkdir(parents=True)
    (unrecorded_state_dir / "data.json").write_text(
        json.dumps(_make_agent_record(unrecorded_agent_id, "unrecorded-agent"))
    )
    recorded_ref = DiscoveredAgent(
        host_id=host.id,
        agent_id=recorded_agent_id,
        agent_name=AgentName("recorded-agent"),
        provider_name=local_provider.name,
        certified_data=_make_agent_record(recorded_agent_id, "recorded-agent"),
    )
    unrecorded_ref = DiscoveredAgent(
        host_id=host.id,
        agent_id=unrecorded_agent_id,
        agent_name=AgentName("unrecorded-agent"),
        provider_name=local_provider.name,
    )

    agents = host.load_agents_from_refs([recorded_ref, unrecorded_ref, unrecorded_ref])

    assert [(agent.id, agent.name) for agent in agents] == [
        (recorded_agent_id, AgentName("recorded-agent")),
        (unrecorded_agent_id, AgentName("unrecorded-agent")),
        (unrecorded_agent_id, AgentName("unrecorded-agent")),
    ]
    assert len(recorded_commands) == 1
    assert recorded_commands[0].count(str(unrecorded_agent_id)) == 1
    assert str(recorded_agent_id) not in recorded_commands[0]
    assert "*/data.json" not in recorded_commands[0]


def test_load_agents_from_refs_on_a_remote_host_runs_no_command_when_every_ref_has_its_record(
    local_provider: LocalProviderInstance,
) -> None:
    agent_id = AgentId.generate()
    recorded_commands: list[str] = []
    host = _create_host_of_class_with_fake_connector(
        local_provider, _FakePyinfraHost(), _make_shell_running_host_class(recorded_commands)
    )
    ref = DiscoveredAgent(
        host_id=host.id,
        agent_id=agent_id,
        agent_name=AgentName("recorded-agent"),
        provider_name=local_provider.name,
        certified_data=_make_agent_record(agent_id, "recorded-agent"),
    )

    agents = host.load_agents_from_refs([ref])

    assert [(agent.id, agent.name, agent.work_dir) for agent in agents] == [
        (agent_id, AgentName("recorded-agent"), Path("/tmp/work"))
    ]
    assert recorded_commands == []


# Tests for Host.provision_agent


def test_host_provision_agent_basic(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """provision_agent should run through basic provisioning without errors."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("provision-test-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )

    agent = host.create_agent_state(temp_work_dir, options)
    host.provision_agent(agent, options, temp_mngr_ctx)

    # Verify env file was created with MNGR-specific variables
    env_path = temp_host_dir / "agents" / str(agent.id) / "env"
    assert env_path.exists()
    env_content = env_path.read_text()
    assert "MNGR_AGENT_ID" in env_content
    assert "MNGR_AGENT_NAME" in env_content
    assert "MNGR_AGENT_WORK_DIR" in env_content
    assert "MNGR_HOST_DIR" in env_content


def test_host_provision_agent_with_env_vars(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """provision_agent should include env_vars from options."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("env-provision-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_vars=(
                EnvVar(key="CUSTOM_KEY", value="custom_value"),
                EnvVar(key="DEBUG", value="true"),
            ),
        ),
    )

    agent = host.create_agent_state(temp_work_dir, options)
    host.provision_agent(agent, options, temp_mngr_ctx)

    # Verify custom env vars are in the env file
    env_path = temp_host_dir / "agents" / str(agent.id) / "env"
    env_content = env_path.read_text()
    assert "CUSTOM_KEY=custom_value" in env_content
    assert "DEBUG=true" in env_content


def test_host_provision_agent_with_extra_provision_commands(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """provision_agent should run extra provision commands."""
    host = local_host
    # Create a marker file via extra provision command to verify execution
    marker_file = temp_work_dir / "provision_marker.txt"

    options = CreateAgentOptions(
        name=AgentName("cmd-provision-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            extra_provision_commands=(f"echo 'provisioned' > {marker_file}",),
        ),
    )

    agent = host.create_agent_state(temp_work_dir, options)
    host.provision_agent(agent, options, temp_mngr_ctx)

    assert marker_file.exists()
    assert "provisioned" in marker_file.read_text()


def test_host_provision_agent_never_reports_a_failed_extra_provision_command_completed(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    events: list[ProgressEvent] = []
    mngr_ctx = temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().progress_reporter, ProgressEventSinkReporter(emit=events.append))
    )
    options = CreateAgentOptions(
        name=AgentName("failing-provision-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(extra_provision_commands=("true", "exit 3")),
    )
    agent = local_host.create_agent_state(temp_work_dir, options)

    with pytest.raises(ConcurrencyExceptionGroup) as raised:
        local_host.provision_agent(agent, options, mngr_ctx)

    assert raised.value.only_exception_is_instance_of(MngrError)
    assert "Extra provision command failed: exit 3" in str(raised.value.get_only_exception())

    assert [(event.kind, str(event.step_id)) for event in events] == [
        (ProgressEventKind.STARTED, "provisioning.command_0"),
        (ProgressEventKind.COMPLETED, "provisioning.command_0"),
        (ProgressEventKind.STARTED, "provisioning.command_1"),
    ]


def test_host_provision_agent_with_create_directories(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """provision_agent should create directories."""
    host = local_host
    new_dir = temp_work_dir / "created_dir"

    options = CreateAgentOptions(
        name=AgentName("dir-provision-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(new_dir,),
        ),
    )

    agent = host.create_agent_state(temp_work_dir, options)
    host.provision_agent(agent, options, temp_mngr_ctx)

    assert new_dir.is_dir()


# Tests for Host._get_agent_command


def test_host_get_agent_command_returns_command(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_command should return the command from data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("cmd-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 42"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    result = host._get_agent_command(agent)
    assert result == "sleep 42"


def test_host_get_agent_command_raises_when_no_data_file(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_command should raise when data.json is missing."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("no-data-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    # Remove the data.json file
    data_path = temp_host_dir / "agents" / str(agent.id) / "data.json"
    data_path.unlink()

    with pytest.raises(NoCommandDefinedError):
        host._get_agent_command(agent)


# Tests for Host._get_agent_additional_commands


def test_host_get_agent_additional_commands_returns_commands(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_additional_commands should parse commands from data.json."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("addl-cmd-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        additional_commands=(
            NamedCommand(command=CommandString("tail -f /var/log/syslog"), window_name="logs"),
            NamedCommand(command=CommandString("htop"), window_name=None),
        ),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    result = host._get_agent_additional_commands(agent)
    assert len(result) == 2
    assert result[0].command == "tail -f /var/log/syslog"
    assert result[0].window_name == "logs"
    assert result[1].command == "htop"
    assert result[1].window_name is None


def test_host_get_agent_additional_commands_returns_empty_when_none(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_additional_commands should return empty list when no additional commands."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("no-addl-cmd-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    result = host._get_agent_additional_commands(agent)
    assert result == []


def test_host_get_agent_additional_commands_handles_old_format(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_additional_commands should handle the old string format."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("old-format-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    # Manually write old-format additional_commands (list of strings)
    data_path = temp_host_dir / "agents" / str(agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    data["additional_commands"] = ["tail -f /var/log/syslog", "htop"]
    data_path.write_text(json.dumps(data, indent=2))

    result = host._get_agent_additional_commands(agent)
    assert len(result) == 2
    assert result[0].command == "tail -f /var/log/syslog"
    assert result[0].window_name is None


def test_host_get_agent_additional_commands_returns_empty_when_no_file(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_additional_commands should return empty when data.json is missing."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("missing-file-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    # Remove the data.json file
    data_path = temp_host_dir / "agents" / str(agent.id) / "data.json"
    data_path.unlink()

    result = host._get_agent_additional_commands(agent)
    assert result == []


# Tests for Host._get_agent_by_id


def test_host_get_agent_by_id_returns_agent(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_get_agent_by_id should return the agent when it exists."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("id-lookup-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    result = host._get_agent_by_id(agent.id)
    assert result is not None
    assert result.id == agent.id


def test_host_get_agent_by_id_returns_none_when_not_found(
    local_host: Host,
    temp_host_dir: Path,
) -> None:
    """_get_agent_by_id should return None when agent doesn't exist."""
    host = local_host
    result = host._get_agent_by_id(AgentId.generate())
    assert result is None


def test_host_get_agent_by_id_reads_only_that_agent(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """Looking up one agent must not read its neighbors, so a neighbor's unparseable data.json cannot break it."""
    agent = _create_generic_agent_state(local_host, temp_work_dir)
    corrupt_neighbor = _create_generic_agent_state(local_host, temp_work_dir)
    (get_agent_state_dir_path(temp_host_dir, corrupt_neighbor.id) / "data.json").write_text("{not json")

    result = local_host._get_agent_by_id(agent.id)

    assert result is not None
    assert (result.id, result.name, result.agent_type) == (agent.id, agent.name, agent.agent_type)


# Tests for Host._create_host_tmux_config


def test_host_create_host_tmux_config_creates_file(
    local_host: Host,
    temp_host_dir: Path,
) -> None:
    """_create_host_tmux_config should create a tmux config file with keybindings."""
    host = local_host
    config_path = host._create_host_tmux_config()
    assert config_path.exists()

    content = config_path.read_text()
    assert "C-q" in content
    assert "C-t" in content


def test_host_create_host_tmux_config_contains_mngr_settings(
    local_host: Host,
    temp_host_dir: Path,
) -> None:
    """The config sets mngr's status-left-length and set-titles options."""
    host = local_host
    content = host._create_host_tmux_config().read_text()

    assert f"set -g status-left-length {_TMUX_STATUS_LEFT_LENGTH}" in content
    assert "set -g set-titles on" in content
    assert f'set -g set-titles-string "{_TMUX_SET_TITLES_STRING}"' in content


def test_host_create_host_tmux_config_does_not_source_user_config(
    local_host: Host,
    temp_host_dir: Path,
) -> None:
    """The generated config must not source the user's ~/.tmux.conf.

    tmux loads ~/.tmux.conf itself when the server starts; re-sourcing it from
    mngr's config on every agent creation would re-run non-idempotent user
    config (e.g. 'set -ag', plugin 'run-shell') and corrupt their setup.
    """
    host = local_host
    content = host._create_host_tmux_config().read_text()

    assert "~/.tmux.conf" not in content
    assert "source-file" not in content


def _make_local_host_with_tmux_config(
    tmux_config: TmuxConfig,
    temp_host_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    active_concurrency_group: ConcurrencyGroup,
    mngr_test_prefix: str,
) -> Host:
    """Build a local Host whose MngrConfig carries the given tmux config."""
    config = MngrConfig(
        default_host_dir=temp_host_dir,
        prefix=mngr_test_prefix,
        is_error_reporting_enabled=False,
        tmux=tmux_config,
    )
    ctx = make_mngr_ctx(config, plugin_manager, temp_profile_dir, concurrency_group=active_concurrency_group)
    provider = LocalProviderInstance(name=ProviderInstanceName("local"), host_dir=temp_host_dir, mngr_ctx=ctx)
    return provider.create_host(HostName(LOCAL_HOST_NAME))


def test_host_create_host_tmux_config_sources_additional_config_when_configured(
    temp_host_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    active_concurrency_group: ConcurrencyGroup,
    mngr_test_prefix: str,
) -> None:
    """A configured tmux.additional_config_path is sourced (guarded by test -f) into the session config."""
    additional_config_path = "~/.mngr/tmux.user.conf"
    host = _make_local_host_with_tmux_config(
        TmuxConfig(additional_config_path=Path(additional_config_path)),
        temp_host_dir,
        temp_profile_dir,
        plugin_manager,
        active_concurrency_group,
        mngr_test_prefix,
    )
    content = host._create_host_tmux_config().read_text()

    assert f"if-shell 'test -f {additional_config_path}' 'source-file {additional_config_path}'" in content
    # Only the configured additional_config_path is sourced; mngr never sources ~/.tmux.conf
    # (tmux loads that itself at server start).
    assert content.count("source-file") == 1
    assert "~/.tmux.conf" not in content
    # The path is interpolated unquoted so a leading ~ is expanded by the host shell/tmux.
    assert f"'{additional_config_path}'" not in content


# Tests for Host._build_env_shell_command


def test_host_build_env_shell_command_returns_bash_command(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_build_env_shell_command should return a bash -c command that sources env files."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("env-cmd-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    result = host._build_env_shell_command(agent)
    assert result.startswith("bash -c ")
    assert "MNGR_SAVED_DEFAULT_TMUX_COMMAND" in result


# Tests for Host._collect_agent_env_vars


def test_host_collect_agent_env_vars_includes_mngr_variables(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_collect_agent_env_vars should include MNGR-specific variables."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("env-collect-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    env = host._collect_agent_env_vars(agent, options)
    assert env["MNGR_HOST_DIR"] == str(temp_host_dir)
    assert env["MNGR_AGENT_ID"] == str(agent.id)
    assert env["MNGR_AGENT_NAME"] == str(agent.name)
    assert env["MNGR_AGENT_WORK_DIR"] == str(temp_work_dir)
    assert "MNGR_AGENT_STATE_DIR" in env
    assert "LLM_USER_PATH" in env
    assert "MNGR_GIT_BASE_BRANCH" in env
    # CODE_GUARDIAN_STOP_HOOK__BASE_BRANCH is a parallel export the
    # imbue-code-guardian plugin's stop hook reads; it must always be set
    # alongside MNGR_GIT_BASE_BRANCH and must hold the same value.
    assert "CODE_GUARDIAN_STOP_HOOK__BASE_BRANCH" in env
    assert env["CODE_GUARDIAN_STOP_HOOK__BASE_BRANCH"] == env["MNGR_GIT_BASE_BRANCH"]
    # The primary tmux window name is exported (default "agent") so in-session
    # helpers like the ttyd attach script can target the window by name, not :0.
    assert env["MNGR_PRIMARY_WINDOW_NAME"] == "agent"


def test_host_collect_agent_env_vars_uses_configured_primary_window_name(
    temp_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    active_concurrency_group: ConcurrencyGroup,
    mngr_test_prefix: str,
) -> None:
    """A custom tmux.primary_window_name flows into MNGR_PRIMARY_WINDOW_NAME."""
    host = _make_local_host_with_tmux_config(
        TmuxConfig(primary_window_name="primary"),
        temp_host_dir,
        temp_profile_dir,
        plugin_manager,
        active_concurrency_group,
        mngr_test_prefix,
    )
    options = CreateAgentOptions(
        name=AgentName("env-window-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    env = host._collect_agent_env_vars(agent, options)
    assert env["MNGR_PRIMARY_WINDOW_NAME"] == "primary"


def test_host_collect_agent_env_vars_with_env_file(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
    tmp_path: Path,
) -> None:
    """_collect_agent_env_vars should load env vars from env_files."""
    host = local_host
    # Create an env file
    env_file = tmp_path / "test.env"
    env_file.write_text("FROM_FILE=file_value\n")

    options = CreateAgentOptions(
        name=AgentName("env-file-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_files=(env_file,),
        ),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    env = host._collect_agent_env_vars(agent, options)
    assert env["FROM_FILE"] == "file_value"


# Tests for Host._write_agent_env_file


def test_host_write_agent_env_file_creates_env_file(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_write_agent_env_file should create the env file."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("write-env-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    env_vars = {"KEY1": "value1", "KEY2": "value2"}
    host._write_agent_env_file(agent, env_vars)

    env_path = host.get_agent_env_path(agent)
    assert env_path.exists()
    content = env_path.read_text()
    assert "KEY1=value1" in content
    assert "KEY2=value2" in content


def test_host_write_agent_env_file_skips_when_empty(
    local_host: Host,
    temp_host_dir: Path,
    temp_work_dir: Path,
) -> None:
    """_write_agent_env_file should not create a file for empty env vars."""
    host = local_host
    options = CreateAgentOptions(
        name=AgentName("empty-env-agent"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
    )
    agent = host.create_agent_state(temp_work_dir, options)

    host._write_agent_env_file(agent, {})

    env_path = host.get_agent_env_path(agent)
    assert not env_path.exists()


# Tests for Host.get_certified_data schema error


def test_host_get_certified_data_raises_on_invalid_json(
    local_host: Host,
    temp_host_dir: Path,
) -> None:
    """get_certified_data should raise HostDataSchemaError for invalid data.json."""
    host = local_host
    # Write invalid data.json (missing required fields)
    data_path = temp_host_dir / "data.json"
    data_path.write_text('{"invalid_field": "oops", "created_at": "not-a-datetime"}')

    with pytest.raises(HostDataSchemaError):
        host.get_certified_data()


# Tests for Host._apply_work_dir_extra_paths


def test_apply_work_dir_extra_paths_share_same_host_creates_symlink(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Share mode on same host should create a symlink."""
    source_dir, work_dir = source_and_work_dirs
    (source_dir / ".venv").mkdir()

    local_host._apply_work_dir_extra_paths(local_host, source_dir, work_dir, {".venv": WorkDirExtraPathMode.SHARE})

    target = work_dir / ".venv"
    assert target.is_symlink()
    assert target.resolve() == (source_dir / ".venv").resolve()


@pytest.mark.allow_warnings(match=r"^work_dir_extra_paths: source path does not exist, skipping")
def test_apply_work_dir_extra_paths_share_same_host_source_missing_warns(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Share mode should warn and skip when source path does not exist."""
    source_dir, work_dir = source_and_work_dirs
    # Do NOT create .venv

    local_host._apply_work_dir_extra_paths(local_host, source_dir, work_dir, {".venv": WorkDirExtraPathMode.SHARE})

    target = work_dir / ".venv"
    assert not target.exists()


def test_apply_work_dir_extra_paths_share_same_host_idempotent(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Share mode should skip if correct symlink already exists."""
    source_dir, work_dir = source_and_work_dirs
    (source_dir / ".venv").mkdir()

    # Create correct symlink first
    (work_dir / ".venv").symlink_to(source_dir / ".venv")

    # Should not raise
    local_host._apply_work_dir_extra_paths(local_host, source_dir, work_dir, {".venv": WorkDirExtraPathMode.SHARE})

    assert (work_dir / ".venv").is_symlink()


def test_apply_work_dir_extra_paths_share_same_host_existing_non_symlink_raises(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Share mode should raise if a non-symlink target already exists."""
    source_dir, work_dir = source_and_work_dirs
    (source_dir / ".venv").mkdir()
    # Create a real directory (not a symlink) at the target location
    (work_dir / ".venv").mkdir()

    with pytest.raises(UserInputError, match="not a symlink"):
        local_host._apply_work_dir_extra_paths(local_host, source_dir, work_dir, {".venv": WorkDirExtraPathMode.SHARE})


@pytest.mark.rsync
@pytest.mark.flaky
def test_apply_work_dir_extra_paths_copy_mode_copies_files(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Copy mode should copy files (not symlink) even on same host."""
    source_dir, work_dir = source_and_work_dirs
    test_output = source_dir / ".test_output"
    test_output.mkdir()
    (test_output / "results.txt").write_text("test results")

    local_host._apply_work_dir_extra_paths(
        local_host, source_dir, work_dir, {".test_output": WorkDirExtraPathMode.COPY}
    )

    target = work_dir / ".test_output"
    assert target.exists()
    assert not target.is_symlink()
    assert (target / "results.txt").read_text() == "test results"


def test_apply_work_dir_extra_paths_rejects_absolute_path(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Absolute paths should be rejected."""
    source_dir, work_dir = source_and_work_dirs

    with pytest.raises(UserInputError, match="absolute paths"):
        local_host._apply_work_dir_extra_paths(
            local_host, source_dir, work_dir, {"/etc/passwd": WorkDirExtraPathMode.COPY}
        )


def test_apply_work_dir_extra_paths_rejects_path_escaping_root(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Paths that escape the project root should be rejected."""
    source_dir, work_dir = source_and_work_dirs

    with pytest.raises(UserInputError, match="escapes project root"):
        local_host._apply_work_dir_extra_paths(
            local_host, source_dir, work_dir, {"../escape": WorkDirExtraPathMode.COPY}
        )


def test_apply_work_dir_extra_paths_nested_path_creates_parents(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
) -> None:
    """Nested paths should have parent directories created."""
    source_dir, work_dir = source_and_work_dirs
    nested = source_dir / "deep" / "nested"
    nested.mkdir(parents=True)
    (nested / "file.txt").write_text("content")

    local_host._apply_work_dir_extra_paths(
        local_host, source_dir, work_dir, {"deep/nested": WorkDirExtraPathMode.SHARE}
    )

    target = work_dir / "deep" / "nested"
    assert target.is_symlink()
    assert target.resolve() == nested.resolve()


def test_apply_work_dir_extra_paths_share_same_host_replaces_stale_symlink(
    local_host: Host,
    source_and_work_dirs: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Share mode should replace a symlink that points to the wrong target."""
    source_dir, work_dir = source_and_work_dirs
    (source_dir / ".venv").mkdir()

    # Create a stale symlink pointing to a different location
    stale_target = tmp_path / "old_venv"
    stale_target.mkdir()
    (work_dir / ".venv").symlink_to(stale_target)
    assert (work_dir / ".venv").resolve() == stale_target.resolve()

    local_host._apply_work_dir_extra_paths(local_host, source_dir, work_dir, {".venv": WorkDirExtraPathMode.SHARE})

    target = work_dir / ".venv"
    assert target.is_symlink()
    assert target.resolve() == (source_dir / ".venv").resolve()


def test_add_tags_syncs_to_certified_data(
    local_provider: LocalProviderInstance,
) -> None:
    """add_tags should persist tags to certified data so get_tags returns them."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    host.add_tags({"env": "staging", "team": "backend"})

    tags = host.get_tags()
    assert tags["env"] == "staging"
    assert tags["team"] == "backend"


def test_set_tags_syncs_to_certified_data(
    local_provider: LocalProviderInstance,
) -> None:
    """set_tags should replace all tags in certified data."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    host.add_tags({"old": "value"})
    host.set_tags({"new": "value"})

    tags = host.get_tags()
    assert tags == {"new": "value"}


def test_remove_tags_syncs_to_certified_data(
    local_provider: LocalProviderInstance,
) -> None:
    """remove_tags should remove keys from certified data."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    host.add_tags({"env": "staging", "team": "backend"})
    host.remove_tags(["env"])

    tags = host.get_tags()
    assert "env" not in tags
    assert tags["team"] == "backend"


# Tests for _merge_agent_type_provisioning


def test_merge_agent_type_provisioning_returns_unchanged_when_no_fields() -> None:
    """_merge_agent_type_provisioning should return the original options when agent config has no provisioning."""
    agent_config = AgentTypeConfig()
    options = CreateAgentOptions(agent_type=AgentTypeName("generic"))
    result = _merge_agent_type_provisioning(agent_config, options)
    assert result is options


def test_merge_agent_type_provisioning_prepends_extra_provision_commands() -> None:
    """Agent type extra_provision_command should be prepended before CLI commands."""
    agent_config = AgentTypeConfig(extra_provision_command=("echo agent_type",))
    options = CreateAgentOptions(
        agent_type=AgentTypeName("generic"),
        provisioning=AgentProvisioningOptions(extra_provision_commands=("echo cli",)),
    )
    result = _merge_agent_type_provisioning(agent_config, options)
    assert result.provisioning.extra_provision_commands == ("echo agent_type", "echo cli")


def test_merge_agent_type_provisioning_prepends_upload_files() -> None:
    """Agent type upload_file specs should be parsed and prepended."""
    agent_config = AgentTypeConfig(upload_file=("local.txt:/remote.txt",))
    options = CreateAgentOptions(
        agent_type=AgentTypeName("generic"),
        provisioning=AgentProvisioningOptions(
            upload_files=(UploadFileSpec(local_path=Path("cli.txt"), remote_path=Path("/cli.txt")),),
        ),
    )
    result = _merge_agent_type_provisioning(agent_config, options)
    assert len(result.provisioning.upload_files) == 2
    assert result.provisioning.upload_files[0].local_path == Path("local.txt")
    assert result.provisioning.upload_files[0].remote_path == Path("/remote.txt")
    assert result.provisioning.upload_files[1].local_path == Path("cli.txt")


def test_merge_agent_type_provisioning_prepends_env_vars() -> None:
    """Agent type env should be parsed and prepended to environment.env_vars."""
    agent_config = AgentTypeConfig(env=("AGENT_TYPE_VAR=1",))
    options = CreateAgentOptions(
        agent_type=AgentTypeName("generic"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="CLI_VAR", value="2"),),
        ),
    )
    result = _merge_agent_type_provisioning(agent_config, options)
    assert len(result.environment.env_vars) == 2
    assert result.environment.env_vars[0].key == "AGENT_TYPE_VAR"
    assert result.environment.env_vars[0].value == "1"
    assert result.environment.env_vars[1].key == "CLI_VAR"


def test_merge_agent_type_provisioning_prepends_env_files() -> None:
    """Agent type env_file should be parsed and prepended to environment.env_files."""
    agent_config = AgentTypeConfig(env_file=("/etc/agent.env",))
    options = CreateAgentOptions(
        agent_type=AgentTypeName("generic"),
        environment=AgentEnvironmentOptions(
            env_files=(Path("/etc/cli.env"),),
        ),
    )
    result = _merge_agent_type_provisioning(agent_config, options)
    assert result.environment.env_files == (Path("/etc/agent.env"), Path("/etc/cli.env"))


def test_merge_agent_type_provisioning_prepends_create_directories() -> None:
    """Agent type create_directory should be parsed and prepended."""
    agent_config = AgentTypeConfig(create_directory=("/tmp/mydir",))
    options = CreateAgentOptions(
        agent_type=AgentTypeName("generic"),
        provisioning=AgentProvisioningOptions(create_directories=(Path("/tmp/existing"),)),
    )
    result = _merge_agent_type_provisioning(agent_config, options)
    assert result.provisioning.create_directories == (Path("/tmp/mydir"), Path("/tmp/existing"))


def test_merge_agent_type_provisioning_combines_provisioning_and_env() -> None:
    """Both provisioning and env fields should be merged in one call."""
    agent_config = AgentTypeConfig(
        extra_provision_command=("echo setup",),
        env=("KEY=val",),
    )
    options = CreateAgentOptions(agent_type=AgentTypeName("generic"))
    result = _merge_agent_type_provisioning(agent_config, options)
    assert result.provisioning.extra_provision_commands == ("echo setup",)
    assert result.environment.env_vars == (EnvVar(key="KEY", value="val"),)


def test_get_directory_size_charges_hardlinks_once_and_ignores_nested_symlinks(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> None:
    """``du -sk`` sizing: a hard-linked inode counts once and a nested symlinked dir is not followed."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a").write_bytes(b"\0" * 100 * 1024)
    os.link(tree / "a", tree / "a_hardlink")
    (tree / "sub" / "c").write_bytes(b"\0" * 50 * 1024)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"\0" * 400 * 1024)
    (tree / "link_to_outside").symlink_to(outside)

    size = host.get_directory_size(tree)

    assert size % 1024 == 0
    # ``a`` (100 KiB) + ``sub/c`` (50 KiB) + a little directory overhead. Counting
    # ``a_hardlink`` a second time would reach ~250 KiB; following the nested
    # symlink would add the 400 KiB behind it.
    assert 150 * 1024 <= size < 250 * 1024, f"hard-link double-count or followed a nested symlink: {size}"


def test_get_directory_size_is_zero_for_a_non_directory(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> None:
    """A regular file or a missing path reports 0, not an error."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    a_file = tmp_path / "file"
    a_file.write_text("x")
    assert host.get_directory_size(a_file) == 0
    assert host.get_directory_size(tmp_path / "does_not_exist") == 0


def test_get_file_does_not_reclassify_a_dead_connection_as_a_directory(
    local_provider: LocalProviderInstance,
) -> None:
    """A read that died with the connection keeps its own error, whatever the path turns out to be.

    Classifying a directory means asking the server what the path is, and a
    connection this side already knows is dead cannot answer. Asking anyway
    would trade a retryable connection error for a wrong, terminal one -- and
    would spend a round trip on a socket that is gone. The stat here would say
    "directory" if it were consulted, so this fails loudly if the guard goes.
    """
    call_count = 0

    class _DeadConnectionOverADirectorySFTP(_BaseFakeSFTP):
        def getfo(self, remote_path: str, fl: IO[bytes]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("Socket is closed")

        def stat(self, path: str) -> object:
            return _FakeSftpAttrForStat(stat_module.S_IFDIR | 0o755)

    host = _create_host_with_custom_sftp(local_provider, _DeadConnectionOverADirectorySFTP)

    # The dead connection is retried and succeeds, rather than surfacing as IsADirectoryError.
    assert host._get_file("/remote/file.txt", io.BytesIO()) is True
    assert call_count == 2


class _FakeSftpAttrForStat:
    """Minimal stand-in for the attributes paramiko's ``stat`` returns."""

    def __init__(self, st_mode: int | None) -> None:
        self.st_mode = st_mode


def test_a_transfer_whose_ssh_connection_the_peer_closed_is_run_again(
    local_host: Host,
    tmp_path: Path,
) -> None:
    """The MIND-478 pin: the seam every rsync and git transfer runs through rides out a closed connection.

    A freshly created Modal host closes the brand-new connection of the first bulk
    transfer seconds after a readiness probe has already authenticated through the same
    endpoint, and the whole create used to go down with it.
    """
    command, attempt_file = make_command_failing_n_times(tmp_path, 1, "Connection closed by 203.0.113.7 port 39649")

    finished = local_host._run_process_over_ssh(command, None)

    assert finished.returncode == 0
    assert attempt_file.read_text().strip() == "2"


def _make_host_class_answering_every_command(result: CommandResult) -> type[Host]:
    """A Host subclass whose every idempotent command answers ``result``."""

    class _FixedAnswerHost(Host):
        def execute_idempotent_command(
            self,
            command: str,
            user: str | None = None,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            timeout_seconds: float | None = None,
            raise_on_timeout: bool = False,
        ) -> CommandResult:
            return result

    return _FixedAnswerHost


def test_the_remote_home_for_uploads_is_what_the_remote_host_answers(local_provider: LocalProviderInstance) -> None:
    answering_home = _make_host_class_answering_every_command(
        CommandResult(stdout="/home/remote-user\n", stderr="", success=True)
    )
    host = _create_host_of_class_with_fake_connector(local_provider, _FakePyinfraHost(), answering_home)

    assert host._resolve_remote_home_for_uploads() == "/home/remote-user"


def test_the_remote_home_for_uploads_is_empty_on_a_local_host(local_host: Host) -> None:
    assert local_host._resolve_remote_home_for_uploads() == ""


@pytest.mark.parametrize(
    ("result", "expected_message"),
    [
        (CommandResult(stdout="", stderr="no shell", success=False), "no shell"),
        (CommandResult(stdout="\n", stderr="", success=True), "resolved to an empty string"),
    ],
)
def test_a_remote_home_for_uploads_that_cannot_be_determined_raises(
    local_provider: LocalProviderInstance, result: CommandResult, expected_message: str
) -> None:
    host = _create_host_of_class_with_fake_connector(
        local_provider, _FakePyinfraHost(), _make_host_class_answering_every_command(result)
    )

    with pytest.raises(MngrError, match=expected_message):
        host._resolve_remote_home_for_uploads()
