"""Workspace programs run inside a real workspace container built from the default workspace template.

``minds_snapshot_resume`` tests: they run in the sandbox booted from the minds
snapshot (see ``test_snapshot_resume.py``), against its baked workspace, with
the archive and command the app ships each program with (``docker exec``
stands in for ``mngr exec``). They prove what the stubbed unit tests in
``desktop_client/backup_workspace_programs_test.py`` and
``desktop_client/update_*_test.py`` cannot: that a program runs under the
workspace's own ``python3`` with only its archive's modules, and reads and
writes the workspace's real tools and files correctly.
"""

import hashlib
import json
import shlex

import pytest

from imbue.minds.desktop_client.testing import armed_update_schedule_file
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceSettings
from imbue.minds.desktop_client.update_workspace_command import UtcUpdateWindow
from imbue.minds.desktop_client.update_workspace_command import build_read_arguments
from imbue.minds.desktop_client.update_workspace_command import build_update_workspace_command
from imbue.minds.desktop_client.update_workspace_command import parse_update_workspace_facts
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_archive
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_command
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.testing import RunningWorkspaceContainer
from imbue.minds.testing import WORKSPACE_CONTAINER_ROOT
from imbue.minds.testing import exec_in_workspace_container
from imbue.minds.testing import run_workspace_program_in_container
from imbue.minds.workspace_programs import backup_gate_probe
from imbue.minds.workspace_programs import update_workspace
from imbue.minds.workspace_programs import workspace_timezone
from imbue.minds.workspace_programs.backup_protocol import GATE_RESULT_MARKER
from imbue.minds.workspace_programs.update_dispatcher import AGENT_PIDS_DIR
from imbue.minds.workspace_programs.update_dispatcher import DISPATCHER_ARCHIVE_PATH
from imbue.minds.workspace_programs.update_dispatcher import DISPATCHER_LOG_PATH
from imbue.minds.workspace_programs.update_protocol import DISPATCHER_CRON_NAME
from imbue.minds.workspace_programs.update_protocol import DURABLE_CRON_PATH
from imbue.minds.workspace_programs.update_protocol import LIVE_CRON_DIRECTORY
from imbue.minds.workspace_programs.update_protocol import RUN_RECORD_PATH
from imbue.minds.workspace_programs.update_protocol import SCHEDULE_FILE_PATH
from imbue.minds.workspace_programs.update_protocol import UPDATE_COMMAND_RESULT_MARKER
from imbue.minds.workspace_programs.update_protocol import UPDATE_STATE_DIR
from imbue.minds.workspace_programs.workspace_timezone import TIMEZONE_RESULT_MARKER

_LIVE_CRON_PATH = f"{LIVE_CRON_DIRECTORY}/{DISPATCHER_CRON_NAME}"


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.timeout(600)
def test_gate_probe_reads_the_real_workspace_chats_and_backup_ticks(
    running_workspace: RunningWorkspaceContainer,
) -> None:
    probe = run_workspace_program_in_container(
        running_workspace, backup_gate_probe, ("--agent-id", running_workspace.services_agent_id), timeout=300
    )

    assert probe.returncode == 0, (probe.stdout, probe.stderr)
    payload = extract_marker_json(probe.stdout, GATE_RESULT_MARKER)
    assert payload is not None, (probe.stdout, probe.stderr)
    # No gate_error: the program ran the workspace's own `uv run --no-sync mngr list` and
    # found its agents in the real output.
    assert "gate_error" not in payload, payload
    assert isinstance(payload["running_chats"], list), payload
    assert isinstance(payload["backup_tick_in_flight"], bool), payload


