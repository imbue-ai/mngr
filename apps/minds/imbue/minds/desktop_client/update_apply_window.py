"""The apply window: suppress health/recovery for an update's apply step, and only that step.

The apply's reveal takes the workspace's services down for longer than the stuck
threshold, so without this the tracker goes STUCK over a healthy machine: the app
reports an outage, and unattended recovery aims a start at it. That start is an
idempotent ``mngr start`` that no-ops against a running host, never a bounce, so what
the window prevents is a false outage, not a broken apply. The workspace's own ``run.json`` (``apply_phase``,
``apply_updated_at``, read over ``mngr exec``) is the authority for whether an
apply is under way and for how long the window lasts; the prepare phase, which
leaves the live workspace untouched, gets normal outage handling.
"""

import shlex
import threading
import time
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import auto
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.in_workspace_mngr import build_in_workspace_command
from imbue.minds.desktop_client.in_workspace_mngr import build_in_workspace_mngr_command
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import ProbeGracePurpose
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.update_status import IN_FLIGHT_ACTIVITIES
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import parse_update_run_record
from imbue.minds.desktop_client.update_status import parse_update_run_status
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.desktop_client.workspace_routes import READ_UPDATE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateRun
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateState
from imbue.minds.desktop_client.workspace_routes import call_workspace_route
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateStateStore
from imbue.minds.errors import MindError
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs.program_support import BACKGROUND_TASKS_CLI_PATH
from imbue.minds.workspace_programs.update_dispatcher import DISPATCHER_ARCHIVE_PATH
from imbue.minds.workspace_programs.update_protocol import BUSY_CHAT_IDS_FIELD
from imbue.minds.workspace_programs.update_protocol import BUSY_MODE
from imbue.minds.workspace_programs.update_protocol import DISPATCHER_CRON_NAME
from imbue.minds.workspace_programs.update_protocol import LIVE_CRON_DIRECTORY
from imbue.minds.workspace_programs.update_protocol import RUN_RECORD_PATH
from imbue.minds.workspace_programs.update_protocol import UPDATE_COMMAND_RESULT_MARKER
from imbue.minds.workspace_programs.workspace_command_contract import BACKGROUND_TASKS
from imbue.minds.workspace_programs.workspace_command_contract import BackgroundTasksFormat
from imbue.minds.workspace_programs.workspace_command_contract import background_tasks_list_arguments
from imbue.minds.workspace_programs.workspace_command_contract import command_argv
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.utils.thread_cleanup import start_mngr_thread

# Written by ``update_self.py run-status``; relative to the work_dir ``mngr exec`` lands in.
RUN_STATUS_PATH: Final[str] = RUN_RECORD_PATH

# Mirrors ``DEFAULT_RECOVER_GRACE_SECONDS`` in the template's ``update_apply_contract.py``: how long
# a *dead* apply may go without restamping before the workspace's own recovery rolls it back. This
# window is the harsher of the two, deliberately: the app reads only the run record, never the
# marker, so it has no pid to test and hands a machine back to recovery on the restamp age alone.
APPLY_GRACE_SECONDS: Final[float] = 600.0

# Fallback window when the record's ``apply_updated_at`` could not be read.
DEFAULT_APPLY_WINDOW_SECONDS: Final[float] = 360.0

_EXPIRY_PASS_INTERVAL_SECONDS: Final[float] = 10.0

# Low so an unreachable workspace does not hold the stuck edge's callback thread.
_RUN_PROBE_TIMEOUT_SECONDS: Final[float] = 30.0

# STOPPED is what an agent with no tmux session reports (a container restart leaves
# that behind), so it counts as ended alongside DONE. Anything unlisted reads as running.
_ENDED_AGENT_STATES: Final[frozenset[str]] = frozenset(
    {AgentLifecycleState.DONE.value, AgentLifecycleState.STOPPED.value}
)

# Public: a wire format tests standing in for a workspace must spell identically.
RUN_BEGIN_SENTINEL: Final[str] = "MNGR_UPDATE_RUN_BEGIN"
RUN_END_SENTINEL: Final[str] = "MNGR_UPDATE_RUN_END"
AGENTS_BEGIN_SENTINEL: Final[str] = "MNGR_UPDATE_AGENTS_BEGIN"
AGENTS_END_SENTINEL: Final[str] = "MNGR_UPDATE_AGENTS_END"
# Printed when the in-container ``mngr`` could not answer (an apply replaces it mid-run),
# so "could not look" is never mistaken for "no agents".
AGENTS_FAILED_SENTINEL: Final[str] = "MNGR_UPDATE_AGENTS_FAILED"
BUSY_BEGIN_SENTINEL: Final[str] = "MNGR_UPDATE_BUSY_BEGIN"
BUSY_END_SENTINEL: Final[str] = "MNGR_UPDATE_BUSY_END"
# Printed when the workspace's cron runs the update dispatcher, whose watchdog restarts a stopped lead.
WATCHDOG_INSTALLED_SENTINEL: Final[str] = "MNGR_UPDATE_WATCHDOG_INSTALLED"

