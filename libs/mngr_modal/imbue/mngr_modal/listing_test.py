from collections.abc import Mapping
from datetime import datetime
from datetime import timezone

from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PANE_INFO
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PID
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PS_OUTPUT
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_TYPE
from imbue.mngr.api.testing import versioned_file_agent_type_registered
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.listing_utils import build_listing_collection_script
from imbue.mngr.providers.listing_utils import parse_listing_collection_output
from imbue.mngr.utils.testing import FAILED_TURN_END
from imbue.mngr.utils.testing import FAILED_TURN_END_LINE
from imbue.mngr_modal.instance import ModalProviderInstance


def test_build_listing_collection_script_contains_key_sections() -> None:
    script = build_listing_collection_script("/mngr", "mngr-")
    assert "UPTIME=" in script
    assert "BTIME=" in script
    assert "LOCK_MTIME=" in script
    assert "SSH_ACTIVITY_MTIME=" in script
    assert "data.json" in script
    assert "MNGR_AGENT_START" in script
    assert "MNGR_PS_START" in script


def test_parse_listing_output_extracts_uptime() -> None:
    output = "UPTIME=123.45\nBTIME=\nLOCK_MTIME=\nSSH_ACTIVITY_MTIME=\n"
    result = parse_listing_collection_output(output)
    assert result["uptime_seconds"] == 123.45


def test_parse_listing_output_extracts_btime() -> None:
    output = "UPTIME=\nBTIME=1700000000\nLOCK_MTIME=\nSSH_ACTIVITY_MTIME=\n"
    result = parse_listing_collection_output(output)
    assert result["btime"] == 1700000000


def test_parse_listing_output_handles_empty_values() -> None:
    output = "UPTIME=\nBTIME=\nLOCK_MTIME=\nSSH_ACTIVITY_MTIME=\n"
    result = parse_listing_collection_output(output)
    assert result.get("uptime_seconds") is None
    assert result.get("btime") is None
    assert result.get("lock_mtime") is None
    assert result.get("ssh_activity_mtime") is None


def test_parse_listing_output_extracts_certified_data() -> None:
    output = (
        "UPTIME=100\n"
        "BTIME=1700000000\n"
        "LOCK_MTIME=\n"
        "SSH_ACTIVITY_MTIME=\n"
        "---MNGR_DATA_JSON_START---\n"
        '{"host_id": "host-abc", "host_name": "test"}\n'
        "---MNGR_DATA_JSON_END---\n"
        "---MNGR_PS_START---\n"
        "---MNGR_PS_END---\n"
    )
    result = parse_listing_collection_output(output)
    assert result["certified_data"]["host_id"] == "host-abc"


def test_parse_listing_output_extracts_agent_data() -> None:
    output = (
        "UPTIME=100\n"
        "BTIME=1700000000\n"
        "LOCK_MTIME=\n"
        "SSH_ACTIVITY_MTIME=\n"
        "---MNGR_DATA_JSON_START---\n"
        "{}\n"
        "---MNGR_DATA_JSON_END---\n"
        "---MNGR_PS_START---\n"
        "---MNGR_PS_END---\n"
        "TMUX_SESSION_PREFIX=mngr-\n"
        "TMUX_WINDOW_NAME=agent\n"
        "---MNGR_TMUX_PANES_START---\n"
        "mngr-test-agent::MNGR::::MNGR::agent::MNGR::0|claude|456\n"
        "---MNGR_TMUX_PANES_END---\n"
        "---MNGR_AGENT_MTIMES_START---\n"
        "1700000100 /mngr/agents/agent-123/activity/user\n"
        "1700000200 /mngr/agents/agent-123/activity/agent\n"
        "1700000050 /mngr/agents/agent-123/activity/start\n"
        "---MNGR_AGENT_MTIMES_END---\n"
        "---MNGR_AGENT_START:agent-123---\n"
        "---MNGR_AGENT_DATA_START---\n"
        '{"id": "agent-123", "name": "test-agent", "type": "claude", "command": "claude"}\n'
        "---MNGR_AGENT_DATA_END---\n"
        "ACTIVE=true\n"
        "URL=https://example.com\n"
        "---MNGR_AGENT_END---\n"
    )
    result = parse_listing_collection_output(output)
    agents = result["agents"]
    assert len(agents) == 1
    agent = agents[0]
    assert agent["data"]["id"] == "agent-123"
    assert agent["user_activity_mtime"] == 1700000100
    assert agent["agent_activity_mtime"] == 1700000200
    assert agent["start_activity_mtime"] == 1700000050
    assert agent["tmux_info"] == "0|claude|456"
    assert agent["is_active"] is True
    assert agent["url"] == "https://example.com"


def test_parse_listing_output_handles_malformed_agent_json() -> None:
    output = (
        "UPTIME=100\n"
        "---MNGR_AGENT_START:agent-bad---\n"
        "---MNGR_AGENT_DATA_START---\n"
        "not valid json{{\n"
        "---MNGR_AGENT_DATA_END---\n"
        "---MNGR_AGENT_END---\n"
    )
    result = parse_listing_collection_output(output)
    # Agent with malformed JSON should be skipped (no "data" key)
    assert len(result["agents"]) == 0