def _run_in_workspace_root(workspace: RunningWorkspaceContainer, command: str) -> str:
    completed = exec_in_workspace_container(
        workspace.container_name, f"cd {WORKSPACE_CONTAINER_ROOT} && {command}", timeout=120
    )
    assert completed.returncode == 0, (command, completed.stdout, completed.stderr)
    return completed.stdout


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.timeout(600)
def test_update_program_installs_its_own_archive_as_the_dispatcher_cron_runs(
    running_workspace: RunningWorkspaceContainer,
) -> None:
    """A refreshing ``read`` copies the program's archive in and writes the cron line, and the tick runs from it.

    The schedule is written as an arm leaves it rather than armed, since an arm also needs an AI
    account signed in to the workspace, which the snapshot's need not have; its window is empty, so
    the tick dispatches nothing.
    """
    armed_schedule = armed_update_schedule_file(
        ceiling_ref="minds-v0.0.1", window_start_minute_utc=0, window_length_minutes=0
    )
    settings = UpdateWorkspaceSettings(
        ceiling_ref="minds-v0.0.2",
        window=UtcUpdateWindow(start_minute_utc=60, length_minutes=0),
        is_backup_configured=True,
    )
    _run_in_workspace_root(
        running_workspace,
        f"mkdir -p {shlex.quote(UPDATE_STATE_DIR)} && "
        f"printf %s {shlex.quote(json.dumps(armed_schedule))} > {shlex.quote(SCHEDULE_FILE_PATH)}",
    )
    try:
        read = exec_in_workspace_container(
            running_workspace.container_name,
            f"cd {WORKSPACE_CONTAINER_ROOT} && "
            + build_update_workspace_command(
                "read", build_read_arguments(settings, is_sign_in_checked=False, fact_write_arguments=())
            ),
            timeout=300,
        )

        assert read.returncode == 0, (read.stdout, read.stderr)
        payload = extract_marker_json(read.stdout, UPDATE_COMMAND_RESULT_MARKER)
        assert payload is not None, (read.stdout, read.stderr)
        facts = parse_update_workspace_facts(payload)
        assert facts.schedule is not None
        assert (facts.schedule.ceiling_ref, facts.schedule.window_start_minute_utc) == ("minds-v0.0.2", 60)
        installed_digest = _run_in_workspace_root(running_workspace, f"sha256sum {DISPATCHER_ARCHIVE_PATH}").split()[0]
        assert installed_digest == hashlib.sha256(build_workspace_program_archive(update_workspace)).hexdigest()
        tick_command = f"&& python3 {DISPATCHER_ARCHIVE_PATH} tick >> {DISPATCHER_LOG_PATH} 2>&1"
        assert tick_command in _run_in_workspace_root(running_workspace, f"cat {_LIVE_CRON_PATH}")
        assert tick_command in _run_in_workspace_root(running_workspace, f"cat {DURABLE_CRON_PATH}")

        tick = exec_in_workspace_container(
            running_workspace.container_name,
            f"cd {WORKSPACE_CONTAINER_ROOT} && python3 {DISPATCHER_ARCHIVE_PATH} tick",
            timeout=300,
        )

        assert tick.returncode == 0, (tick.stdout, tick.stderr)
        assert json.loads(_run_in_workspace_root(running_workspace, f"cat {SCHEDULE_FILE_PATH}"))["ceiling"] == (
            "minds-v0.0.2"
        )
    finally:
        _run_in_workspace_root(
            running_workspace,
            f"rm -f {SCHEDULE_FILE_PATH} {DISPATCHER_ARCHIVE_PATH} {DISPATCHER_LOG_PATH} {_LIVE_CRON_PATH} "
            f"{DURABLE_CRON_PATH}",
        )


_HOLD_TEST_LEAD = "Update-to-oom-hold-test"
_HOLD_TEST_LEAD_ID = "agent-" + "e" * 32
_HOLD_TEST_WORKER = "update-self-oom-hold-test"
_HOLD_TEST_WORKER_ID = "agent-" + "f" * 32
# An empty host dir lists no services agent, so the tick's watchdog leaves the test's run alone.
_HOLD_TEST_HOST_DIR = "/tmp/minds-oom-hold-test-host-dir"
_HOLD_TEST_RUN_BACKUP = f"{RUN_RECORD_PATH}.oom-hold-test-backup"


