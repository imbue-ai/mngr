"""The apply window: what it silences, what opens and closes it, and what it hands back."""

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import httpx2
import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.testing import ForwardHandler
from imbue.minds.desktop_client.testing import SYSTEM_SERVICES_PROVIDER_NAME
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import begin_dispatched_update_run
from imbue.minds.desktop_client.testing import build_resolver_with_system_services
from imbue.minds.desktop_client.testing import exited_process_pid
from imbue.minds.desktop_client.testing import landed_verdict
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_update_state_store
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import services_agent_listing_line
from imbue.minds.desktop_client.testing import update_run_probe_stdout
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import workspace_update_run_body
from imbue.minds.desktop_client.testing import workspace_update_state_body
from imbue.minds.desktop_client.testing import write_background_task_marker
from imbue.minds.desktop_client.update_apply_window import APPLY_GRACE_SECONDS
from imbue.minds.desktop_client.update_apply_window import RUN_STATUS_PATH
from imbue.minds.desktop_client.update_apply_window import UpdateAgentLiveness
from imbue.minds.desktop_client.update_apply_window import UpdateApplyWindowManager
from imbue.minds.desktop_client.update_apply_window import active_chat_agent_names
from imbue.minds.desktop_client.update_apply_window import build_update_run_probe_args
from imbue.minds.desktop_client.update_apply_window import parse_update_run_probe
from imbue.minds.desktop_client.update_apply_window import update_run_probe_from_state
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateAvailability
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_archive
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateState
from imbue.minds.desktop_client.workspace_update_state import UpdateDetection
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateStateStore
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import HookedMngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.workspace_programs import update_workspace
from imbue.minds.workspace_programs.update_dispatcher import DISPATCHER_ARCHIVE_PATH
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import poll_until

_CHAT = "update-abc123"


def applying_record_json(apply_updated_at: datetime | None = None, **fields: object) -> str:
    """A run record mid-apply, restamped at ``apply_updated_at``."""
    payload: dict[str, object] = {"chat_agent_name": _CHAT, "apply_phase": "merged", **fields}
    if apply_updated_at is not None:
        payload["apply_updated_at"] = apply_updated_at.timestamp()
    return json.dumps(payload) + "\n"


_NO_RUN_STDOUT = update_run_probe_stdout()
_APPLYING_STDOUT = update_run_probe_stdout(run=applying_record_json(), agents=f"{_CHAT}\tRUNNING\n")


class _RecoveryRecorder:
    """Stands in for ``dispatch_recovery`` so the hand-off is observable."""

    def __init__(self) -> None:
        self.dispatched: list[AgentId] = []

    def __call__(self, agent_id: AgentId) -> None:
        self.dispatched.append(agent_id)


def _make_manager(
    root_concurrency_group: ConcurrencyGroup,
    tmp_path: Path,
    *,
    probe_stdout: str = _NO_RUN_STDOUT,
    mngr_caller: RecordingMngrCaller | None = None,
    fallback_window_seconds: float = 300.0,
    backend_resolver: MngrCliBackendResolver | None = None,
    stuck_threshold_seconds: float = 0.0,
) -> tuple[UpdateApplyWindowManager, SystemInterfaceHealthTracker, WorkspaceUpdateStateStore, _RecoveryRecorder]:
    tracker = SystemInterfaceHealthTracker(stuck_threshold_seconds=stuck_threshold_seconds)
    store = make_update_state_store(tmp_path)
    recoveries = _RecoveryRecorder()
    manager = UpdateApplyWindowManager(
        tracker=tracker,
        store=store,
        mngr_caller=mngr_caller
        if mngr_caller is not None
        else RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=probe_stdout)),
        backend_resolver=backend_resolver if backend_resolver is not None else MngrCliBackendResolver(),
        concurrency_group=root_concurrency_group,
        dispatch_recovery=recoveries,
        fallback_window_seconds=fallback_window_seconds,
    )
    return manager, tracker, store, recoveries


def _is_failure_suppressed(tracker: SystemInterfaceHealthTracker, agent_id: AgentId) -> bool:
    """With the zero stuck threshold, one failure plus one probe failure is STUCK unless a grace holds."""
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    return tracker.get_health(agent_id) is AgentHealth.HEALTHY


def _record_a_probe_failure_past_the_stuck_threshold(tracker: SystemInterfaceHealthTracker, agent_id: AgentId) -> None:
    """Record a probe failure once the run has outlasted the 0.01s stuck threshold, so only a grace holds it."""
    waiting_since = time.monotonic()
    assert poll_until(lambda: time.monotonic() - waiting_since > 0.05, timeout=1.0)
    tracker.record_probe_failure(agent_id)


def _wait_for_the_onset_record_read_to_finish(agent_id: AgentId) -> None:
    onset_read_thread_name = f"update-apply-onset-{agent_id}"
    assert poll_until(
        lambda: not any(thread.name == onset_read_thread_name for thread in threading.enumerate()), timeout=5.0
    )


def _make_manager_with_a_held_record_read(
    root_concurrency_group: ConcurrencyGroup,
    tmp_path: Path,
    *,
    fallback_window_seconds: float = 300.0,
    run_record: str | None = None,
) -> tuple[
    UpdateApplyWindowManager,
    SystemInterfaceHealthTracker,
    WorkspaceUpdateStateStore,
    HookedMngrCaller,
    threading.Event,
]:
    """A manager whose record reads return ``run_record`` (default: an apply under way), each held until the returned event is set."""
    release_read = threading.Event()
    caller = HookedMngrCaller(
        result=MngrCallResult(
            returncode=0,
            stdout=update_run_probe_stdout(run=applying_record_json() if run_record is None else run_record),
        )
    )

    def hold_the_read(_argv: Sequence[str]) -> None:
        release_read.wait(timeout=10.0)

    caller.set_on_call(hold_the_read)
    manager, tracker, store, _ = _make_manager(
        root_concurrency_group,
        tmp_path,
        mngr_caller=caller,
        stuck_threshold_seconds=0.01,
        fallback_window_seconds=fallback_window_seconds,
    )
    return manager, tracker, store, caller, release_read


# The probe