# The CLI's share of the probe's budget: against a restarting chat app it can spend 3s connecting and
# 10s reading before it falls back to the marker files. One cut off prints nothing, so no chat reads busy.
_BACKGROUND_TASKS_TIMEOUT_SECONDS: Final[int] = 10

# What a workspace that works out its own run's state says of a run it still holds: under way, or stalled.
_WORKSPACE_DECIDED_ACTIVITIES: Final[frozenset[UpdateActivity]] = frozenset(
    {
        UpdateActivity.RUNNING,
        UpdateActivity.WAITING,
        UpdateActivity.APPLYING,
        UpdateActivity.FINISHING,
        UpdateActivity.STALLED,
    }
)

# The bare `echo` keeps the end sentinel on its own line when the record has no trailing newline.
_RUN_RECORD_READ_SCRIPT: Final[str] = (
    f"echo {RUN_BEGIN_SENTINEL}; cat {shlex.quote(RUN_STATUS_PATH)} 2>/dev/null; echo; echo {RUN_END_SENTINEL}"
)


class UpdateAgentLiveness(UpperCaseStrEnum):
    """Whether an update run's chat agent is still there in the workspace."""

    ALIVE = auto()
    STOPPED = auto()
    """Listed, but not running: stopped or exited, as a workspace restart leaves every chat. A message restarts it."""
    GONE = auto()
    """Not listed at all: its chat was deleted."""
    UNKNOWN = auto()
    """The probe could not answer. Never read as GONE: that would unlock a live run's row."""


class UpdateRunProbe(FrozenModel):
    """One workspace's answer to "is an update actually still happening here?"."""

    is_probe_answered: bool = Field(
        description="Whether the probe ran at all; False means the workspace is unreachable"
    )
    run_status: UpdateRunStatus | None = Field(
        default=None, description="The parsed run-status record, None when absent or unreadable"
    )
    agent_liveness: UpdateAgentLiveness = Field(
        default=UpdateAgentLiveness.UNKNOWN, description="Whether the run's chat agent is still there"
    )
    is_agent_waiting: bool = Field(
        default=False,
        description="Whether the run reads as alive but idle: its chat agent reported WAITING with its chat not "
        "busy (no turn in flight and no background task pending), and so did any worker the record names (or that "
        "worker is gone). An agent whose state could not be read reads as running rather than waiting, on the same "
        "bias as the rest",
    )
    chat_agent_id: str = Field(
        default="", description="The run's chat's id as the listing gives it, for opening it; '' when not listed"
    )
    is_watchdog_installed: bool = Field(
        default=False,
        description="Whether the workspace's cron runs the update watchdog, which restarts a stopped lead",
    )
    activity: UpdateActivity | None = Field(
        default=None,
        description="What the workspace itself says the row's run is doing, for a workspace that answered its "
        "update read: RUNNING, WAITING, APPLYING or FINISHING, or STALLED, which it also is when the workspace "
        "holds no run of the row's under way. None for a workspace probed by command, whose listing the "
        "liveness, the waiting and the watchdog fields describe",
    )
    is_chat_gone: bool = Field(
        default=False,
        description="Whether the workspace itself says the run's chat was deleted; False for a workspace probed "
        "by command, where a GONE liveness says so",
    )

    @property
    def is_apply_in_progress(self) -> bool:
        """Whether an apply is landing: the record says so, whichever run's record it is, or the workspace does."""
        is_record_applying = self.run_status is not None and self.run_status.is_apply_in_progress
        return is_record_applying or self.activity is UpdateActivity.APPLYING

    @property
    def apply_updated_at(self) -> datetime | None:
        """When the apply last moved, for sizing the window; None when unreadable or no apply."""
        return self.run_status.apply_updated_at if self.run_status is not None else None

    @property
    def is_run_alive(self) -> bool:
        """Whether the evidence says a run is still going; unanswered and UNKNOWN count as alive, and a stopped
        lead does where the watchdog will restart it."""
        if not self.is_probe_answered or self.is_apply_in_progress:
            return True
        if self.activity is not None:
            return self.activity is not UpdateActivity.STALLED
        match self.agent_liveness:
            case UpdateAgentLiveness.GONE:
                return False
            case UpdateAgentLiveness.STOPPED:
                return self.is_watchdog_installed
            case UpdateAgentLiveness.ALIVE | UpdateAgentLiveness.UNKNOWN:
                return True
            case _ as unreachable:
                assert_never(unreachable)