def _start_registered_agent_process(
    workspace: RunningWorkspaceContainer, agent_name: str, agent_id: str, is_worker: bool, oom_score_adj: int
) -> int:
    """A process launched as ``agent_name`` at ``oom_score_adj``, in the registry as the workspace's user writes it."""
    pid = int(
        _run_in_workspace_root(
            workspace, f"{{ MNGR_AGENT_NAME={shlex.quote(agent_name)} nohup sleep 600 >/dev/null 2>&1 & echo $!; }}"
        ).strip()
    )
    entry = json.dumps({"agent_name": agent_name, "is_worker": is_worker, "agent_id": agent_id})
    entry_path = f"{AGENT_PIDS_DIR}/{pid}.json"
    _run_in_workspace_root(
        workspace,
        f"echo {oom_score_adj} > /proc/{pid}/oom_score_adj && mkdir -p {AGENT_PIDS_DIR} && "
        f"printf %s {shlex.quote(entry)} > {entry_path} && chown --reference=. {entry_path}",
    )
    return pid


def _hold_test_tick(workspace: RunningWorkspaceContainer) -> None:
    command = build_workspace_program_command(
        update_workspace, ["tick"], python_command=f"MNGR_HOST_DIR={_HOLD_TEST_HOST_DIR} python3"
    )
    tick = exec_in_workspace_container(
        workspace.container_name, f"cd {WORKSPACE_CONTAINER_ROOT} && {command}", timeout=300
    )
    assert tick.returncode == 0, (tick.stdout, tick.stderr)


def _hold_test_reading(workspace: RunningWorkspaceContainer, pid: int) -> tuple[int, dict[str, object], str]:
    """The process's ``oom_score_adj``, its registry entry, and the entry's owner."""
    oom_score_adj = int(_run_in_workspace_root(workspace, f"cat /proc/{pid}/oom_score_adj"))
    entry_path = f"{AGENT_PIDS_DIR}/{pid}.json"
    entry = json.loads(_run_in_workspace_root(workspace, f"cat {entry_path}"))
    owner = _run_in_workspace_root(workspace, f"stat -c %U:%G {entry_path}").strip()
    return oom_score_adj, entry, owner


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.timeout(600)
def test_the_dispatcher_holds_an_in_flight_runs_agents_and_releases_them_once_it_has_a_verdict(
    running_workspace: RunningWorkspaceContainer,
) -> None:
    """Against the workspace's real ``/proc`` and agent-pid registry, as root the way cron runs the tick.

    The agents are stand-in processes launched under the run's agent names, so no real agent is touched.
    """
    workspace_owner = _run_in_workspace_root(running_workspace, "stat -c %U:%G .").strip()
    _run_in_workspace_root(
        running_workspace, f"if [ -f {RUN_RECORD_PATH} ]; then mv {RUN_RECORD_PATH} {_HOLD_TEST_RUN_BACKUP}; fi"
    )
    pids: list[int] = []
    try:
        lead_pid = _start_registered_agent_process(running_workspace, _HOLD_TEST_LEAD, _HOLD_TEST_LEAD_ID, False, 560)
        pids.append(lead_pid)
        worker_pid = _start_registered_agent_process(
            running_workspace, _HOLD_TEST_WORKER, _HOLD_TEST_WORKER_ID, True, 600
        )
        pids.append(worker_pid)
        run = {"chat_agent_name": _HOLD_TEST_LEAD, "worker_agent_name": _HOLD_TEST_WORKER, "verdict": None}
        _run_in_workspace_root(
            running_workspace,
            f"mkdir -p {UPDATE_STATE_DIR} && printf %s {shlex.quote(json.dumps(run))} > {RUN_RECORD_PATH}",
        )

        _hold_test_tick(running_workspace)

        assert _hold_test_reading(running_workspace, lead_pid) == (
            90,
            {
                "agent_name": _HOLD_TEST_LEAD,
                "is_worker": False,
                "agent_id_held_by_update_dispatcher": _HOLD_TEST_LEAD_ID,
            },
            workspace_owner,
        )
        assert _hold_test_reading(running_workspace, worker_pid)[0] == 90

        _run_in_workspace_root(
            running_workspace,
            f"printf %s {shlex.quote(json.dumps({**run, 'verdict': 'UPDATED'}))} > {RUN_RECORD_PATH}",
        )
        _hold_test_tick(running_workspace)

        assert _hold_test_reading(running_workspace, lead_pid) == (
            560,
            {"agent_name": _HOLD_TEST_LEAD, "is_worker": False, "agent_id": _HOLD_TEST_LEAD_ID},
            workspace_owner,
        )
        assert _hold_test_reading(running_workspace, worker_pid)[0] == 600
    finally:
        _run_in_workspace_root(
            running_workspace,
            " ; ".join(
                [f"kill {pid} ; rm -f {AGENT_PIDS_DIR}/{pid}.json" for pid in pids]
                + [
                    f"rm -rf {RUN_RECORD_PATH} {DISPATCHER_LOG_PATH} {_HOLD_TEST_HOST_DIR}",
                    f"if [ -f {_HOLD_TEST_RUN_BACKUP} ]; then mv {_HOLD_TEST_RUN_BACKUP} {RUN_RECORD_PATH}; fi",
                ]
            ),
        )