@pytest.mark.witnesses("workspace-updates.unreachable-workspace-stays-updating")
def test_a_probe_that_never_ran_is_not_read_as_no_run() -> None:
    probe = parse_update_run_probe("", _CHAT)

    assert probe.is_probe_answered is False
    assert probe.is_apply_in_progress is False
    assert probe.is_run_alive is True


def test_a_broken_in_container_mngr_leaves_the_agent_liveness_unknown() -> None:
    """An apply reinstalls the in-container mngr under itself, so its failure is expected mid-apply."""
    probe = parse_update_run_probe(update_run_probe_stdout(run=applying_record_json(), agents=None), _CHAT)

    assert probe.is_apply_in_progress is True
    assert probe.agent_liveness is UpdateAgentLiveness.UNKNOWN
    assert probe.is_run_alive is True


def test_no_apply_and_no_update_agent_is_the_one_reading_that_means_stalled() -> None:
    probe = parse_update_run_probe(_NO_RUN_STDOUT, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.GONE
    assert probe.is_run_alive is False


def test_a_live_update_agent_keeps_the_run_alive_without_an_apply() -> None:
    probe = parse_update_run_probe(update_run_probe_stdout(agents=f"{_CHAT}\tRUNNING\n"), _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_run_alive is True


def test_a_run_with_no_chat_name_reads_unknown_rather_than_gone() -> None:
    probe = parse_update_run_probe(update_run_probe_stdout(agents="some-chat\tRUNNING\n"), "")

    assert probe.agent_liveness is UpdateAgentLiveness.UNKNOWN
    assert probe.is_run_alive is True


@pytest.mark.parametrize("is_watchdog_installed", (True, False))
@pytest.mark.parametrize("ended_state", ("DONE", "STOPPED"))
@pytest.mark.witnesses("workspace-updates.stopped-agent-revived", partial="the app's reading only")
def test_a_stopped_lead_is_still_going_only_where_the_watchdog_brings_it_back(
    ended_state: str, is_watchdog_installed: bool
) -> None:
    """STOPPED is what an agent with no tmux session reports, i.e. what a container restart leaves behind."""
    stdout = update_run_probe_stdout(agents=f"{_CHAT}\t{ended_state}\n", is_watchdog_installed=is_watchdog_installed)
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.STOPPED
    assert probe.is_run_alive is is_watchdog_installed


@pytest.mark.parametrize(
    ("agent_lines", "liveness", "listed_chat_id"),
    (
        ("renamed-update\tRUNNING\tagent-chat-1\t\n", UpdateAgentLiveness.ALIVE, "agent-chat-1"),
        # A handoff leaves the ended predecessor listed beside the agent the chat moved to.
        (
            "renamed-update\tSTOPPED\tagent-chat-1\t\nsuccessor\tRUNNING\tagent-2\tagent-chat-1\n",
            UpdateAgentLiveness.ALIVE,
            "agent-chat-1",
        ),
        ("renamed-update\tDONE\tagent-chat-1\t\n", UpdateAgentLiveness.STOPPED, "agent-chat-1"),
        ("unrelated\tRUNNING\tagent-other\t\n", UpdateAgentLiveness.GONE, ""),
    ),
)
def test_a_lead_whose_chat_was_renamed_is_found_by_its_chat_id(
    agent_lines: str, liveness: UpdateAgentLiveness, listed_chat_id: str
) -> None:
    probe = parse_update_run_probe(update_run_probe_stdout(agents=agent_lines), _CHAT, "agent-chat-1")

    assert probe.agent_liveness is liveness
    assert probe.chat_agent_id == listed_chat_id


@pytest.mark.parametrize(
    ("agent_lines", "is_waiting"),
    (
        (f"{_CHAT}\tWAITING\n", True),
        (f"other-chat\tRUNNING\n{_CHAT}\tWAITING\n", True),
        (f"{_CHAT}\tRUNNING\n", False),
        # An unparsed state reads as running, not waiting.
        (f"{_CHAT}\n", False),
    ),
)
def test_waiting_is_read_from_the_runs_own_chat_agent(agent_lines: str, is_waiting: bool) -> None:
    probe = parse_update_run_probe(update_run_probe_stdout(agents=agent_lines), _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is is_waiting


def _delegated_record_json(chat_agent_name: str = _CHAT, worker: str = "update-self") -> str:
    return json.dumps({"chat_agent_name": chat_agent_name, "worker_agent_name": worker}) + "\n"


@pytest.mark.witnesses("workspace-updates.idle-lead-with-a-working-worker-is-not-waiting")
@pytest.mark.parametrize(
    ("worker_line", "is_waiting"),
    (
        ("update-self\tRUNNING\n", False),
        ("update-self\n", False),
        ("update-self\tWAITING\n", True),
        ("update-self\tDONE\n", True),
        ("update-self\tSTOPPED\n", True),
        ("", True),
    ),
)
def test_an_idle_lead_reads_as_waiting_only_when_its_named_worker_is_not_moving(
    worker_line: str, is_waiting: bool
) -> None:
    stdout = update_run_probe_stdout(run=_delegated_record_json(), agents=f"{_CHAT}\tWAITING\n{worker_line}")
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is is_waiting


def _busy_line(*, agent_id: str, agent_name: str, is_busy: bool = True) -> str:
    """One line of ``background_tasks.py list --format tsv``: a chat with one pending task."""
    return f"{agent_id}\t{agent_id}\t{agent_name}\t{'true' if is_busy else 'false'}\t1\n"


_LEAD_ID = "agent-5f0c2a7e91d84b3c"


@pytest.mark.witnesses("workspace-updates.idle-lead-on-a-background-task-is-not-waiting")
@pytest.mark.parametrize(
    ("busy", "is_waiting"),
    (
        (_busy_line(agent_id=_LEAD_ID, agent_name=_CHAT), False),
        # The CLI's file fallback knows no names and takes the chat's id for its agent's.
        (_busy_line(agent_id=_LEAD_ID, agent_name=""), False),
        (_busy_line(agent_id=_LEAD_ID, agent_name=_CHAT, is_busy=False), True),
        (_busy_line(agent_id="agent-other", agent_name="other-chat"), True),
        ("", True),
        # A template that predates the CLI: the section is there but empty, or missing altogether.
        (None, True),
    ),
    ids=["busy-by-name", "busy-by-id", "not-busy", "another-chat-busy", "no-busy-chats", "no-section"],
)
def test_an_idle_lead_reads_as_waiting_only_when_its_chat_is_not_busy(busy: str | None, is_waiting: bool) -> None:
    stdout = update_run_probe_stdout(agents=f"{_CHAT}\tWAITING\t{_LEAD_ID}\n", busy=busy)
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is is_waiting


def test_an_idle_lead_its_chat_was_handed_off_to_reads_busy_from_the_file_fallback() -> None:
    """With the chat app down the CLI knows a chat only by its id, which is the id of the chat's first agent, not
    of the lead it was handed off to; the lead's ``chat_id`` label still ties it to its chat."""
    first_agent_id = "agent-0d9e1b6a73c24f58"
    stdout = update_run_probe_stdout(
        agents=f"{_CHAT}\tWAITING\t{_LEAD_ID}\t{first_agent_id}\n",
        busy=_busy_line(agent_id=first_agent_id, agent_name=""),
    )
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is False


def test_an_idle_lead_whose_idle_worker_is_busy_is_not_waiting() -> None:
    """A worker parked on its own background command will resume, so the lead is still waiting on it."""
    stdout = update_run_probe_stdout(
        run=_delegated_record_json(),
        agents=f"{_CHAT}\tWAITING\t{_LEAD_ID}\nupdate-self\tWAITING\tagent-worker\n",
        busy=_busy_line(agent_id="agent-worker", agent_name=""),
    )
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.is_agent_waiting is False


# Stands in for coreutils `timeout`, which a workspace has and a macOS dev machine may not: runs the command it is given.
_PASS_THROUGH_TIMEOUT_FUNCTION = '() { shift; "$@"; }'


def _run_probe_script_with_a_busy_lead(tmp_path: Path, *, is_cli_present: bool, timeout_function: str) -> str:
    """Run the real probe script in a work dir whose `mngr` lists the lead WAITING and whose CLI stand-in, if any,
    reports the lead's chat busy; `timeout_function` is the body of the `timeout` it runs the CLI through."""
    if is_cli_present:
        cli = tmp_path / "system" / "scripts" / "background_tasks.py"
        cli.parent.mkdir(parents=True)
        cli.write_text(f"import sys\nsys.stdout.write({_busy_line(agent_id=_LEAD_ID, agent_name=_CHAT)!r})\n")
    script = build_update_run_probe_args(AgentId.generate())[3]

    # The listing comes from a `mngr` function, so no real mngr on the image's tool path is reached.
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "BASH_FUNC_mngr%%": f"() {{ printf '{_CHAT}\\tWAITING\\t{_LEAD_ID}\\n'; }}",
            "BASH_FUNC_timeout%%": timeout_function,
        },
        capture_output=True,
        text=True,
    )
    return result.stdout


@pytest.mark.parametrize(("is_cli_present", "is_waiting"), ((True, False), (False, True)), ids=["cli", "no-cli"])
def test_the_probe_script_reads_busy_chats_from_the_templates_cli_when_it_has_one(
    tmp_path: Path, is_cli_present: bool, is_waiting: bool
) -> None:
    stdout = _run_probe_script_with_a_busy_lead(
        tmp_path, is_cli_present=is_cli_present, timeout_function=_PASS_THROUGH_TIMEOUT_FUNCTION
    )
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is is_waiting


# CLEANUP: drop with the probe's marker fallback in ``build_update_run_probe_args``.
@pytest.mark.witnesses(
    "workspace-updates.idle-lead-on-a-background-task-in-an-older-template-is-not-waiting",
    partial="the app's reading only; not the workspace's reminder",
)
@pytest.mark.parametrize(("is_runner_alive", "is_waiting"), ((True, False), (False, True)), ids=["live", "exited"])
def test_the_probe_script_reads_busy_chats_from_the_marker_files_in_a_template_without_the_cli(
    tmp_path: Path, is_runner_alive: bool, is_waiting: bool
) -> None:
    """A template from before the CLI still holds the marker the update's staged ``run_in_background.py`` wrote,
    which the dispatcher the update program installed reads instead."""
    archive = tmp_path / DISPATCHER_ARCHIVE_PATH
    archive.parent.mkdir(parents=True)
    archive.write_bytes(build_workspace_program_archive(update_workspace))
    write_background_task_marker(tmp_path, _LEAD_ID, os.getpid() if is_runner_alive else exited_process_pid())

    stdout = _run_probe_script_with_a_busy_lead(
        tmp_path, is_cli_present=False, timeout_function=_PASS_THROUGH_TIMEOUT_FUNCTION
    )
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is is_waiting


def test_the_probe_script_reads_no_busy_chats_from_a_cli_cut_off_by_its_time_limit(tmp_path: Path) -> None:
    """A CLI stuck on a restarting chat app must not hold the probe past its own timeout: it runs under `timeout`,
    and one that was cut off (exit 124, nothing printed) marks no one busy while the listing still answers."""
    stdout = _run_probe_script_with_a_busy_lead(tmp_path, is_cli_present=True, timeout_function="() { return 124; }")
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.agent_liveness is UpdateAgentLiveness.ALIVE
    assert probe.is_agent_waiting is True


def test_a_worker_named_by_another_runs_record_does_not_vouch_for_this_one() -> None:
    stdout = update_run_probe_stdout(
        run=_delegated_record_json(chat_agent_name="update-older"),
        agents=f"{_CHAT}\tWAITING\nupdate-self\tRUNNING\n",
    )
    probe = parse_update_run_probe(stdout, _CHAT)

    assert probe.is_agent_waiting is True


def test_the_run_record_carries_the_apply_and_its_restamp() -> None:
    restamped_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    run = applying_record_json(
        restamped_at,
        started_at=1700000000.0,
        verdict="UPDATED",
        resulting_ref="minds-v0.4.1",
    )
    probe = parse_update_run_probe(update_run_probe_stdout(run=run, agents=f"{_CHAT}\tRUNNING\n"), _CHAT)

    assert probe.run_status is not None
    assert probe.run_status.chat_agent_name == _CHAT
    assert probe.run_status.verdict is UpdateVerdict.UPDATED
    assert probe.is_apply_in_progress is True
    assert probe.apply_updated_at is not None
    assert abs((probe.apply_updated_at - restamped_at).total_seconds()) < 1.0


def test_an_apply_with_no_readable_restamp_is_still_under_way() -> None:
    run = json.dumps({"chat_agent_name": _CHAT, "apply_phase": "merged", "apply_updated_at": "soon"}) + "\n"
    probe = parse_update_run_probe(update_run_probe_stdout(run=run), _CHAT)

    assert probe.is_apply_in_progress is True
    assert probe.apply_updated_at is None


@pytest.mark.flaky
def test_the_probe_script_frames_a_record_with_no_trailing_newline(tmp_path: Path) -> None:
    """Without a trailing newline the end sentinel would glue onto the closing brace and read as unanswered."""
    record = tmp_path / RUN_STATUS_PATH
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"chat_agent_name": _CHAT, "apply_phase": "merged"}))
    script = build_update_run_probe_args(AgentId.generate())[3]

    # A failing `mngr` function so the listing half never starts a real one: the script puts the image's
    # tool directory first on PATH, and a machine with mngr installed there (the CI image) would run it.
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "BASH_FUNC_mngr%%": "() { return 127; }"},
        capture_output=True,
        text=True,
    )
    probe = parse_update_run_probe(result.stdout, _CHAT)

    assert probe.is_probe_answered is True
    assert probe.is_apply_in_progress is True
    assert probe.agent_liveness is UpdateAgentLiveness.UNKNOWN