def build_update_run_probe_args(workspace_address: str) -> list[str]:
    """Build the ``mngr`` CLI args for the combined run-status + agent + busy-chat probe.

    The liveness poll needs every fact for every run, so they share one exec. The
    listing is unfiltered and matched app-side so a chat name never lands in a CEL filter.
    """
    inner_list = build_in_workspace_mngr_command(["list", "--format", "{name}\t{state}\t{id}\t{labels.chat_id}"])
    inner_busy = build_in_workspace_command(
        [
            "timeout",
            str(_BACKGROUND_TASKS_TIMEOUT_SECONDS),
            *command_argv(BACKGROUND_TASKS, background_tasks_list_arguments(BackgroundTasksFormat.TSV)),
        ]
    )
    # CLEANUP: drop this fallback (and the answer it prints, which ``_parse_busy_agents`` reads) once
    # ``OLDEST_IN_PLACE_UPDATABLE_VERSION`` reaches minds-v0.8.7, the first release that ships the CLI.
    inner_busy_from_markers = build_in_workspace_command(
        ["timeout", str(_BACKGROUND_TASKS_TIMEOUT_SECONDS), "python3", DISPATCHER_ARCHIVE_PATH, BUSY_MODE]
    )
    script = (
        f"{_RUN_RECORD_READ_SCRIPT}; "
        f"echo {AGENTS_BEGIN_SENTINEL}; "
        f"{inner_list} 2>/dev/null || echo {AGENTS_FAILED_SENTINEL}; "
        f"echo {AGENTS_END_SENTINEL}; "
        f"echo {BUSY_BEGIN_SENTINEL}; "
        f"if test -f {shlex.quote(BACKGROUND_TASKS_CLI_PATH)}; then {inner_busy}; "
        f"else {inner_busy_from_markers}; fi 2>/dev/null || true; "
        f"echo {BUSY_END_SENTINEL}; "
        f"test -f {shlex.quote(LIVE_CRON_DIRECTORY + '/' + DISPATCHER_CRON_NAME)} && echo {WATCHDOG_INSTALLED_SENTINEL}; true"
    )
    return ["exec", "--agent", workspace_address, script, "--no-start"]


def build_update_run_record_args(workspace_address: str) -> list[str]:
    """Build the ``mngr`` CLI args that read only the run record, for the reads that must be quick.

    The agent listing and the busy-chat read are the slow parts of the full probe (an in-workspace
    ``mngr`` and a chat app that may be restarting with the services), and these readers only ask
    whether an apply is under way.
    """
    return ["exec", "--agent", workspace_address, _RUN_RECORD_READ_SCRIPT, "--no-start"]


def _section(lines: list[str], begin: str, end: str) -> list[str] | None:
    """The raw lines between two sentinel lines, or None when either is missing."""
    stripped = [line.strip() for line in lines]
    if begin not in stripped or end not in stripped:
        return None
    begin_index = stripped.index(begin)
    end_index = stripped.index(end)
    if end_index < begin_index:
        return None
    return lines[begin_index + 1 : end_index]


class _ListedAgent(FrozenModel):
    """One agent as the probe's listing gives it."""

    name: str = Field(description="The agent's name")
    state: str = Field(description="Its lifecycle state as listed; '' when the line carried none")
    agent_id: str = Field(description="Its id; '' when the line carried none")
    chat_id: str = Field(description="Its ``chat_id`` label; '' when it has none or the line carried none")


class _BusyAgents(FrozenModel):
    """The agents whose chats the workspace reports busy, i.e. that will resume on their own."""

    names: frozenset[str] = Field(description="Busy agents the chat app named")
    agent_ids: frozenset[str] = Field(
        description="Busy agents known only by id: the CLI's file fallback, which takes a chat's id as its agent's"
    )
    chat_ids: frozenset[str] = Field(
        description="The busy chats the file fallback reports, matched against each agent's ``chat_id`` label so "
        "an agent the chat was handed off to counts too"
    )

    def includes(self, agent: _ListedAgent) -> bool:
        return (
            agent.name in self.names
            or (bool(agent.agent_id) and agent.agent_id in self.agent_ids)
            or (bool(agent.chat_id) and agent.chat_id in self.chat_ids)
        )


def _listed_agents(listing_lines: list[str]) -> list[_ListedAgent]:
    """Every agent the listing names, in its order."""
    agents: list[_ListedAgent] = []
    for line in listing_lines:
        name, _, rest = line.partition("\t")
        if not name.strip():
            continue
        state, _, rest = rest.partition("\t")
        agent_id, _, chat_id = rest.partition("\t")
        agents.append(
            _ListedAgent(name=name.strip(), state=state.strip(), agent_id=agent_id.strip(), chat_id=chat_id.strip())
        )
    return agents


def _listed_agent(agents: list[_ListedAgent], agent_name: str) -> _ListedAgent | None:
    """``agent_name`` as listed, or None when it is not listed."""
    for agent in agents:
        if agent.name == agent_name:
            return agent
    return None


def _run_lead(agents: list[_ListedAgent], chat_agent_name: str, chat_agent_id: str) -> _ListedAgent | None:
    """The run's lead: by the name the row holds, else by the chat id the row knows for it.

    Renaming a chat renames its agent, so the row's name can go stale under a live lead; its
    chat id does not. A chat that moved to a new agent lists its ended predecessor beside it.
    """
    lead = _listed_agent(agents, chat_agent_name)
    if lead is not None or not chat_agent_id:
        return lead
    members = [agent for agent in agents if chat_agent_id in (agent.agent_id, agent.chat_id)]
    live = [agent for agent in members if agent.state not in _ENDED_AGENT_STATES]
    return (live or members or [None])[0]


