import json
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostName
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.plugin_testing import PLACEHOLDER_AGENT_TYPE
from imbue.mngr.utils.plugin_testing import register_placeholder_agent_type
from imbue.mngr.utils.testing import get_short_random_string


def create_test_agent(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
    agent_config: AgentTypeConfig | None,
    agent_type: AgentTypeName | None,
    *,
    extra_data: Mapping[str, Any] | None,
    agent_class: type[BaseAgent[AgentTypeConfig]],
    is_type_registered: bool = True,
) -> BaseAgent[AgentTypeConfig]:
    """Create a test agent backed by a real local host filesystem.

    Bypasses ``host.create_agent_state`` so that ``agent_class`` can substitute
    a ``BaseAgent`` subclass (e.g. a test stub that records calls). For tests
    that don't need a subclass and just want a stopped agent on disk, prefer
    ``create_test_agent_state`` below.

    ``extra_data`` is merged into the agent's ``data.json`` after the default
    fields, so callers can inject things like ``ready_timeout_seconds``.

    By default the agent's type is registered as ``BaseAgent`` on the fly so
    that downstream resolution (e.g. ``check_agent_type_known``) treats it
    as a known type. Set ``is_type_registered=False`` to keep the type
    deliberately unregistered -- needed by tests that exercise the
    ``RUNNING_UNKNOWN_AGENT_TYPE`` lifecycle branch.
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))

    agent_id = AgentId.generate()
    agent_name = AgentName(f"test-agent-{get_short_random_string()}")
    resolved_type = agent_type or AgentTypeName(PLACEHOLDER_AGENT_TYPE)
    if is_type_registered:
        register_placeholder_agent_type(str(resolved_type))
    resolved_config = agent_config or AgentTypeConfig(command=CommandString("sleep 1000"))
    create_time = datetime.now(timezone.utc)

    agent_dir = get_agent_state_dir_path(local_provider.host_dir, agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)

    data: dict[str, Any] = {
        "id": str(agent_id),
        "name": str(agent_name),
        "type": str(resolved_type),
        "work_dir": str(temp_work_dir),
        "create_time": create_time.isoformat(),
        "start_on_boot": False,
    }
    if resolved_config.command is not None:
        data["command"] = str(resolved_config.command)
    if extra_data is not None:
        data.update(extra_data)
    data_path = agent_dir / "data.json"
    data_path.write_text(json.dumps(data, indent=2))

    return agent_class(
        id=agent_id,
        name=agent_name,
        agent_type=resolved_type,
        work_dir=temp_work_dir,
        create_time=create_time,
        host_id=host.id,
        host=host,
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=resolved_config,
    )


def create_test_agent_state(
    host: Host, work_dir: Path, name: str, agent_type: str = PLACEHOLDER_AGENT_TYPE
) -> AgentInterface:
    """Create a minimal agent state (without starting it) for testing.

    Creates the agent's data.json and state directory on the host without
    creating a tmux session or starting the agent process. Useful for tests
    that need an agent to exist but don't need it running. An ``agent_type``
    that is not registered yet is registered as a placeholder.
    """
    register_placeholder_agent_type(agent_type)
    options = CreateAgentOptions(
        name=AgentName(name),
        agent_type=AgentTypeName(agent_type),
        command=CommandString("sleep 1"),
    )
    return host.create_agent_state(work_dir, options)


def get_state_dir_of_agent_named(host: Host, agent_name: str) -> Path:
    """The state dir on ``host`` of its one agent named ``agent_name``."""
    (agent,) = [agent for agent in host.get_agents() if agent.name == agent_name]
    return get_agent_state_dir_path(host.host_dir, agent.id)


def create_agent_with_events_dir(
    per_host_dir: Path,
    agent_name: str,
    events_source: str | None = None,
    agent_type: str = PLACEHOLDER_AGENT_TYPE,
    labels: Mapping[str, str] | None = None,
) -> tuple[AgentId, Path]:
    """Create a minimal agent directory with an events subdirectory.

    Returns (agent_id, events_dir) where events_dir is ready for test files.
    If events_source is given, events_dir is per_host_dir/agents/<id>/events/<source>;
    otherwise it is per_host_dir/agents/<id>/events.
    """
    agent_id = AgentId.generate()
    agent_dir = get_agent_state_dir_path(per_host_dir, agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "id": str(agent_id),
        "name": agent_name,
        "type": agent_type,
        "command": "sleep 1",
        "work_dir": "/tmp/test",
        "create_time": "2026-01-01T00:00:00+00:00",
    }
    if labels is not None:
        data["labels"] = dict(labels)
    (agent_dir / "data.json").write_text(json.dumps(data))
    if events_source is not None:
        events_dir = agent_dir / "events" / events_source
    else:
        events_dir = agent_dir / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    return agent_id, events_dir


def write_common_transcript_events(
    events_dir: Path,
    events: list[dict[str, Any]],
) -> None:
    """Write a list of event dicts as JSONL to events.jsonl in the given directory."""
    (events_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


# A pre-ATIF stream, kept only to exercise the unsupported-old-format error paths
# (the reader and the doc-builder both refuse a stream carrying these retired record
# types). Tests that need a readable transcript use SAMPLE_ATIF_STREAM_EVENTS below.
LEGACY_SAMPLE_TRANSCRIPT_EVENTS: list[dict[str, Any]] = [
    {
        "timestamp": "2026-01-01T00:00:00Z",
        "type": "user_message",
        "event_id": "e1",
        "source": "claude/common_transcript",
        "role": "user",
        "content": "Hello",
    },
    {
        "timestamp": "2026-01-01T00:00:01Z",
        "type": "assistant_message",
        "event_id": "e2",
        "source": "claude/common_transcript",
        "role": "assistant",
        "text": "World",
        "tool_calls": [],
        "parts": [{"type": "text", "content": "World"}],
        "parts_ordered": True,
        "model": "test-model",
    },
    {
        "timestamp": "2026-01-01T00:00:02Z",
        "type": "tool_result",
        "event_id": "e3",
        "source": "claude/common_transcript",
        "tool_name": "Bash",
        "output": "ok",
        "is_error": False,
    },
]


# A minimal valid ATIF-shaped stream (header, user step, agent step with one tool
# call, and its streamed observation) for doc-builder and reader tests.
SAMPLE_ATIF_STREAM_EVENTS: list[dict[str, Any]] = [
    {
        "type": "header",
        "event_id": "header-" + "0" * 32,
        "emitter": "claude/common_transcript",
        "schema_version": "ATIF-v1.7",
    },
    {
        "type": "step",
        "event_id": "u1-user",
        "emitter": "claude/common_transcript",
        "timestamp": "2026-01-01T00:00:00Z",
        "source": "user",
        "message": "Hello",
    },
    {
        "type": "step",
        "event_id": "a1-assistant",
        "emitter": "claude/common_transcript",
        "timestamp": "2026-01-01T00:00:01Z",
        "source": "agent",
        "message": "World",
        "model_name": "test-model",
        "tool_calls": [{"tool_call_id": "call_1", "function_name": "Bash", "arguments": {"command": "echo ok"}}],
        "extra": {"finish_reason": "tool_use"},
    },
    {
        "type": "observation",
        "event_id": "a1-tool_result-call_1",
        "emitter": "claude/common_transcript",
        "timestamp": "2026-01-01T00:00:02Z",
        "results": [{"source_call_id": "call_1", "content": "ok", "extra": {"is_error": False, "tool_name": "Bash"}}],
    },
]


def create_agent_with_sample_transcript(
    per_host_dir: Path,
    agent_name: str,
    events: list[dict[str, Any]] | None = None,
) -> tuple[AgentId, Path]:
    """Create an agent with a populated common_transcript events file.

    Uses SAMPLE_ATIF_STREAM_EVENTS (header, user step, agent step, observation) if
    no events are provided. Returns (agent_id, events_dir).
    """
    agent_id, events_dir = create_agent_with_events_dir(
        per_host_dir,
        agent_name=agent_name,
        events_source="claude/common_transcript",
        agent_type="claude",
    )
    write_common_transcript_events(events_dir, events if events is not None else SAMPLE_ATIF_STREAM_EVENTS)
    return agent_id, events_dir


def create_agent_with_rotated_sample_transcript(
    per_host_dir: Path,
    agent_name: str,
) -> tuple[AgentId, Path]:
    """Create an agent whose SAMPLE_ATIF_STREAM_EVENTS stream has rotated mid-conversation.

    Rotation renames the stream file and opens an empty one, so the rotated segment holds
    the header and the turns written before the rename and the current file starts at the
    agent's reply. Returns (agent_id, events_dir).
    """
    agent_id, events_dir = create_agent_with_events_dir(
        per_host_dir,
        agent_name=agent_name,
        events_source="claude/common_transcript",
        agent_type="claude",
    )
    (events_dir / "events.jsonl.20260101000000000000").write_text(
        "".join(json.dumps(event) + "\n" for event in SAMPLE_ATIF_STREAM_EVENTS[:2])
    )
    write_common_transcript_events(events_dir, SAMPLE_ATIF_STREAM_EVENTS[2:])
    return agent_id, events_dir


def write_stub_claude_cli(bin_dir: Path, installed_plugin_ids: Sequence[str]) -> Path:
    """Write a fast stub ``claude`` executable into ``bin_dir`` and return its path.

    ``claude plugin list --json`` reports exactly ``installed_plugin_ids`` as
    installed; every other invocation succeeds silently. Extras CLI tests
    prepend ``bin_dir`` to PATH so the real command path is exercised end to
    end (subprocess spawn, JSON parsing) without paying the real ``claude``
    CLI's Node startup -- which on a contended CI sandbox can cross the global
    10s offload pytest-timeout -- and without depending on whether (and with
    which plugins) claude happens to be installed on the machine.
    """
    listing = json.dumps([{"id": plugin_id, "scope": "user", "enabled": True} for plugin_id in installed_plugin_ids])
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub_path = bin_dir / "claude"
    stub_path.write_text(
        f'#!/usr/bin/env bash\nif [ "$1" = "plugin" ] && [ "$2" = "list" ]; then\n  echo \'{listing}\'\nfi\nexit 0\n'
    )
    stub_path.chmod(0o755)
    return stub_path