def test_a_hold_in_the_record_parses_with_its_detail() -> None:
    run = json.dumps({"chat_agent_name": _CHAT, "is_holding": True, "hold_detail": "Your widget"}) + "\n"
    probe = parse_update_run_probe(update_run_probe_stdout(run=run, agents=f"{_CHAT}\tWAITING\n"), _CHAT)

    assert probe.run_status is not None
    assert probe.run_status.is_holding is True
    assert probe.run_status.hold_detail == "Your widget"
    assert probe.is_apply_in_progress is False


# The window


@pytest.mark.witnesses("workspace-updates.apply-outage-is-expected")
def test_opening_the_window_stops_probe_failures_reaching_stuck(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path)
    agent_id = AgentId.generate()
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    manager.open_window(agent_id)
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    assert store.get(agent_id).activity is UpdateActivity.APPLYING


def test_the_terminal_verdict_closes_the_window(root_concurrency_group: ConcurrencyGroup, tmp_path: Path) -> None:
    manager, tracker, _, _ = _make_manager(root_concurrency_group, tmp_path)
    agent_id = AgentId.generate()
    manager.open_window(agent_id)

    manager.close_window(agent_id, reason="terminal verdict")

    assert manager.is_window_open(agent_id) is False
    assert _is_failure_suppressed(tracker, agent_id) is False