def _parse_busy_agents(busy_lines: list[str] | None) -> _BusyAgents:
    """The busy agents in ``background_tasks.py list --format tsv`` output; none when it printed nothing.

    Each line is one chat with pending tasks: chat id, active agent id, active agent name,
    ``true``/``false`` busy, task count. A template that predates the CLI gets the dispatcher's
    ``busy`` answer instead, whose chats count the way the CLI's file fallback reports them.
    """
    names: set[str] = set()
    agent_ids: set[str] = set()
    chat_ids: set[str] = set()
    # CLEANUP: drop this branch with the probe's marker fallback in ``build_update_run_probe_args``.
    busy_answer = extract_marker_json("\n".join(busy_lines or []), UPDATE_COMMAND_RESULT_MARKER)
    if busy_answer is not None:
        busy_chat_ids = busy_answer.get(BUSY_CHAT_IDS_FIELD)
        marker_chat_ids = (
            frozenset(str(chat_id) for chat_id in busy_chat_ids) if isinstance(busy_chat_ids, list) else frozenset()
        )
        return _BusyAgents(names=frozenset(), agent_ids=marker_chat_ids, chat_ids=marker_chat_ids)
    for line in busy_lines or []:
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) < 4 or fields[3] != "true":
            continue
        if fields[2]:
            names.add(fields[2])
            continue
        if fields[1]:
            agent_ids.add(fields[1])
        if fields[0]:
            chat_ids.add(fields[0])
    return _BusyAgents(names=frozenset(names), agent_ids=frozenset(agent_ids), chat_ids=frozenset(chat_ids))


def _is_idle(agent: _ListedAgent, busy_agents: _BusyAgents) -> bool:
    """Whether nothing will move ``agent`` but the user: WAITING, with no turn or background task to resume it."""
    return agent.state == AgentLifecycleState.WAITING.value and not busy_agents.includes(agent)


def _classify_agent_listing(
    agents: list[_ListedAgent], chat_agent: _ListedAgent | None, worker_agent_name: str, busy_agents: _BusyAgents
) -> tuple[UpdateAgentLiveness, bool]:
    """The run's chat agent's liveness (and whether the run is WAITING) from the listing.

    An answered listing that does not carry the lead is GONE, since an ended chat stays listed (STOPPED).

    An idle lead is only "waiting" when it is not busy and its named worker is not moving
    either: the lead sits idle for most of the run while a background worker does the
    merge, or while a command it started in the background runs.
    """
    if chat_agent is None:
        return UpdateAgentLiveness.GONE, False
    if chat_agent.state in _ENDED_AGENT_STATES:
        return UpdateAgentLiveness.STOPPED, False
    if not _is_idle(chat_agent, busy_agents):
        return UpdateAgentLiveness.ALIVE, False
    worker = _listed_agent(agents, worker_agent_name) if worker_agent_name else None
    is_worker_moving = (
        worker is not None and worker.state not in _ENDED_AGENT_STATES and not _is_idle(worker, busy_agents)
    )
    return UpdateAgentLiveness.ALIVE, not is_worker_moving


def active_chat_agent_names(stdout: str, excluded_agents: frozenset[str]) -> list[str] | None:
    """The chats a machine restart would interrupt, from the run probe's output; None when the listing did not answer.

    A chat counts when its agent is RUNNING, or WAITING with a turn or background
    task that will resume it; one whose state could not be read counts too, since
    it may be mid-turn. ``excluded_agents`` name, by agent name or id, the agents
    that are not chats (the workspace's own services agent, which is always running).
    """
    lines = stdout.splitlines()
    agent_lines = _section(lines, AGENTS_BEGIN_SENTINEL, AGENTS_END_SENTINEL)
    stripped = [line.strip() for line in agent_lines or [] if line.strip()]
    if agent_lines is None or AGENTS_FAILED_SENTINEL in stripped:
        return None
    busy_agents = _parse_busy_agents(_section(lines, BUSY_BEGIN_SENTINEL, BUSY_END_SENTINEL))
    return [
        agent.name
        for agent in _listed_agents(stripped)
        if agent.name not in excluded_agents
        and agent.agent_id not in excluded_agents
        and agent.state not in _ENDED_AGENT_STATES
        and not _is_idle(agent, busy_agents)
    ]