def test_parse_listing_output_extracts_ps_output() -> None:
    output = "UPTIME=100\n---MNGR_PS_START---\n  1   0 init\n100   1 sshd\n---MNGR_PS_END---\n"
    result = parse_listing_collection_output(output)
    assert "init" in result["ps_output"]
    assert "sshd" in result["ps_output"]


# _build_single_agent_details tests


def _make_host_details() -> HostDetails:
    return HostDetails(
        id=HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName("modal-test"),
    )


def test_build_single_agent_details_returns_agent_with_correct_state(
    testing_provider: ModalProviderInstance,
) -> None:
    """_build_single_agent_details sets lifecycle state from tmux info and ps output."""
    agent_id = str(AgentId.generate())
    agent_raw: dict = {
        "data": {
            "id": agent_id,
            "name": "test-agent",
            "type": "unknown-type",
            "command": "my-agent",
            "create_time": datetime.now(timezone.utc).isoformat(),
        },
        "tmux_info": "0|bash|100",
        "is_active": False,
    }
    result = testing_provider._build_single_agent_details(
        agent_raw=agent_raw,
        host_details=_make_host_details(),
        ssh_activity=None,
        ps_output="",
        idle_timeout_seconds=300,
        activity_sources=(ActivitySource.USER,),
        idle_mode=IdleMode.USER,
    )
    assert result is not None
    # pane shows bash shell, expected process is "my-agent" (not found) -> DONE
    assert result.state == AgentLifecycleState.DONE


def _build_listed_idle_agent_details(
    testing_provider: ModalProviderInstance, listing_fields: Mapping[str, str]
) -> AgentDetails | None:
    """The details of a listed agent between turns whose pane runs its process, its row extended by ``listing_fields``."""
    agent_raw: dict = {
        "data": {
            "id": str(AgentId.generate()),
            "name": "test-agent",
            "type": "unknown-type",
            "command": "my-agent",
            "create_time": datetime.now(timezone.utc).isoformat(),
        },
        "tmux_info": "0|my-agent|100",
        "is_active": False,
        **listing_fields,
    }
    return testing_provider._build_single_agent_details(
        agent_raw=agent_raw,
        host_details=_make_host_details(),
        ssh_activity=None,
        ps_output="",
        idle_timeout_seconds=300,
        activity_sources=(ActivitySource.USER,),
        idle_mode=IdleMode.USER,
    )


def test_build_single_agent_details_publishes_the_background_tasks_of_a_listed_agent(
    testing_provider: ModalProviderInstance,
) -> None:
    result = _build_listed_idle_agent_details(
        testing_provider,
        {"raw_background_tasks": "task-full\tseen:1767355200 kind:SHELL native_type:shell\ntask-bare\tpid:4821"},
    )
    assert result is not None
    assert result.state == AgentLifecycleState.RUNNING_BACKGROUND
    assert result.background_tasks == (
        BackgroundTask(
            name="task-full",
            kind=BackgroundTaskKind.SHELL,
            native_type="shell",
            last_seen_at=datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
        ),
        BackgroundTask(name="task-bare"),
    )


def test_build_single_agent_details_publishes_the_turn_end_of_a_listed_agent(
    testing_provider: ModalProviderInstance,
) -> None:
    result = _build_listed_idle_agent_details(testing_provider, {"raw_turn_end": FAILED_TURN_END_LINE})
    assert result is not None
    assert (result.state, result.turn_end) == (AgentLifecycleState.WAITING, FAILED_TURN_END)


def test_build_single_agent_details_publishes_the_session_title_of_a_listed_agent(
    testing_provider: ModalProviderInstance,
) -> None:
    result = _build_listed_idle_agent_details(testing_provider, {"session_title": "Fix the login bug"})
    assert result is not None
    assert result.session_title == "Fix the login bug"


def test_build_single_agent_details_reads_an_agent_listed_by_its_versioned_file_as_waiting_under_its_pid(
    testing_provider: ModalProviderInstance,
) -> None:
    agent_raw: dict = {
        "data": {
            "id": str(AgentId.generate()),
            "name": "test-agent",
            "type": VERSIONED_FILE_AGENT_TYPE,
            "command": "bash launch.sh",
            "create_time": datetime.now(timezone.utc).isoformat(),
        },
        "tmux_info": VERSIONED_FILE_AGENT_PANE_INFO,
        "is_active": False,
    }
    with versioned_file_agent_type_registered():
        result = testing_provider._build_single_agent_details(
            agent_raw=agent_raw,
            host_details=_make_host_details(),
            ssh_activity=None,
            ps_output=VERSIONED_FILE_AGENT_PS_OUTPUT,
            idle_timeout_seconds=300,
            activity_sources=(ActivitySource.USER,),
            idle_mode=IdleMode.USER,
        )
    assert result is not None
    assert (result.state, result.pid) == (AgentLifecycleState.WAITING, VERSIONED_FILE_AGENT_PID)


def test_build_single_agent_details_returns_none_for_missing_id(
    testing_provider: ModalProviderInstance,
) -> None:
    """_build_single_agent_details returns None when agent data has no id."""
    agent_raw: dict = {"data": {"name": "no-id-agent"}}
    result = testing_provider._build_single_agent_details(
        agent_raw=agent_raw,
        host_details=_make_host_details(),
        ssh_activity=None,
        ps_output="",
        idle_timeout_seconds=300,
        activity_sources=(ActivitySource.USER,),
        idle_mode=IdleMode.USER,
    )
    assert result is None