_TIMEZONE_STATE_SNAPSHOT_SCRIPT = (
    "for f in data/.state/user_timezone data/.state/user_timezone_source /etc/timezone; do "
    'if [ -e "$f" ]; then printf "%s=%s\\n" "$f" "$(base64 -w0 "$f")"; else printf "%s=ABSENT\\n" "$f"; fi; done; '
    'printf "/etc/localtime=%s\\n" "$(readlink /etc/localtime)"'
)


def _restore_timezone_state_script(snapshot: str) -> str:
    """The shell that puts the timezone files and the localtime link back as ``snapshot`` recorded them."""
    clauses: list[str] = []
    for line in snapshot.strip().splitlines():
        path, _, value = line.partition("=")
        if path == "/etc/localtime":
            # A localtime that was not a link has no target to put back.
            if value:
                clauses.append(f"ln -sfn {shlex.quote(value)} /etc/localtime")
        elif value == "ABSENT":
            clauses.append(f"rm -f {shlex.quote(path)}")
        else:
            clauses.append(f"printf %s {shlex.quote(value)} | base64 -d > {shlex.quote(path)}")
    return " && ".join(clauses)


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.timeout(600)
def test_timezone_program_switches_the_real_containers_clock_and_records_who_chose_it(
    running_workspace: RunningWorkspaceContainer,
) -> None:
    snapshot = _run_in_workspace_root(running_workspace, _TIMEZONE_STATE_SNAPSHOT_SCRIPT)
    try:
        chosen = run_workspace_program_in_container(
            running_workspace, workspace_timezone, ("--set", "Pacific/Chatham", "--chosen-by-user"), timeout=120
        )
        assert chosen.returncode == 0, (chosen.stdout, chosen.stderr)
        payload = extract_marker_json(chosen.stdout, TIMEZONE_RESULT_MARKER)
        assert payload is not None, (chosen.stdout, chosen.stderr)
        assert payload["set_outcome"] == "applied", payload
        assert payload["timezone"] == "Pacific/Chatham"
        assert payload["is_chosen_by_user"] is True
        # A program started after the change runs on the new zone (Chatham is +12:45, or +13:45 in summer).
        assert _run_in_workspace_root(running_workspace, "date +%z").strip() in ("+1245", "+1345")

        inherited = run_workspace_program_in_container(
            running_workspace, workspace_timezone, ("--set", "Asia/Kathmandu"), timeout=120
        )
        inherited_payload = extract_marker_json(inherited.stdout, TIMEZONE_RESULT_MARKER)
        assert inherited_payload is not None, (inherited.stdout, inherited.stderr)
        assert inherited_payload["is_chosen_by_user"] is False
        assert _run_in_workspace_root(running_workspace, "cat /etc/timezone").strip() == "Asia/Kathmandu"
    finally:
        _run_in_workspace_root(running_workspace, _restore_timezone_state_script(snapshot))