def parse_update_run_probe(stdout: str, chat_agent_name: str, chat_agent_id: str = "") -> UpdateRunProbe:
    """Classify the probe's output; missing run sentinels mean unanswered, not "no run".

    ``chat_agent_id`` is the run's chat's id as the row knows it ('' for none), which finds a lead
    whose chat was renamed. With no chat name to look for the liveness is UNKNOWN, not GONE:
    nothing in the listing can be attributed to the run, and GONE would unlock a live run's row.
    """
    lines = stdout.splitlines()
    run_lines = _section(lines, RUN_BEGIN_SENTINEL, RUN_END_SENTINEL)
    if run_lines is None:
        return UpdateRunProbe(is_probe_answered=False)
    run_text = "\n".join(run_lines).strip()
    run_status = parse_update_run_status(run_text) if run_text else None
    # Only this run's own record may vouch for a worker.
    is_records_run = run_status is not None and bool(chat_agent_name) and run_status.chat_agent_name == chat_agent_name
    worker_agent_name = run_status.worker_agent_name if is_records_run and run_status is not None else ""
    agent_lines = _section(lines, AGENTS_BEGIN_SENTINEL, AGENTS_END_SENTINEL)
    listed_chat_agent_id = ""
    stripped = [line.strip() for line in agent_lines or [] if line.strip()]
    if agent_lines is None or AGENTS_FAILED_SENTINEL in stripped or not chat_agent_name:
        liveness, is_waiting = UpdateAgentLiveness.UNKNOWN, False
    else:
        agents = _listed_agents(stripped)
        lead = _run_lead(agents, chat_agent_name, chat_agent_id)
        busy_agents = _parse_busy_agents(_section(lines, BUSY_BEGIN_SENTINEL, BUSY_END_SENTINEL))
        liveness, is_waiting = _classify_agent_listing(agents, lead, worker_agent_name, busy_agents)
        if lead is not None:
            listed_chat_agent_id = lead.chat_id or lead.agent_id
    return UpdateRunProbe(
        is_probe_answered=True,
        run_status=run_status,
        agent_liveness=liveness,
        is_agent_waiting=is_waiting,
        chat_agent_id=listed_chat_agent_id,
        is_watchdog_installed=WATCHDOG_INSTALLED_SENTINEL in (line.strip() for line in lines),
    )


def _is_shown_run_the_rows(
    shown: WorkspaceUpdateRun, chat_agent_name: str, chat_agent_id: str, recurrence_id: str
) -> bool:
    """Whether the run the workspace shows is the row's: by the recurrence ids when both carry one, else by the
    chat's name or id, which are a run's own outside a recurring chat and on a template that reports no id."""
    if shown.recurrence_id and recurrence_id:
        return shown.recurrence_id == recurrence_id
    # CLEANUP: once ``OLDEST_IN_PLACE_UPDATABLE_VERSION`` is a template whose update read reports the run's recurrence
    # id, a shown run and a row of which only one carries a recurrence id are two runs: match by name or chat id only
    # where neither does.
    return shown.chat_agent_name == chat_agent_name or (bool(chat_agent_id) and shown.chat_id == chat_agent_id)


def update_run_probe_from_state(
    state: WorkspaceUpdateState, chat_agent_name: str, chat_agent_id: str = "", *, recurrence_id: str
) -> UpdateRunProbe:
    """What a workspace's own answer about its updates says of the run under ``chat_agent_name``.

    The workspace works out what its run is doing, so no listing is read here. One that holds no run of that
    chat's under way says the run is gone with no verdict of its own, which is STALLED. With no chat name to look
    for nothing in the answer can be attributed to the run, so only the record is read.

    ``chat_agent_id`` is the run's chat's id as the row knows it ('' for none): renaming a chat renames its
    agent, so the row's name can go stale under a live run, and its chat id does not. ``recurrence_id`` is the
    row's run's recurrence ('' for none): every update in the Updates chat shows under the same name and chat
    id, so the run on show is a later update's when it names another recurrence.
    """
    record = state.run_record
    run_status = parse_update_run_record(record) if record is not None else None
    if not chat_agent_name:
        return UpdateRunProbe(is_probe_answered=True, run_status=run_status)
    shown = state.run
    is_rows_run = shown is not None and _is_shown_run_the_rows(shown, chat_agent_name, chat_agent_id, recurrence_id)
    run = shown if is_rows_run else None
    is_run_under_way = run is not None and state.activity in _WORKSPACE_DECIDED_ACTIVITIES
    return UpdateRunProbe(
        is_probe_answered=True,
        run_status=run_status,
        activity=state.activity if is_run_under_way else UpdateActivity.STALLED,
        chat_agent_id=run.chat_id if run is not None else "",
        is_chat_gone=run is not None and run.is_chat_gone,
    )