@pytest.mark.witnesses("workspace-updates.outage-after-answering-mid-apply")
def test_an_outage_that_starts_after_the_machine_answered_inside_an_open_window_is_not_convicted(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """A rolled-back apply and its retry each restart the services, and the machine answers in between.

    The poll can see the rollback while it answers, so the retry's own record is what says it is applying again.
    """
    manager, tracker, store, _ = _make_manager(
        root_concurrency_group, tmp_path, probe_stdout=_APPLYING_STDOUT, stuck_threshold_seconds=0.01
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_failure(agent_id)
    tracker.record_probe_success(agent_id)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    assert manager.is_window_open(agent_id) is True
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)


def test_an_outage_inside_an_open_window_stays_held_after_its_record_says_no_apply_is_under_way(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The record can show the rollback between an apply and its retry; the window still holds the outage."""
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=0, stdout=update_run_probe_stdout(run=json.dumps({"chat_agent_name": _CHAT}) + "\n")
        )
    )
    manager, tracker, store, _ = _make_manager(
        root_concurrency_group, tmp_path, mngr_caller=caller, stuck_threshold_seconds=0.01
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_probe_success(agent_id)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    _wait_for_the_onset_record_read_to_finish(agent_id)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    assert manager.is_window_open(agent_id) is True
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_an_outage_that_starts_after_the_window_closed_is_convicted(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path, stuck_threshold_seconds=0.01)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_probe_success(agent_id)
    manager.close_window(agent_id, reason="terminal verdict")

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    def is_stuck_after_another_failure() -> bool:
        tracker.record_probe_failure(agent_id)
        return tracker.get_health(agent_id) is AgentHealth.STUCK

    assert poll_until(is_stuck_after_another_failure, timeout=5.0)


def test_re_arming_an_open_window_extends_it_rather_than_stacking(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, _, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    manager.open_window(agent_id)
    assert manager.is_window_open(agent_id) is False

    manager.fallback_window_seconds = 300.0
    manager.open_window(agent_id)

    assert manager.is_window_open(agent_id) is True
    manager.run_expiry_pass()
    assert manager.is_window_open(agent_id) is True
    manager.close_window(agent_id, reason="terminal verdict")
    assert manager.is_window_open(agent_id) is False
    assert _is_failure_suppressed(tracker, agent_id) is False


def test_the_apply_restamp_sizes_the_window_by_the_templates_own_grace(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, _, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()

    manager.open_window(agent_id, apply_updated_at=datetime.now(timezone.utc))

    assert manager.is_window_open(agent_id) is True


def test_an_apply_already_past_its_grace_still_declines_this_instant(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, _, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    stale = datetime.now(timezone.utc) - timedelta(seconds=APPLY_GRACE_SECONDS * 3)

    manager.open_window(agent_id, apply_updated_at=stale)

    assert manager.is_window_open(agent_id) is True


def test_arming_the_window_after_the_verdict_landed_keeps_the_verdict(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """A verdict landing under the guard's probe is the later reading; APPLYING must not overwrite it."""
    manager, _, store, _ = _make_manager(root_concurrency_group, tmp_path)
    agent_id = AgentId.generate()
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.adopt_run_record(agent_id, landed_verdict(UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1"))

    manager.open_window(agent_id)

    assert store.get(agent_id).activity is UpdateActivity.IDLE
    assert store.get(agent_id).verdict is UpdateVerdict.UPDATED


# The race guard


def test_a_stuck_edge_with_no_update_in_flight_dispatches_normally(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, _, _ = _make_manager(root_concurrency_group, tmp_path)

    assert manager.should_decline_recovery_dispatch(AgentId.generate()) is False


@pytest.mark.witnesses("workspace-updates.prepare-outage-is-real")
def test_a_prepare_phase_outage_dispatches_recovery_normally(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path, probe_stdout=_NO_RUN_STDOUT)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    tracker.mark_stuck(agent_id)

    assert manager.should_decline_recovery_dispatch(agent_id) is False
    assert manager.is_window_open(agent_id) is False


@pytest.mark.witnesses("workspace-updates.record-settles-the-race", partial="the apply-under-way answer only")
def test_an_apply_under_way_at_the_stuck_edge_arms_the_window_and_declines(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The race path: the outage lands between polls and the stuck edge fires first."""
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path, probe_stdout=_APPLYING_STDOUT)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)

    assert manager.should_decline_recovery_dispatch(agent_id) is True
    assert manager.is_window_open(agent_id) is True
    assert store.get(agent_id).activity is UpdateActivity.APPLYING
    assert _is_failure_suppressed(tracker, agent_id) is True


@pytest.mark.witnesses("workspace-updates.record-settles-the-race", partial="the cannot-answer-either-way case only")
def test_a_stuck_edge_a_machine_cannot_answer_is_declined_but_not_reported_as_applying(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path, probe_stdout="")
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    tracker.mark_stuck(agent_id)

    assert manager.should_decline_recovery_dispatch(agent_id) is True
    assert manager.is_window_open(agent_id) is True
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


@pytest.mark.witnesses("workspace-updates.answered-while-asked")
@pytest.mark.parametrize("probe_stdout", [_NO_RUN_STDOUT, ""], ids=["no-apply", "unanswered"])
def test_a_machine_that_answers_again_during_the_guards_probe_is_left_alone(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path, probe_stdout: str
) -> None:
    caller = HookedMngrCaller(result=MngrCallResult(returncode=0, stdout=probe_stdout))
    manager, tracker, store, _ = _make_manager(root_concurrency_group, tmp_path, mngr_caller=caller)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    tracker.mark_stuck(agent_id)
    caller.set_on_call(lambda _argv: tracker.record_probe_success(agent_id))

    assert manager.should_decline_recovery_dispatch(agent_id) is True
    assert manager.is_window_open(agent_id) is False
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_an_already_open_window_declines_without_probing(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, _, _ = _make_manager(root_concurrency_group, tmp_path, probe_stdout=_NO_RUN_STDOUT)
    agent_id = AgentId.generate()
    manager.open_window(agent_id)

    assert manager.should_decline_recovery_dispatch(agent_id) is True


def test_starting_the_expiry_loop_twice_runs_one_strand(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, _, _ = _make_manager(root_concurrency_group, tmp_path)

    try:
        manager.start()
        manager.start()

        assert [thread.name for thread in threading.enumerate() if thread.name == "update-apply-window"] == [
            "update-apply-window"
        ]
    finally:
        # The loop sleeps on the group's shutdown event; signal it so teardown does not wait an interval.
        root_concurrency_group.shutdown()


# Expiry


@pytest.mark.witnesses("workspace-updates.wedged-apply-recovered")
def test_expiry_with_the_machine_still_stuck_hands_off_to_a_recovery(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, store, recoveries = _make_manager(
        root_concurrency_group, tmp_path, fallback_window_seconds=-100.0
    )
    agent_id = AgentId.generate()
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    manager.open_window(agent_id)
    tracker.mark_stuck(agent_id)

    manager.run_expiry_pass()

    assert recoveries.dispatched == [agent_id]
    assert manager.is_window_open(agent_id) is False
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_a_verdict_landing_as_the_window_expires_is_not_overwritten(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The expiry pass acts outside the lock, so a run can finish in between."""
    manager, _, store, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    manager.open_window(agent_id)
    store.adopt_run_record(agent_id, landed_verdict(UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1"))

    manager.run_expiry_pass()

    assert store.get(agent_id).activity is UpdateActivity.IDLE
    assert store.get(agent_id).verdict is UpdateVerdict.UPDATED


def test_expiry_with_a_healthy_machine_hands_the_row_back_without_a_recovery(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, store, recoveries = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    manager.open_window(agent_id)

    manager.run_expiry_pass()

    assert recoveries.dispatched == []
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_expiry_hands_a_run_whose_apply_landed_back_as_finishing(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The poll cannot move an APPLYING row to WAITING, so an idle agent's landed run is still APPLYING here."""
    manager, _, store, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    store.adopt_run_record(agent_id, UpdateRunStatus(chat_agent_name=_CHAT, applied_at=datetime.now(timezone.utc)))

    manager.run_expiry_pass()

    assert store.get(agent_id).activity is UpdateActivity.FINISHING


@pytest.mark.witnesses("workspace-updates.wedged-apply-recovered", partial="failure accounting restarts from nothing")
def test_an_expired_window_stops_suppressing_failure_accounting(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, tracker, _, _ = _make_manager(root_concurrency_group, tmp_path, fallback_window_seconds=-100.0)
    agent_id = AgentId.generate()
    manager.open_window(agent_id)

    manager.run_expiry_pass()
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.STUCK


# Run liveness


@pytest.mark.witnesses("workspace-updates.run-liveness-is-observed", partial="the positively-gone reading only")
def test_a_workspace_reporting_no_run_and_no_agent_is_unlocked(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    manager, _, store, _ = _make_manager(root_concurrency_group, tmp_path, probe_stdout=_NO_RUN_STDOUT)
    agent_id = AgentId.generate()
    store.record_detection(
        agent_id,
        detection=UpdateDetection(availability=UpdateAvailability.OUT_OF_DATE),
        current_version="minds-v0.3.9",
        supported_version="minds-v0.4.1",
        is_readable=True,
    )
    begin_dispatched_update_run(store, agent_id, _CHAT)

    assert manager.probe_run(agent_id).is_run_alive is False


def test_the_probes_listing_survives_config_the_workspaces_mngr_cannot_parse() -> None:
    """A strict listing would answer AGENTS_FAILED forever, which reads as "still running"."""
    script = build_update_run_probe_args(AgentId.generate())[3]

    assert "MNGR_ALLOW_UNKNOWN_CONFIG=1 mngr list " in script


def test_the_run_probe_reaches_its_machine_by_the_host_discovery_placed_it_on(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The probe runs on the stuck-edge thread with a short budget that a provider-wide listing can outlast."""
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    manager, _tracker, store, _recoveries = _make_manager(
        root_concurrency_group,
        tmp_path,
        backend_resolver=build_resolver_with_system_services(agent_id, AgentId.generate(), host_id=host_id),
    )
    begin_dispatched_update_run(store, agent_id, _CHAT)

    manager.probe_run(agent_id)

    caller = manager.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert caller.calls[0][:3] == ["exec", "--agent", f"{agent_id}@{host_id}.{SYSTEM_SERVICES_PROVIDER_NAME}"]


@pytest.mark.witnesses("workspace-updates.apply-seen-at-the-outage-onset")
def test_an_apply_begun_between_polls_is_windowed_at_the_outages_first_failure(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The apply's services go down within a second of it starting, so the record is read at the first failure.

    Read alone, without the agent listing or the busy-chat read, the slow parts of the probe.
    """
    caller = RecordingMngrCaller(
        result=MngrCallResult(returncode=0, stdout=update_run_probe_stdout(run=applying_record_json()))
    )
    manager, tracker, store, _ = _make_manager(
        root_concurrency_group, tmp_path, mngr_caller=caller, stuck_threshold_seconds=60.0
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)
    assert manager.is_window_open(agent_id) is True
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    ((*_, script, _no_start),) = caller.calls
    assert RUN_STATUS_PATH in script
    assert "list" not in script


@pytest.mark.witnesses("workspace-updates.prepare-outage-is-real", partial="an outage first seen while a run prepares")
def test_an_outage_onset_with_no_apply_under_way_is_still_convicted_once_the_record_answers(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=0, stdout=update_run_probe_stdout(run=json.dumps({"chat_agent_name": _CHAT}) + "\n")
        )
    )
    manager, tracker, store, _ = _make_manager(
        root_concurrency_group, tmp_path, mngr_caller=caller, stuck_threshold_seconds=0.01
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    def is_stuck_after_another_failure() -> bool:
        tracker.record_probe_failure(agent_id)
        return tracker.get_health(agent_id) is AgentHealth.STUCK

    assert poll_until(is_stuck_after_another_failure, timeout=5.0)
    assert manager.is_window_open(agent_id) is False
    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_an_outage_onset_with_no_update_in_flight_asks_the_workspace_nothing(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=_APPLYING_STDOUT))
    manager, tracker, _, _ = _make_manager(
        root_concurrency_group, tmp_path, mngr_caller=caller, stuck_threshold_seconds=60.0
    )
    agent_id = AgentId.generate()

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)

    assert caller.calls == []
    assert manager.is_window_open(agent_id) is False


@pytest.mark.witnesses("workspace-updates.apply-seen-at-the-outage-onset")
def test_an_outage_outlasting_the_stuck_threshold_while_its_record_is_read_is_not_convicted(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The read can take longer than the stuck threshold on a remote workspace; the outage waits for its answer."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group, tmp_path
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY

    release_read.set()
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY


def test_an_outage_starting_while_an_earlier_outages_record_is_read_is_held_with_no_window_open(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The machine can answer between two outages before the first one's read returns, and that read can still find the apply."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group, tmp_path
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    tracker.record_probe_success(agent_id)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)

    assert manager.is_window_open(agent_id) is False
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    release_read.set()
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY


def test_a_window_expiring_while_an_outages_record_is_read_keeps_holding_that_outage(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """A retry's outage can start just before the window's deadline, and its record says whether it is applying."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group, tmp_path, fallback_window_seconds=0.5
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_probe_success(agent_id)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    assert poll_until(lambda: not manager.is_window_open(agent_id), timeout=5.0)
    manager.run_expiry_pass()
    assert store.get(agent_id).activity is UpdateActivity.RUNNING
    tracker.record_probe_failure(agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    release_read.set()
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)


def test_a_window_expiring_while_an_earlier_outages_record_is_read_keeps_holding_the_next_outage(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The expiry ends the window's grace, which must not drop the next outage's hold while the earlier read is out."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group, tmp_path, fallback_window_seconds=0.5
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_probe_success(agent_id)
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    tracker.record_probe_success(agent_id)

    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert poll_until(lambda: not manager.is_window_open(agent_id), timeout=5.0)
    # Before the expiry pass runs: it wakes only every few seconds, past the stuck threshold.
    tracker.record_probe_failure(agent_id)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)
    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    manager.run_expiry_pass()
    tracker.record_probe_failure(agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    release_read.set()
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)


def test_a_record_read_finding_no_apply_after_its_window_expired_stops_holding_the_outage(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The read's hold outlasts the window; once the read answers, nothing holds the outage, expiry pass or not."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group,
        tmp_path,
        fallback_window_seconds=0.3,
        run_record=json.dumps({"chat_agent_name": _CHAT}) + "\n",
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    manager.open_window(agent_id)
    tracker.record_probe_success(agent_id)
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)
    assert poll_until(lambda: not manager.is_window_open(agent_id), timeout=5.0)

    release_read.set()
    _wait_for_the_onset_record_read_to_finish(agent_id)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.STUCK


def test_a_window_shorter_than_an_outages_record_read_does_not_cut_that_reads_hold_short(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    """The poll can open a window while the onset's read is out, and a stale apply's window is shorter than the read."""
    manager, tracker, store, caller, release_read = _make_manager_with_a_held_record_read(
        root_concurrency_group, tmp_path, fallback_window_seconds=0.3
    )
    agent_id = AgentId.generate()
    begin_dispatched_update_run(store, agent_id, _CHAT)
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert caller.called_event.wait(timeout=5.0)

    manager.open_window(agent_id)
    assert poll_until(lambda: not manager.is_window_open(agent_id), timeout=5.0)
    _record_a_probe_failure_past_the_stuck_threshold(tracker, agent_id)

    assert tracker.get_health(agent_id) is AgentHealth.HEALTHY
    release_read.set()
    assert poll_until(lambda: store.get(agent_id).activity is UpdateActivity.APPLYING, timeout=5.0)


def test_the_chats_a_restart_would_interrupt_are_the_running_or_busy_ones_but_never_the_services_agent() -> None:
    listing = (
        services_agent_listing_line("agent-" + "a" * 32)
        + "chat-running\tRUNNING\tagent-"
        + "1" * 32
        + "\t\n"
        + "chat-idle\tWAITING\tagent-"
        + "2" * 32
        + "\t\n"
        + "chat-busy\tWAITING\tagent-"
        + "3" * 32
        + "\t\n"
        + "chat-done\tSTOPPED\tagent-"
        + "4" * 32
        + "\t\n"
        + "chat-unknown\tUNKNOWN\tagent-"
        + "5" * 32
        + "\t\n"
    )
    busy = "chat-id-3\tagent-" + "3" * 32 + "\tchat-busy\ttrue\t1\n"

    names = active_chat_agent_names(update_run_probe_stdout(agents=listing, busy=busy), frozenset({"system-services"}))

    assert names == ["chat-running", "chat-busy", "chat-unknown"]


def test_a_listing_that_did_not_answer_leaves_the_chats_unknown_rather_than_empty() -> None:
    assert active_chat_agent_names(update_run_probe_stdout(agents=None), frozenset()) is None
    assert active_chat_agent_names("", frozenset()) is None
    assert active_chat_agent_names(update_run_probe_stdout(agents=""), frozenset()) == []


_UPDATE_ROUTE = ("GET", "/api/workspace/update")
_LEAD = "Update-to-v0110"
_LEAD_CHAT_ID = "agent-" + "e" * 32
_RUN_RECORD = {"chat_agent_name": _LEAD, "worker_agent_name": "update-worker", "started_at": 1_795_000_000.0}


def _update_state(activity: str, run: dict[str, object] | None, **record_fields: object) -> dict[str, object]:
    return workspace_update_state_body(activity, run=run, run_record={**_RUN_RECORD, **record_fields})


def _lead_run(**fields: object) -> dict[str, object]:
    return {**workspace_update_run_body(_LEAD, chat_id=_LEAD_CHAT_ID, started_at=1_795_000_000.0), **fields}


@pytest.mark.parametrize(
    ("state", "expected_activity", "expected_chat_id"),
    [
        (_update_state("RUNNING", _lead_run()), UpdateActivity.RUNNING, _LEAD_CHAT_ID),
        (_update_state("WAITING", _lead_run(is_holding=True)), UpdateActivity.WAITING, _LEAD_CHAT_ID),
        (_update_state("APPLYING", _lead_run()), UpdateActivity.APPLYING, _LEAD_CHAT_ID),
        (_update_state("FINISHING", _lead_run()), UpdateActivity.FINISHING, _LEAD_CHAT_ID),
        (_update_state("STALLED", _lead_run(chat_id="")), UpdateActivity.STALLED, ""),
        # The workspace holds nothing of the run under way: it is gone with no verdict.
        (_update_state("IDLE", None), UpdateActivity.STALLED, ""),
        (_update_state("IDLE", _lead_run(verdict="STUCK")), UpdateActivity.STALLED, _LEAD_CHAT_ID),
        (_update_state("STARTING", workspace_update_run_body("")), UpdateActivity.STALLED, ""),
        # A run under another chat's name says nothing of this one.
        (_update_state("RUNNING", workspace_update_run_body("Update-to-v0120")), UpdateActivity.STALLED, ""),
    ],
)
def test_a_workspaces_own_update_state_says_what_the_rows_run_is_doing(
    state: dict[str, object], expected_activity: UpdateActivity, expected_chat_id: str
) -> None:
    probe = update_run_probe_from_state(WorkspaceUpdateState.model_validate(state), _LEAD, recurrence_id="")

    assert probe.is_probe_answered is True
    assert (probe.activity, probe.chat_agent_id) == (expected_activity, expected_chat_id)
    assert probe.is_run_alive is (expected_activity is not UpdateActivity.STALLED)
    assert probe.is_apply_in_progress is (expected_activity is UpdateActivity.APPLYING)
    assert probe.run_status is not None and probe.run_status.worker_agent_name == "update-worker"


def test_a_chat_the_workspace_says_was_deleted_is_gone_and_another_chats_is_not_this_ones() -> None:
    deleted = WorkspaceUpdateState.model_validate(_update_state("STALLED", _lead_run(chat_id="", is_chat_gone=True)))
    another = WorkspaceUpdateState.model_validate(
        _update_state("STALLED", {**workspace_update_run_body("Update-to-v0120"), "is_chat_gone": True})
    )

    assert update_run_probe_from_state(deleted, _LEAD, recurrence_id="").is_chat_gone is True
    assert update_run_probe_from_state(another, _LEAD, recurrence_id="").is_chat_gone is False


def test_a_run_whose_chat_was_renamed_is_found_by_the_chats_id() -> None:
    renamed = WorkspaceUpdateState.model_validate(
        _update_state("RUNNING", {**_lead_run(), "chat_agent_name": "Update-renamed"})
    )

    assert update_run_probe_from_state(renamed, _LEAD, recurrence_id="").activity is UpdateActivity.STALLED
    assert (
        update_run_probe_from_state(renamed, _LEAD, _LEAD_CHAT_ID, recurrence_id="").activity is UpdateActivity.RUNNING
    )


@pytest.mark.parametrize(
    ("shown_run", "row_recurrence_id", "expected_activity", "expected_chat_id"),
    [
        (_lead_run(), "recurrence-row", UpdateActivity.RUNNING, _LEAD_CHAT_ID),
        (_lead_run(chat_agent_name="Update-renamed"), "recurrence-row", UpdateActivity.RUNNING, _LEAD_CHAT_ID),
        (
            _lead_run(chat_agent_name="Update-other", chat_id="agent-other"),
            "recurrence-row",
            UpdateActivity.STALLED,
            "",
        ),
    ],
    ids=("by_name", "by_chat_id", "another_chat"),
)
def test_a_workspace_whose_report_has_no_recurrence_field_is_matched_by_its_chats_name_or_id(
    shown_run: dict[str, object], row_recurrence_id: str, expected_activity: UpdateActivity, expected_chat_id: str
) -> None:
    """A template that reports no recurrence for the run it shows writes none into its record either, so whatever
    the record says, the run on show is the row's by its chat's name or id."""
    state = WorkspaceUpdateState.model_validate(_update_state("RUNNING", shown_run, recurrence_id="recurrence-later"))

    probe = update_run_probe_from_state(state, _LEAD, _LEAD_CHAT_ID, recurrence_id=row_recurrence_id)

    assert (probe.activity, probe.chat_agent_id) == (expected_activity, expected_chat_id)


def test_a_shown_run_of_another_recurrence_is_not_the_rows_even_before_its_record_is_written() -> None:
    """A later update in the same Updates chat shows under the row's chat name and chat id while the record is
    still the row's run's."""
    state = WorkspaceUpdateState.model_validate(
        _update_state("RUNNING", _lead_run(recurrence_id="recurrence-later"), recurrence_id="recurrence-row")
    )

    probe = update_run_probe_from_state(state, _LEAD, _LEAD_CHAT_ID, recurrence_id="recurrence-row")

    assert (probe.activity, probe.chat_agent_id) == (UpdateActivity.STALLED, "")


def test_a_shown_run_of_the_rows_recurrence_is_the_rows() -> None:
    """The row's run shows before its lead writes its record, under the earlier recurrence's."""
    state = WorkspaceUpdateState.model_validate(
        _update_state("RUNNING", _lead_run(recurrence_id="recurrence-row"), recurrence_id="recurrence-earlier")
    )

    probe = update_run_probe_from_state(state, _LEAD, _LEAD_CHAT_ID, recurrence_id="recurrence-row")

    assert (probe.activity, probe.chat_agent_id) == (UpdateActivity.RUNNING, _LEAD_CHAT_ID)


def test_an_apply_the_record_says_is_landing_is_under_way_whichever_run_the_workspace_shows() -> None:
    state = WorkspaceUpdateState.model_validate(_update_state("IDLE", None, apply_phase="merged"))

    probe = update_run_probe_from_state(state, _LEAD, recurrence_id="")

    assert probe.is_apply_in_progress is True
    assert probe.is_run_alive is True


def test_a_row_with_no_chat_name_is_told_nothing_of_a_run_but_the_record() -> None:
    state = WorkspaceUpdateState.model_validate(_update_state("IDLE", None))

    probe = update_run_probe_from_state(state, "", recurrence_id="")

    assert (probe.is_probe_answered, probe.activity, probe.agent_liveness) == (True, None, UpdateAgentLiveness.UNKNOWN)
    assert probe.is_run_alive is True
    assert probe.run_status is not None and probe.run_status.chat_agent_name == _LEAD


def _routed_manager(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path, handler: ForwardHandler, caller: RecordingMngrCaller
) -> UpdateApplyWindowManager:
    return UpdateApplyWindowManager(
        tracker=SystemInterfaceHealthTracker(),
        store=make_update_state_store(tmp_path),
        mngr_caller=caller,
        workspace_routes=make_fake_workspace_routes_client(handler),
        backend_resolver=MngrCliBackendResolver(),
        concurrency_group=root_concurrency_group,
        dispatch_recovery=_RecoveryRecorder(),
    )


def test_a_workspace_that_serves_its_update_read_is_probed_in_one_request_and_no_command(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    caller = RecordingMngrCaller()
    requests, handler = routing_workspace_forward(
        {_UPDATE_ROUTE: httpx2.Response(200, json=_update_state("WAITING", _lead_run()))}
    )
    manager = _routed_manager(root_concurrency_group, tmp_path, handler, caller)
    agent_id = AgentId.generate()
    begin_dispatched_update_run(manager.store, agent_id, _LEAD)

    probe = manager.probe_run(agent_id)
    record_probe = manager.probe_run_record(agent_id)

    assert (probe.is_probe_answered, probe.activity, probe.chat_agent_id) == (
        True,
        UpdateActivity.WAITING,
        _LEAD_CHAT_ID,
    )
    assert record_probe.run_status is not None and record_probe.run_status.worker_agent_name == "update-worker"
    assert (record_probe.activity, record_probe.agent_liveness) == (None, UpdateAgentLiveness.UNKNOWN)
    assert workspace_route_requests(requests) == [_UPDATE_ROUTE, _UPDATE_ROUTE]
    assert caller.calls == []


@pytest.mark.parametrize(
    "update_answer",
    [
        httpx2.Response(500, json={"detail": "the update state could not be read", "code": "READ_FAILED"}),
        httpx2.Response(502, headers={"X-Mngr-Forward-Reason": "UNREACHABLE"}),
        # The answer of a template whose read this build cannot parse is no evidence about the run.
        httpx2.Response(200, json={"run": _RUN_RECORD}),
    ],
)
def test_an_update_read_that_fails_or_is_not_reached_is_an_unanswered_probe_and_runs_no_command(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path, update_answer: httpx2.Response
) -> None:
    caller = RecordingMngrCaller()
    _, handler = routing_workspace_forward({_UPDATE_ROUTE: update_answer})
    manager = _routed_manager(root_concurrency_group, tmp_path, handler, caller)

    probe = manager.probe_run(AgentId.generate())

    assert probe.is_probe_answered is False
    assert probe.is_run_alive is True
    assert caller.calls == []


def test_a_workspace_from_before_the_routes_is_probed_by_the_command(
    root_concurrency_group: ConcurrencyGroup, tmp_path: Path
) -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=_NO_RUN_STDOUT))
    requests, handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)
    manager = _routed_manager(root_concurrency_group, tmp_path, handler, caller)
    agent_id = AgentId.generate()

    probe = manager.probe_run(agent_id)

    assert probe.is_probe_answered is True
    assert probe.activity is None
    assert caller.calls == [build_update_run_probe_args(str(agent_id))]
    assert workspace_route_requests(requests) == []
