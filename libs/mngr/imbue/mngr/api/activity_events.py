"""The ``mngr/activity`` event source, whose events make ``mngr observe`` re-read their host's agents at once.

Agent hooks append to it from shell, and mngr itself through ``record_agent_started``.
"""

import json
import shlex
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.imbue_common.event_envelope import EventEnvelope
from imbue.imbue_common.event_envelope import EventId
from imbue.imbue_common.event_envelope import EventSource
from imbue.imbue_common.event_envelope import EventType
from imbue.imbue_common.event_envelope import IsoTimestamp
from imbue.imbue_common.logging import format_nanosecond_iso_timestamp
from imbue.imbue_common.logging import generate_log_event_id
from imbue.imbue_common.pure import pure
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.hosts.background_tasks import CREATE_LOCK_GENERATION_FILE_NAME
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId

ACTIVITY_EVENT_SOURCE: Final[EventSource] = EventSource("mngr/activity")
AGENT_STARTED_EVENT_TYPE: Final[EventType] = EventType("agent_started")
_APPEND_TIMEOUT_SECONDS: Final[float] = 10.0


class AgentStartedActivityEvent(EventEnvelope):
    """An agent has just been started and is up."""

    agent_id: AgentId = Field(description="Id of the agent that was started")


@pure
def get_activity_events_path(host_dir: Path) -> Path:
    """Return the host's current activity events file."""
    return host_dir / "events" / ACTIVITY_EVENT_SOURCE / "events.jsonl"


def record_agent_started(host: OnlineHostInterface, agent_id: AgentId) -> None:
    """Remove the agent's create record and append an activity event saying ``agent_id`` was just started, so a running observer re-reads the host now.

    Observe reads a new agent when it first discovers it, which can be before the agent's process is up, so
    that read says the agent is STARTING until observe's next re-read of the host. It watches a local agent's
    process only from a read of its host, so after a restart of an agent it already knows it would miss the
    agent exiting again until some other activity on the host or the periodic full read. Call it once the
    agent's process is up. Failures are logged and swallowed: the start itself has succeeded.
    """
    event = AgentStartedActivityEvent(
        timestamp=IsoTimestamp(format_nanosecond_iso_timestamp(datetime.now(timezone.utc))),
        type=AGENT_STARTED_EVENT_TYPE,
        event_id=EventId(generate_log_event_id()),
        source=ACTIVITY_EVENT_SOURCE,
        agent_id=agent_id,
    )
    events_path = get_activity_events_path(host.host_dir)
    line = json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
    create_record_path = get_agent_state_dir_path(host.host_dir, agent_id) / CREATE_LOCK_GENERATION_FILE_NAME
    append_command = (
        f"rm -f {shlex.quote(str(create_record_path))}; "
        f"mkdir -p {shlex.quote(str(events_path.parent))} && "
        f"printf '%s\\n' {shlex.quote(line)} >> {shlex.quote(str(events_path))}"
    )
    try:
        result = host.execute_stateful_command(append_command, timeout_seconds=_APPEND_TIMEOUT_SECONDS)
    except (HostConnectionError, TimeoutError) as e:
        logger.warning("Failed to record that agent {} started: {}", agent_id, e)
        return
    if not result.success:
        logger.warning("Failed to record that agent {} started: {}", agent_id, result.stderr or result.stdout)