class UpdateApplyWindowManager(MutableModel):
    """Owns the apply window: when it is open, who it silences, and how it ends."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    tracker: SystemInterfaceHealthTracker = Field(frozen=True, description="Whose probe grace the window arms.")
    store: WorkspaceUpdateStateStore = Field(frozen=True, description="Where the applying/stalled activity lands.")
    mngr_caller: MngrCaller = Field(frozen=True, description="Runs the run-status + agent probe.")
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description="Reads a workspace's update state from its own routes; None probes by mngr exec alone.",
    )
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Places the probed machine's host.")
    concurrency_group: ConcurrencyGroup = Field(frozen=True, description="Parent group for the expiry pass.")
    dispatch_recovery: Callable[[AgentId], None] = Field(
        frozen=True,
        description="The unattended-recovery hand-off for a window that expired with the machine still stuck: "
        "an idempotent ``mngr start``, never a bounce.",
    )
    fallback_window_seconds: float = Field(
        default=DEFAULT_APPLY_WINDOW_SECONDS,
        description="How long one apply window stays open when the apply's restamp time could not be read.",
    )

    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _deadline_by_agent: dict[str, float] = PrivateAttr(default_factory=dict)
    _onset_check_agent_ids: set[str] = PrivateAttr(default_factory=set)
    _stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _is_started: bool = PrivateAttr(default=False)

    def model_post_init(self, __context: object) -> None:
        self.tracker.add_on_failure_run_onset_callback(self._on_outage_onset)

    def _on_outage_onset(self, agent_id: AgentId) -> None:
        """Read the run record at an outage's first failure, off the probe loop's thread.

        An apply takes the services down within a second of starting, long before the poll
        can see it, so without this the machine reads as stuck until the stuck edge asks.
        The outage is held back while the read is out, since a remote read can outlast the
        stuck threshold; an outage with no apply under way is convicted once it answers.

        An outage that starts while the window is open is held back until the window's
        deadline, and the record is still read: the machine answering ends the tracker's
        grace but not the window, and one window can hold more than one outage (an apply
        that rolls back, then its retry). The poll may have seen the rollback in between,
        so only the retry's own record says the workspace is applying again, and for how long.
        """
        aid_str = str(agent_id)
        is_run_in_flight = self.store.get(agent_id).is_run_in_flight
        with self._lock:
            window_deadline = self._deadline_by_agent.get(aid_str) if self._is_window_open_locked(aid_str) else None
            is_reading = aid_str in self._onset_check_agent_ids
            is_check_started = is_run_in_flight and not is_reading
            if is_check_started or is_reading:
                # A read out (this outage's, or an earlier one's) holds the outage and ends the
                # grace itself, so the window's deadline must not cut its hold short.
                if is_check_started:
                    self._onset_check_agent_ids.add(aid_str)
                grace_deadline = max(window_deadline or 0.0, time.monotonic() + _RUN_PROBE_TIMEOUT_SECONDS)
            elif window_deadline is None:
                return
            else:
                grace_deadline = window_deadline
            # Under the lock so a window opening meanwhile arms its own, longer grace after this one.
            self.tracker.begin_probe_grace(agent_id, ProbeGracePurpose.UPDATE_APPLY, grace_deadline)
        if window_deadline is not None:
            logger.info("Held back an outage of {}: it began inside its open update apply window", agent_id)
        if not is_check_started:
            return
        start_mngr_thread(
            self.concurrency_group,
            target=self._check_apply_at_outage_onset,
            args=(agent_id,),
            name=f"update-apply-onset-{aid_str}",
            daemon=True,
            # The check logs its own failures; a crash must not poison the root group.
            is_checked=False,
        )

    def _check_apply_at_outage_onset(self, agent_id: AgentId) -> None:
        aid_str = str(agent_id)
        try:
            probe = self.probe_run_record(agent_id)
            if probe.is_apply_in_progress:
                logger.info("Saw the update apply under way in {} at its outage's first failure", agent_id)
                self.open_window(agent_id, apply_updated_at=probe.apply_updated_at)
        except (MindError, MngrError, OSError, RuntimeError, ValueError) as e:
            logger.opt(exception=e).warning("Reading the update run record of {} at its outage failed", agent_id)
        finally:
            # Under the lock so a window another path opens meanwhile keeps its grace.
            with self._lock:
                self._onset_check_agent_ids.discard(aid_str)
                if not self._is_window_open_locked(aid_str):
                    self.tracker.end_probe_grace(agent_id, ProbeGracePurpose.UPDATE_APPLY)

    def start(self) -> None:
        """Start the expiry pass strand. Idempotent."""
        if self._is_started:
            return
        self._is_started = True
        self.concurrency_group.start_new_thread(
            target=self._run_expiry_loop,
            name="update-apply-window",
            daemon=True,
            # The loop logs its own failures; a crash must not poison the root group.
            is_checked=False,
        )

    def stop(self) -> None:
        """Stop the expiry pass strand (it exits at its next wake)."""
        self._stop_event.set()

    def _window_seconds_for(self, apply_updated_at: datetime | None) -> float:
        """Restamp plus the template's grace, floored at one expiry interval so a stale apply
        still declines this instant's dispatch rather than opening an already-expired window."""
        if apply_updated_at is None:
            return self.fallback_window_seconds
        stale_at = apply_updated_at + timedelta(seconds=APPLY_GRACE_SECONDS)
        remaining = (stale_at - datetime.now(timezone.utc)).total_seconds()
        return max(remaining, _EXPIRY_PASS_INTERVAL_SECONDS)

    def open_window(self, agent_id: AgentId, *, apply_updated_at: datetime | None = None) -> None:
        """Arm the window for an apply the workspace reported: probe grace on, activity APPLYING.

        Re-arming extends the deadline rather than stacking. The row moves only while a
        run still owns it, so a verdict that landed during the guard's probe is kept.
        """
        self._arm_window(agent_id, apply_updated_at=apply_updated_at)
        self.store.set_activity(agent_id, UpdateActivity.APPLYING, only_from=IN_FLIGHT_ACTIVITIES)

    def _arm_window(self, agent_id: AgentId, *, apply_updated_at: datetime | None) -> None:
        """Arm the probe grace and the deadline, leaving the row's activity alone."""
        aid_str = str(agent_id)
        window_seconds = self._window_seconds_for(apply_updated_at)
        now = time.monotonic()
        deadline = now + window_seconds
        with self._lock:
            was_open = aid_str in self._deadline_by_agent
            self._deadline_by_agent[aid_str] = deadline
            # A record read still out holds its outage for the read's budget, which a stale
            # apply's window is shorter than, and ends the grace itself.
            is_reading = aid_str in self._onset_check_agent_ids
            grace_deadline = max(deadline, now + _RUN_PROBE_TIMEOUT_SECONDS) if is_reading else deadline
            self.tracker.begin_probe_grace(agent_id, ProbeGracePurpose.UPDATE_APPLY, grace_deadline)
        if was_open:
            logger.debug("Extended the update apply window for {} ({:.0f}s)", agent_id, window_seconds)
        else:
            logger.info("Opened the update apply window for {} ({:.0f}s)", agent_id, window_seconds)

    def close_window(self, agent_id: AgentId, *, reason: str) -> None:
        """Disarm the window for ``agent_id``. Idempotent."""
        aid_str = str(agent_id)
        with self._lock:
            was_open = self._deadline_by_agent.pop(aid_str, None) is not None
        self.tracker.end_probe_grace(agent_id, ProbeGracePurpose.UPDATE_APPLY)
        if was_open:
            logger.info("Closed the update apply window for {} ({})", agent_id, reason)

    def is_window_open(self, agent_id: AgentId) -> bool:
        """Whether an unexpired window is armed for ``agent_id``."""
        with self._lock:
            return self._is_window_open_locked(str(agent_id))

    def _is_window_open_locked(self, aid_str: str) -> bool:
        """Whether an unexpired window is armed for ``aid_str``. Must hold ``self._lock``."""
        deadline = self._deadline_by_agent.get(aid_str)
        return deadline is not None and time.monotonic() < deadline

    def should_decline_recovery_dispatch(self, agent_id: AgentId) -> bool:
        """The dispatcher's race guard, answered on the stuck edge; no probe unless a run is in flight."""
        if self.is_window_open(agent_id):
            return True
        if not self.store.get(agent_id).is_run_in_flight:
            return False
        probe = self.probe_run_record(agent_id)
        if probe.is_apply_in_progress:
            logger.info("Declined unattended recovery for {}: its update's apply is under way", agent_id)
            self.open_window(agent_id, apply_updated_at=probe.apply_updated_at)
            return True
        # The probe can take its whole budget, and a machine that answered again in the
        # meantime has no outage left to recover or to stand back from.
        if self.tracker.get_health(agent_id) is not AgentHealth.STUCK:
            logger.info(
                "Declined unattended recovery for {}: it was no longer stuck once asked about its update", agent_id
            )
            return True
        if probe.is_probe_answered:
            logger.info(
                "Machine {} is stuck with an update in flight but no apply under way; treating it as a real outage",
                agent_id,
            )
            return False
        # Unreachable is not evidence of "no apply", but not evidence of one either, so the row
        # keeps saying the run is preparing. Arming (not just declining) matters: the stuck edge
        # fires once per episode, so only the window's expiry can still recover a machine that
        # really did die.
        logger.info(
            "Declined unattended recovery for {}: its update is in flight and it could not say "
            "whether an apply is under way",
            agent_id,
        )
        self._arm_window(agent_id, apply_updated_at=None)
        return True

    def probe_run(self, agent_id: AgentId) -> UpdateRunProbe:
        """Ask the workspace whether an update is still happening in it."""
        call = call_workspace_route(self.workspace_routes, agent_id, READ_UPDATE, None, _RUN_PROBE_TIMEOUT_SECONDS)
        match call.reach:
            case WorkspaceRouteReach.NOT_SERVED:
                # CLEANUP: drop this command (and ``build_update_run_probe_args``, where the kernel fix no
                # longer needs it) once OLDEST_IN_PLACE_UPDATABLE_VERSION reaches the first template release
                # that serves the workspace routes: until then an update running in an older workspace is
                # probed this way.
                return self._probe(agent_id, build_update_run_probe_args)
            case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED | WorkspaceRouteReach.NEWER_WORKSPACE:
                logger.debug("The update read of {} did not answer: {}", agent_id, call.failure_detail)
                return UpdateRunProbe(is_probe_answered=False)
            case WorkspaceRouteReach.SERVED:
                if call.answer is None:
                    return UpdateRunProbe(is_probe_answered=False)
                state = self.store.get(agent_id)
                return update_run_probe_from_state(
                    call.answer,
                    state.chat_agent_name,
                    state.chat_agent_id,
                    recurrence_id=self.store.run_recurrence_id(agent_id),
                )
            case _ as unreachable:
                assert_never(unreachable)

    def probe_run_record(self, agent_id: AgentId) -> UpdateRunProbe:
        """Read only the workspace's run record; nothing else is asked, so the agent liveness reads UNKNOWN."""
        call = call_workspace_route(self.workspace_routes, agent_id, READ_UPDATE, None, _RUN_PROBE_TIMEOUT_SECONDS)
        match call.reach:
            case WorkspaceRouteReach.NOT_SERVED:
                # CLEANUP: drop this command (and ``build_update_run_record_args``) once
                # OLDEST_IN_PLACE_UPDATABLE_VERSION reaches the first template release that serves the
                # workspace routes.
                return self._probe(agent_id, build_update_run_record_args)
            case WorkspaceRouteReach.NOT_REACHED | WorkspaceRouteReach.FAILED | WorkspaceRouteReach.NEWER_WORKSPACE:
                logger.debug("The run record read of {} did not answer: {}", agent_id, call.failure_detail)
                return UpdateRunProbe(is_probe_answered=False)
            case WorkspaceRouteReach.SERVED:
                if call.answer is None:
                    return UpdateRunProbe(is_probe_answered=False)
                record = call.answer.run_record
                return UpdateRunProbe(
                    is_probe_answered=True, run_status=parse_update_run_record(record) if record is not None else None
                )
            case _ as unreachable:
                assert_never(unreachable)

    def _probe(self, agent_id: AgentId, build_args: Callable[[str], list[str]]) -> UpdateRunProbe:
        state = self.store.get(agent_id)
        result = self.mngr_caller.call(
            build_args(build_agent_address(agent_id, self.backend_resolver)),
            timeout=_RUN_PROBE_TIMEOUT_SECONDS,
        )
        probe = parse_update_run_probe(result.stdout, state.chat_agent_name, state.chat_agent_id)
        if not probe.is_probe_answered:
            logger.debug(
                "Update run probe for {} produced no sentinel (exit {}): {}",
                agent_id,
                result.returncode,
                result.stderr.strip(),
            )
        return probe

    def run_expiry_pass(self) -> None:
        """Close every window whose deadline has passed, handing STUCK ones to recovery."""
        now = time.monotonic()
        with self._lock:
            # Popped under the same lock so a re-arm landing in between is not torn down.
            expired = [aid_str for aid_str, deadline in self._deadline_by_agent.items() if now >= deadline]
            for aid_str in expired:
                del self._deadline_by_agent[aid_str]
            # An outage's record read still out holds its outage, and ends the grace itself, so its
            # grace is re-armed for the read's budget rather than ended with the window.
            # Decided under the lock so a read an onset starts right after this keeps its grace.
            for aid_str in expired:
                if aid_str in self._onset_check_agent_ids:
                    self.tracker.begin_probe_grace(
                        AgentId(aid_str), ProbeGracePurpose.UPDATE_APPLY, now + _RUN_PROBE_TIMEOUT_SECONDS
                    )
                else:
                    self.tracker.end_probe_grace(AgentId(aid_str), ProbeGracePurpose.UPDATE_APPLY)
        for aid_str in expired:
            agent_id = AgentId(aid_str)
            if self.is_window_open(agent_id):
                continue
            logger.info("Closed the update apply window for {} (deadline expired)", agent_id)
            self._hand_back_expired_window(agent_id)

    def _hand_back_expired_window(self, agent_id: AgentId) -> None:
        """Return one expired window's workspace to normal handling.

        A machine still STUCK gets its recovery dispatched here: the stuck edge fires once
        per episode and was already declined, so nothing else would.
        """
        self.store.end_apply(agent_id)
        if self.tracker.get_health(agent_id) is not AgentHealth.STUCK:
            return
        logger.warning(
            "The update apply window for {} expired with the machine still stuck; dispatching recovery", agent_id
        )
        self.dispatch_recovery(agent_id)

    def _run_expiry_loop(self) -> None:
        # Sleeps on the group's shutdown event so a quit does not wait out an interval.
        while not self.concurrency_group.shutdown_event.wait(timeout=_EXPIRY_PASS_INTERVAL_SECONDS):
            if self._stop_event.is_set():
                break
            try:
                self.run_expiry_pass()
            except (MindError, MngrError, OSError, RuntimeError, ValueError) as e:
                # One machine's failure must not end the strand every windowed machine
                # depends on; anything outside this set is a bug and should kill it.
                logger.opt(exception=e).error("An update apply-window expiry pass failed; continuing")
        logger.debug("Exited the update apply-window expiry loop")
