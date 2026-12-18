"""Tests for the workspace-side backup programs, run for real against temp git repos.

The programs are executed exactly as they are on a workspace -- through the
shell command that ships their archive, via ``bash -c`` -- with a stub ``uv`` / ``supervisorctl``
placed on PATH so the mngr-list gate and the service restart behave like a
healthy (or deliberately broken) workspace without any real infrastructure.
The restore-program tests additionally run against a real local restic repo.
"""

import inspect
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from imbue.minds.desktop_client.restic_cli import _get_restic_binary
from imbue.minds.desktop_client.testing import restic_backup_a_file
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_command
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.testing import run_git_for_backup_test
from imbue.minds.testing import tag_cross_layout_release_content
from imbue.minds.testing import tag_newer_release_content
from imbue.minds.testing import write_stub_supervisorctl
from imbue.minds.workspace_programs import backup_apply_update
from imbue.minds.workspace_programs import backup_check
from imbue.minds.workspace_programs import backup_gate_probe
from imbue.minds.workspace_programs import backup_restore
from imbue.minds.workspace_programs.backup_protocol import BackupProgramFailureReason
from imbue.minds.workspace_programs.backup_protocol import BackupProgramStatus
from imbue.minds.workspace_programs.backup_protocol import CHECK_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import GATE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import RESTORE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import UPDATE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import parse_backup_program_status
from imbue.minds.workspace_programs.backup_support import resolve_chat_gate


def _make_workspace_repo(tmp_path: Path, *, code_path: str = "libs/host_backup") -> Path:
    """A git repo shaped like a machine: the backup-service code dir + an unrelated file.

    ``code_path`` is the repo-relative backup-service directory (pass
    ``system/services/host_backup`` for a repo shaped like the creation-rename
    template, ``system/libs/host_backup`` for the decluttered one).
    """
    repo = tmp_path / "workspace"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True, timeout=60)
    backup_dir = repo / code_path
    backup_dir.mkdir(parents=True)
    (backup_dir / "service.py").write_text("VERSION = 1\n")
    (repo / "other.txt").write_text("unrelated\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "initial")
    return repo


def _run_program(
    repo: Path,
    program: ModuleType,
    args: tuple[str, ...],
    *,
    extra_path: Path | None = None,
    env_overrides: dict[str, str] | None = None,
    launcher: tuple[str, ...] = ("bash", "-c"),
) -> dict:
    """Run ``program`` as a workspace would. ``launcher`` is the argv the shell command is appended to."""
    command = build_workspace_program_command(program, args)
    env = dict(os.environ)
    if extra_path is not None:
        env["PATH"] = f"{extra_path}:{env['PATH']}"
    env.pop("MNGR_AGENT_STATE_DIR", None)
    # Dropped so a developer who exports it cannot make the tolerance tests pass
    # on their machine and fail everywhere else.
    env.pop("MNGR_ALLOW_UNKNOWN_CONFIG", None)
    if env_overrides:
        env.update(env_overrides)
    result = subprocess.run(
        [*launcher, command], cwd=repo, capture_output=True, text=True, check=False, timeout=300, env=env
    )
    return {"stdout": result.stdout, "stderr": result.stderr, "returncode": result.returncode}


def _backup_events_log(host_dir: Path) -> Path:
    """Where the gate probe reads agent-x's backup events under ``host_dir``, its directory created."""
    events_path = host_dir / "agents" / "agent-x" / "events" / "backup" / "events.jsonl"
    events_path.parent.mkdir(parents=True)
    return events_path


def _backup_event_lines(*events: tuple[str, str]) -> str:
    """JSONL for ``(type, tick_id)`` backup events, one per line."""
    return "".join(json.dumps({"type": event_type, "tick_id": tick_id}) + "\n" for event_type, tick_id in events)


def _make_stub_bin(
    tmp_path: Path,
    *,
    agents_json: str = '{"agents": [], "errors": []}',
    restart_ok: bool = True,
    sync_ok: bool = True,
    list_ok: bool = True,
    is_unknown_config_fatal: bool = False,
    supervisorctl_call_log: Path | None = None,
    supervisorctl_status_lines: tuple[str, ...] | None = None,
    supervisorctl_status_lines_after_restart: tuple[str, ...] | None = None,
    reread_ok: bool = True,
    manual_programs: tuple[str, ...] = (),
) -> Path:
    """A PATH dir with stub `uv` and `supervisorctl` acting like a healthy machine.

    ``sync_ok=False`` fails `uv sync` (a post-restore failpoint for the
    restore script); ``list_ok=False`` fails `uv run --no-sync mngr list` (a broken
    machine whose chat gate cannot answer); ``is_unknown_config_fatal=True``
    fails every `uv run --no-sync mngr` at config parse unless the tolerance is set (a
    machine whose settings.toml names config its own mngr does not know);
    ``supervisorctl_call_log`` and the ``supervisorctl_status_lines*`` rosters
    are forwarded to the supervisorctl stub for lifecycle-order and
    differential-verification assertions.
    """
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir(exist_ok=True)
    uv_stub = stub_bin / "uv"
    list_response = (
        f"  echo '{agents_json}'\n  exit 0\n" if list_ok else '  echo "injected mngr list failure" >&2\n  exit 1\n'
    )
    strict_config_response = (
        'if [ "$1 $2 $3" = "run --no-sync mngr" ] && [ "${MNGR_ALLOW_UNKNOWN_CONFIG:-}" != "1" ]; then\n'
        "  echo \"Error: Unknown fields in agent_types.opencode: ['auto_allow_permissions']\" >&2\n"
        "  exit 1\n"
        "fi\n"
    )
    uv_stub.write_text(
        "#!/bin/bash\n"
        + (strict_config_response if is_unknown_config_fatal else "")
        + 'if [ "$1 $2 $3 $4" = "run --no-sync mngr list" ]; then\n'
        + list_response
        + "fi\n"
        + ("" if sync_ok else 'if [ "$1" = "sync" ]; then echo "injected uv sync failure" >&2; exit 1; fi\n')
        + "exit 0\n"
    )
    uv_stub.chmod(0o755)
    write_stub_supervisorctl(
        stub_bin,
        is_restart_ok=restart_ok,
        call_log_path=supervisorctl_call_log,
        status_lines=supervisorctl_status_lines,
        status_lines_after_restart=supervisorctl_status_lines_after_restart,
        is_reread_ok=reread_ok,
        manual_programs=manual_programs,
    )
    return stub_bin


def _running_chat_agents_json(repo: Path) -> str:
    agents = [
        {"name": "chat-1", "id": "agent-1", "type": "claude", "state": "RUNNING", "work_dir": str(repo)},
        {"name": "services", "id": "agent-2", "type": "main", "state": "RUNNING", "work_dir": str(repo)},
        {"name": "worker-1", "id": "agent-3", "type": "worker", "state": "RUNNING", "work_dir": str(repo / "wt")},
    ]
    return json.dumps({"agents": agents, "errors": []})


def test_update_and_restore_programs_sync_with_all_packages() -> None:
    # `uv sync` is exact: a root-closure-scoped sync prunes uv workspace
    # members that are not root dependencies from the venv, deleting their
    # console scripts and spawn-erroring their `uv run <name>` supervisord
    # programs on the restart that follows. Every sync these programs run must
    # therefore be --all-packages, matching the workspace's boot-time
    # converge. Asserting on the source covers all call sites (including the
    # update rollback path).
    for program in (backup_apply_update, backup_restore):
        source = inspect.getsource(program)
        assert '["uv", "sync", "--all-packages"]' in source
        assert '["uv", "sync"]' not in source


@pytest.mark.parametrize("raw_status", [None, "", "paused", 1])
def test_a_missing_or_malformed_status_reads_as_failed(raw_status: object) -> None:
    assert parse_backup_program_status(raw_status) == BackupProgramStatus.FAILED


def test_a_program_runs_in_process_from_the_arguments_its_main_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Outside any git repository the check cannot resolve the tag and reports it
    # as given, so the answer shows the arguments reached it; this process's own
    # argv is pytest's and never does.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    backup_check.main(["--minimum-tag", "minds-v9.9.9", "--official-url", str(tmp_path / "nowhere")])

    payload = extract_marker_json(capsys.readouterr().out, CHECK_RESULT_MARKER)
    assert payload is not None
    assert payload["target_tag"] == "minds-v9.9.9"
    assert payload["code_state"] == "unverifiable"
    assert payload["verification_disabled"] is False


def test_the_check_answers_the_flag_alone_when_the_workspace_turned_verification_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A disabled workspace's check is one cheap read: the flag, and none of the expensive work."""
    monkeypatch.chdir(tmp_path)
    backup_toml = tmp_path / "data" / "system" / "backup.toml"
    backup_toml.parent.mkdir(parents=True)
    backup_toml.write_text("verification_disabled = true\n")

    backup_check.main(["--minimum-tag", "minds-v9.9.9", "--official-url", str(tmp_path / "nowhere")])

    payload = extract_marker_json(capsys.readouterr().out, CHECK_RESULT_MARKER)
    assert payload == {"schema": 1, "verification_disabled": True}


# The tests below marked flaky time out at the 10s per-test budget while shelling out
# to git, under xdist contention on a loaded machine; they pass in isolation (the whole
# file: 47 passed in 2m50s). Observed stalling in two places: waiting on the child's
# output in subprocess.communicate, and waiting on the exec-status pipe inside
# Popen.__init__ -- the second is the child being slow to even start, which the first
# does not distinguish from a slow git. Retried rather than lengthened: the timeout is
# the suite-wide budget, and the same work fits inside it when nothing is competing.
@pytest.mark.flaky
def test_check_script_reports_matches_when_tag_equals_worktree(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v1.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["target_tag"] == "minds-v1.0.0"
    assert payload["code_state"] == "matches"
    assert payload["service_state"] == "running"
    assert payload["env"] == {"present": False}


def test_check_script_reports_newer_when_tag_is_ancestor(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    (repo / "libs" / "host_backup" / "service.py").write_text("VERSION = 2\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "local improvement on top of the tag")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v1.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "newer"


def test_check_script_reports_outdated_when_tag_is_not_an_ancestor(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    # The tag lives on a side branch ahead of main: main's content differs and
    # does not contain the tag -> outdated.
    tag_newer_release_content(repo)
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "outdated"


# Marked flaky: observed timing out under the default 10s budget only when
# run alongside the full suite under heavy parallel load (git/subprocess I/O
# in _run_program and tag_newer_release_content), while passing cleanly in
# isolation and every sibling check_script test in this file uses the same
# unextended default -- a load-dependent fluke, not a defect in the test body.
@pytest.mark.flaky
def test_check_script_reports_outdated_on_a_new_layout_workspace(tmp_path: Path) -> None:
    # A workspace shaped like the decluttered template keeps the backup code at
    # system/libs/host_backup. The check must diff that path (a stale
    # libs/host_backup filter would match nothing on either side and wrongly
    # read "matches").
    repo = _make_workspace_repo(tmp_path, code_path="system/libs/host_backup")
    tag_newer_release_content(repo, code_path="system/libs/host_backup")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "outdated"


# Flaky for the reason noted above test_check_script_reports_matches_when_tag_equals_worktree.
@pytest.mark.flaky
def test_check_script_reports_outdated_on_a_creation_rename_layout_workspace(tmp_path: Path) -> None:
    # A workspace shaped like the creation-rename template keeps the backup
    # code at system/services/host_backup, checked against a tag with the same
    # layout. The check must resolve and diff that path.
    repo = _make_workspace_repo(tmp_path, code_path="system/services/host_backup")
    tag_newer_release_content(repo, code_path="system/services/host_backup")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "outdated"


def test_check_script_reports_outdated_when_the_tag_uses_the_pre_declutter_layout(tmp_path: Path) -> None:
    # A decluttered workspace checked against a tag cut before the declutter:
    # the tag stores the code at libs/host_backup, the workspace at
    # system/libs/host_backup. Differing content must read as outdated (a
    # same-path diff would see nothing on the tag side).
    repo = _make_workspace_repo(tmp_path, code_path="system/libs/host_backup")
    tag_cross_layout_release_content(
        repo, workspace_code_path="system/libs/host_backup", tag_code_path="libs/host_backup"
    )
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "outdated"


def test_check_script_reports_unverifiable_when_minimum_tag_is_missing(tmp_path: Path) -> None:
    # The minimum tag has no highest-tag fallback: missing after a (failed)
    # fetch from the official remote means the check cannot run.
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo,
        backup_check,
        ("--minimum-tag", "minds-v9.9.9", "--official-url", str(tmp_path / "nonexistent-remote")),
        extra_path=stub_bin,
    )
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "unverifiable"
    assert payload["target_tag"] == "minds-v9.9.9"


def test_check_script_fetches_missing_minimum_tag_from_the_official_remote(tmp_path: Path) -> None:
    # The workspace lacks the minimum tag locally; the script must add the
    # `official` remote pointing at the given URL and fetch the tag from it.
    template_parent = tmp_path / "template-parent"
    template_parent.mkdir()
    template = _make_workspace_repo(template_parent)
    run_git_for_backup_test(template, "tag", "minds-v1.0.0")
    repo = tmp_path / "workspace-clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-tags", str(template), str(repo)], check=True, capture_output=True, timeout=60
    )
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo,
        backup_check,
        ("--minimum-tag", "minds-v1.0.0", "--official-url", str(template)),
        extra_path=stub_bin,
    )
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "matches"
    remote_url = subprocess.run(
        ["git", "remote", "get-url", "official"], cwd=repo, capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()
    assert remote_url == str(template)


def test_check_script_repoints_a_wrong_official_remote(tmp_path: Path) -> None:
    # Imbue Studio owns the `official` remote name: an existing remote pointing
    # elsewhere is idempotently repointed at the given URL.
    template_parent = tmp_path / "template-parent"
    template_parent.mkdir()
    template = _make_workspace_repo(template_parent)
    run_git_for_backup_test(template, "tag", "minds-v1.0.0")
    repo = tmp_path / "workspace-clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-tags", str(template), str(repo)], check=True, capture_output=True, timeout=60
    )
    subprocess.run(
        ["git", "remote", "add", "official", str(tmp_path / "somewhere-else")],
        cwd=repo,
        check=True,
        capture_output=True,
        timeout=60,
    )
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo,
        backup_check,
        ("--minimum-tag", "minds-v1.0.0", "--official-url", str(template)),
        extra_path=stub_bin,
    )
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["code_state"] == "matches"
    remote_url = subprocess.run(
        ["git", "remote", "get-url", "official"], cwd=repo, capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()
    assert remote_url == str(template)


def test_check_script_accepts_installed_identity_at_or_above_the_minimum(tmp_path: Path) -> None:
    # A workspace updated by content commit (`backup-update: minds-v2.0.0`)
    # never gains the minimum tag as an ancestor; the installed identity at or
    # above the minimum must still read as fine.
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    (repo / "libs" / "host_backup" / "service.py").write_text("VERSION = 2\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "backup-update: minds-v2.0.0")
    # Orphan the minimum tag onto a side commit so it is NOT an ancestor.
    run_git_for_backup_test(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    (repo / "side.txt").write_text("side\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "side content")
    run_git_for_backup_test(repo, "tag", "-f", "minds-v1.0.0")
    run_git_for_backup_test(repo, "checkout", "-q", "main")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v1.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    assert payload["installed_version"] == "minds-v2.0.0"
    assert payload["code_state"] == "newer"


def test_check_script_reports_env_sha_and_content(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    env_path = repo / "data" / ".secrets" / "restic.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text("RESTIC_REPOSITORY=s3:r\nRESTIC_PASSWORD=p\n")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v1.0.0"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], CHECK_RESULT_MARKER)
    assert payload is not None, run
    env_info = payload["env"]
    assert isinstance(env_info, dict)
    env_map: dict[str, object] = {str(key): value for key, value in env_info.items()}
    assert env_map["present"] is True
    sha_value = env_map["sha256"]
    assert isinstance(sha_value, str) and len(sha_value) == 64
    assert "content_b64" in env_map


def test_gate_probe_reports_running_chats_excluding_main_and_worktrees(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(tmp_path, agents_json=_running_chat_agents_json(repo))
    run = _run_program(repo, backup_gate_probe, ("--agent-id", "agent-x"), extra_path=stub_bin)
    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["running_chats"] == ["chat-1"]
    assert payload["backup_tick_in_flight"] is False


def test_gate_probe_reports_a_chat_whose_state_is_unreadable_apart_from_the_running_ones(tmp_path: Path) -> None:
    """A loaded workspace can fail to read a chat's state; the probe says so without calling the chat running."""
    repo = _make_workspace_repo(tmp_path)
    agents = [
        {"name": "chat-1", "id": "agent-1", "type": "claude", "state": "UNKNOWN", "work_dir": str(repo)},
        {"name": "chat-2", "id": "agent-2", "type": "claude", "state": "STOPPED", "work_dir": str(repo)},
        {"name": "chat-3", "id": "agent-3", "type": "claude", "state": "RUNNING", "work_dir": str(repo)},
    ]
    stub_bin = _make_stub_bin(tmp_path, agents_json=json.dumps({"agents": agents, "errors": []}))

    run = _run_program(repo, backup_gate_probe, ("--agent-id", "agent-x"), extra_path=stub_bin)

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["running_chats"] == ["chat-3"]
    assert payload["unreadable_chats"] == ["chat-1"]


def test_gate_probe_answers_in_a_machine_whose_own_mngr_config_it_cannot_parse(tmp_path: Path) -> None:
    """An unanswerable gate reads as "chats running", which declines the update that would fix it."""
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(tmp_path, agents_json=_running_chat_agents_json(repo), is_unknown_config_fatal=True)

    run = _run_program(repo, backup_gate_probe, ("--agent-id", "agent-x"), extra_path=stub_bin)

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert "gate_error" not in payload, payload
    assert payload["running_chats"] == ["chat-1"]


def _busy_and_idle_chat_agents(repo: Path) -> list[dict[str, str]]:
    """One chat RUNNING, two WAITING on a background task (named, and known only by id), one WAITING
    for the user, one stopped with its task's marker still live, and a busy worker in its own worktree."""
    return [
        {"name": "chat-1", "id": "agent-1", "type": "claude", "state": "RUNNING", "work_dir": str(repo)},
        {"name": "chat-2", "id": "agent-2", "type": "claude", "state": "WAITING", "work_dir": str(repo)},
        {"name": "chat-3", "id": "agent-3", "type": "claude", "state": "WAITING", "work_dir": str(repo)},
        {"name": "chat-4", "id": "agent-4", "type": "claude", "state": "WAITING", "work_dir": str(repo)},
        {"name": "chat-5", "id": "agent-5", "type": "claude", "state": "STOPPED", "work_dir": str(repo)},
        {"name": "worker-1", "id": "agent-6", "type": "worker", "state": "WAITING", "work_dir": str(repo / "wt")},
    ]


def _background_chat(agent_id: str, agent_name: str, *, is_busy: bool, tasks: list[dict[str, object]]) -> dict:
    """One chat in ``background_tasks.py list --format json``, whose chat id is its active agent's id."""
    return {
        "chat_id": agent_id,
        "active_agent_id": agent_id,
        "active_agent_name": agent_name,
        "is_busy": is_busy,
        "background_tasks": tasks,
    }


def _task(source: str, pid: int) -> dict[str, object]:
    task: dict[str, object] = {
        "source": source,
        "id": f"{source}-{pid}",
        "description": "a long build",
        "started_at": "",
        "pid": pid,
    }
    if source == "harness":
        task["harness"] = "claude"
    return task


def _background_chats_json(*, runner_pid: int = 1, claude_task_pid: int = 1, other_runner_pid: int = 1) -> str:
    """The CLI's answer for the agents above: chat-2 named by the chat app, chat-3 known only by its
    chat id (the file fallback), chat-4's chat no longer busy, and chat-5 and the worker busy on
    runners of their own (``other_runner_pid``)."""
    chats = [
        _background_chat(
            "agent-2",
            "chat-2",
            is_busy=True,
            tasks=[_task("run_in_background", runner_pid), _task("harness", claude_task_pid)],
        ),
        _background_chat("agent-3", "", is_busy=True, tasks=[_task("harness", claude_task_pid)]),
        _background_chat("agent-4", "chat-4", is_busy=False, tasks=[_task("harness", claude_task_pid)]),
        _background_chat("agent-5", "", is_busy=True, tasks=[_task("run_in_background", other_runner_pid)]),
        _background_chat("agent-6", "worker-1", is_busy=True, tasks=[_task("run_in_background", other_runner_pid)]),
    ]
    return json.dumps({"source": "chat_app", "chats": chats})


def _commit_background_tasks_cli(repo: Path, output: str) -> None:
    """Give the workspace a stand-in for the template's background-task CLI that prints ``output``."""
    cli = repo / "system" / "scripts" / "background_tasks.py"
    cli.parent.mkdir(parents=True)
    cli.write_text(f"import sys\nsys.stdout.write({output!r})\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "add the background-task cli")


@pytest.mark.parametrize(
    ("is_cli_present", "expected_chats"), ((True, ["chat-1", "chat-2", "chat-3"]), (False, ["chat-1"]))
)
def test_gate_probe_counts_a_waiting_chat_whose_chat_is_busy_as_running(
    tmp_path: Path, is_cli_present: bool, expected_chats: list[str]
) -> None:
    """A chat parked on a background task resumes on its own; a template without the CLI has only mngr list."""
    repo = _make_workspace_repo(tmp_path)
    if is_cli_present:
        _commit_background_tasks_cli(repo, _background_chats_json())
    agents_json = json.dumps({"agents": _busy_and_idle_chat_agents(repo), "errors": []})
    stub_bin = _make_stub_bin(tmp_path, agents_json=agents_json)

    run = _run_program(repo, backup_gate_probe, ("--agent-id", "agent-x"), extra_path=stub_bin)

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert "gate_error" not in payload, payload
    assert payload["running_chats"] == expected_chats


def test_gate_probe_counts_a_chat_handed_off_to_another_agent_as_busy_from_the_file_fallback(tmp_path: Path) -> None:
    """With the chat app down the CLI knows a chat only by its own id, the id of the chat's first agent; the agent
    the chat was handed off to is tied to it by its ``chat_id`` label."""
    repo = _make_workspace_repo(tmp_path)
    fallback_answer = {
        "source": "files",
        "chats": [_background_chat("agent-first", "", is_busy=True, tasks=[_task("run_in_background", 1)])],
    }
    _commit_background_tasks_cli(repo, json.dumps(fallback_answer))
    agents = [
        {"name": "chat-first", "id": "agent-first", "state": "STOPPED", "labels": {"chat_id": "agent-first"}},
        {"name": "chat-successor", "id": "agent-successor", "state": "WAITING", "labels": {"chat_id": "agent-first"}},
        {"name": "chat-other", "id": "agent-other", "state": "WAITING", "labels": {"chat_id": "agent-other"}},
    ]
    listed = [{**agent, "type": "claude", "work_dir": str(repo)} for agent in agents]
    stub_bin = _make_stub_bin(tmp_path, agents_json=json.dumps({"agents": listed, "errors": []}))

    run = _run_program(repo, backup_gate_probe, ("--agent-id", "agent-x"), extra_path=stub_bin)

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["running_chats"] == ["chat-successor"]


def _write_stateful_mngr_uv_stub(
    stub_bin: Path,
    agents: list[dict[str, str]],
    stop_log: Path,
    # What a stopped agent's state reads on each `mngr list` after its stop, in order; the last
    # entry holds. ("UNKNOWN", "STOPPED") is a loaded workspace whose first re-read times out.
    states_after_stop: tuple[str, ...],
) -> None:
    """A `uv` whose `mngr stop <name>` logs the name and lists that agent as ``states_after_stop`` says afterwards."""
    uv_stub = stub_bin / "uv"
    list_counter = stub_bin / "lists-after-stop.txt"
    uv_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"agents = {agents!r}\n"
        f"stop_log = {str(stop_log)!r}\n"
        f"list_counter = {str(list_counter)!r}\n"
        f"states_after_stop = {list(states_after_stop)!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:4] == ['run', '--no-sync', 'mngr', 'stop']:\n"
        "    with open(stop_log, 'a') as handle:\n"
        "        handle.write(args[4] + '\\n')\n"
        "    sys.exit(0)\n"
        "if args[:4] == ['run', '--no-sync', 'mngr', 'list']:\n"
        "    try:\n"
        "        stopped = open(stop_log).read().split()\n"
        "    except OSError:\n"
        "        stopped = []\n"
        "    if stopped:\n"
        "        try:\n"
        "            lists_after_stop = int(open(list_counter).read())\n"
        "        except OSError:\n"
        "            lists_after_stop = 0\n"
        "        with open(list_counter, 'w') as handle:\n"
        "            handle.write(str(lists_after_stop + 1))\n"
        "        state_after_stop = states_after_stop[min(lists_after_stop, len(states_after_stop) - 1)]\n"
        "        for agent in agents:\n"
        "            if agent['name'] in stopped:\n"
        "                agent['state'] = state_after_stop\n"
        "    print(json.dumps({'agents': agents, 'errors': []}))\n"
        "sys.exit(0)\n"
    )
    uv_stub.chmod(0o755)


def _start_session_leader() -> subprocess.Popen[bytes]:
    """A process leading its own session, as a ``run_in_background.py`` runner does."""
    return subprocess.Popen(["sleep", "36284"], start_new_session=True)


def test_apply_update_with_stop_chats_stops_busy_chats_and_ends_their_runners(tmp_path: Path) -> None:
    """A runner outlives its agent's stop and its report would wake the chat mid-update; Claude's own tasks
    die with Claude, so they are left alone, as are the runners of chats the update does not stop."""
    runner = _start_session_leader()
    claude_task = _start_session_leader()
    other_runner = _start_session_leader()
    try:
        repo = _make_workspace_repo(tmp_path)
        _commit_background_tasks_cli(
            repo,
            _background_chats_json(
                runner_pid=runner.pid, claude_task_pid=claude_task.pid, other_runner_pid=other_runner.pid
            ),
        )
        run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
        stub_bin = _make_stub_bin(tmp_path)
        stop_log = tmp_path / "stopped.txt"
        _write_stateful_mngr_uv_stub(stub_bin, _busy_and_idle_chat_agents(repo), stop_log, ("STOPPED",))

        run = _run_program(
            repo,
            backup_apply_update,
            ("--minds-version", "1.0.0", "--agent-id", "agent-x", "--stop-chats"),
            extra_path=stub_bin,
        )

        payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
        assert payload is not None, run
        assert payload["status"] == "ok", payload
        assert stop_log.read_text().split() == ["chat-1", "chat-2", "chat-3"]
        assert runner.wait(timeout=5) == -signal.SIGTERM
        assert claude_task.poll() is None
        assert other_runner.poll() is None
    finally:
        for process in (runner, claude_task, other_runner):
            process.kill()
            process.wait()


def test_apply_update_with_stop_chats_is_not_blocked_by_a_stopped_chat_whose_state_reads_unreadable_once(
    tmp_path: Path,
) -> None:
    """A workspace loaded enough to time out a state read lists the chat the gate just stopped as UNKNOWN.

    The stop succeeded, so that read says nothing about the chat running; the gate reads
    again rather than answering blocked with the name of a chat it stopped itself.
    """
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    stub_bin = _make_stub_bin(tmp_path)
    stop_log = tmp_path / "stopped.txt"
    agents = [
        {"name": "chat-1", "id": "agent-1", "type": "claude", "state": "RUNNING", "work_dir": str(repo)},
        {"name": "services", "id": "agent-2", "type": "main", "state": "WAITING", "work_dir": str(repo)},
    ]
    _write_stateful_mngr_uv_stub(stub_bin, agents, stop_log, ("UNKNOWN", "STOPPED"))

    run = _run_program(
        repo,
        backup_apply_update,
        ("--minds-version", "1.0.0", "--agent-id", "agent-x", "--stop-chats"),
        extra_path=stub_bin,
    )

    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert stop_log.read_text().split() == ["chat-1"]


def _write_mngr_uv_stub_listing_in_turn(stub_bin: Path, listings: list[list[dict[str, str]]]) -> None:
    """A `uv` whose successive `mngr list` calls answer ``listings`` in order; the last one holds."""
    uv_stub = stub_bin / "uv"
    list_counter = stub_bin / "lists.txt"
    uv_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"listings = {listings!r}\n"
        f"list_counter = {str(list_counter)!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:4] == ['run', '--no-sync', 'mngr', 'list']:\n"
        "    try:\n"
        "        lists = int(open(list_counter).read())\n"
        "    except OSError:\n"
        "        lists = 0\n"
        "    with open(list_counter, 'w') as handle:\n"
        "        handle.write(str(lists + 1))\n"
        "    agents = listings[min(lists, len(listings) - 1)]\n"
        "    print(json.dumps({'agents': agents, 'errors': []}))\n"
        "sys.exit(0)\n"
    )
    uv_stub.chmod(0o755)


def _chat_agent(repo: Path, state: str, name: str = "chat-1") -> dict[str, str]:
    agent_id = "agent-" + name.removeprefix("chat-")
    return {"name": name, "id": agent_id, "type": "claude", "state": state, "work_dir": str(repo)}


def _resolve_chat_gate_in_process(
    repo: Path, stub_bin: Path, monkeypatch: pytest.MonkeyPatch, *, is_stop_chats: bool
) -> tuple[BackupProgramStatus, dict[str, object], str]:
    """Run the gate's chat half from ``repo`` with ``stub_bin``'s `uv`, re-reading at the pace of a unit test."""
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", f"{stub_bin}:{os.environ['PATH']}")
    return resolve_chat_gate(is_stop_chats, reread_timeout_seconds=2.0, reread_interval_seconds=0.05)


def test_the_gate_is_blocked_by_an_unreadable_chat_once_a_later_read_finds_it_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(tmp_path)
    _write_mngr_uv_stub_listing_in_turn(stub_bin, [[_chat_agent(repo, "UNKNOWN")], [_chat_agent(repo, "RUNNING")]])

    verdict = _resolve_chat_gate_in_process(repo, stub_bin, monkeypatch, is_stop_chats=False)

    assert verdict == (BackupProgramStatus.BLOCKED, {"running_chats": ["chat-1"]}, "chat agents are running")


def test_the_gate_opens_once_an_unreadable_chat_reads_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(tmp_path)
    _write_mngr_uv_stub_listing_in_turn(stub_bin, [[_chat_agent(repo, "UNKNOWN")], [_chat_agent(repo, "STOPPED")]])

    verdict = _resolve_chat_gate_in_process(repo, stub_bin, monkeypatch, is_stop_chats=False)

    assert verdict == (BackupProgramStatus.OK, {}, "")


def test_the_gate_fails_closed_naming_a_chat_whose_state_stays_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state that never reads holds the gate shut, but as a read that failed, not as a chat to stop."""
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(
        tmp_path, agents_json=json.dumps({"agents": [_chat_agent(repo, "UNKNOWN")], "errors": []})
    )

    status, extra, detail = _resolve_chat_gate_in_process(repo, stub_bin, monkeypatch, is_stop_chats=False)

    assert status == BackupProgramStatus.FAILED
    assert extra == {
        "failure_reason": BackupProgramFailureReason.CHAT_STATE_UNREADABLE,
        "unreadable_chats": ["chat-1"],
    }
    assert "chat-1" in detail


def test_the_gate_names_only_the_running_chats_when_another_state_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_workspace_repo(tmp_path)
    agents = [_chat_agent(repo, "RUNNING"), _chat_agent(repo, "UNKNOWN", name="chat-2")]
    stub_bin = _make_stub_bin(tmp_path, agents_json=json.dumps({"agents": agents, "errors": []}))

    verdict = _resolve_chat_gate_in_process(repo, stub_bin, monkeypatch, is_stop_chats=False)

    assert verdict == (BackupProgramStatus.BLOCKED, {"running_chats": ["chat-1"]}, "chat agents are running")


def test_the_gate_is_blocked_by_a_chat_being_created_without_stopping_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop cannot end a create, so a chat being created holds the gate shut but is never stopped."""
    repo = _make_workspace_repo(tmp_path)
    stub_bin = _make_stub_bin(tmp_path)
    stop_log = tmp_path / "stopped.txt"
    _write_stateful_mngr_uv_stub(stub_bin, [_chat_agent(repo, "STARTING")], stop_log, ("STOPPED",))

    verdict = _resolve_chat_gate_in_process(repo, stub_bin, monkeypatch, is_stop_chats=True)

    assert verdict == (BackupProgramStatus.BLOCKED, {"running_chats": ["chat-1"]}, "chat agents are running")
    assert not stop_log.exists()


def test_gate_probe_detects_in_flight_backup_tick(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    _backup_events_log(host_dir).write_text(
        _backup_event_lines(("BACKUP_STARTED", "t1"), ("RESTIC_BACKUP_SUCCEEDED", "t1"), ("BACKUP_STARTED", "t2"))
    )
    stub_bin = _make_stub_bin(tmp_path)

    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is True


def test_gate_probe_treats_an_over_quota_skip_as_the_end_of_its_tick(tmp_path: Path) -> None:
    # An over-quota tick ends with BACKUP_SKIPPED_OVER_QUOTA and then runs
    # forget + prune (whose events are not terminal); the gate must read that
    # tick as finished, or restores and updates would wait out the whole gate
    # timeout exactly while a user is over quota.
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    _backup_events_log(host_dir).write_text(
        _backup_event_lines(
            ("BACKUP_STARTED", "t1"),
            ("BACKUP_SKIPPED_OVER_QUOTA", "t1"),
            ("FORGET_COMPLETED", "t1"),
            ("PRUNE_COMPLETED", "t1"),
        )
    )
    stub_bin = _make_stub_bin(tmp_path)

    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is False


def test_gate_probe_treats_an_abandoned_tick_as_finished(tmp_path: Path) -> None:
    # A restarted backup service records the tick it was killed in as
    # TICK_ABANDONED; nothing is running, so the gate must not wait for it.
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    _backup_events_log(host_dir).write_text(
        _backup_event_lines(
            ("BACKUP_STARTED", "t1"),
            ("TICK_ABANDONED", "t1"),
        )
    )
    stub_bin = _make_stub_bin(tmp_path)

    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is False


def test_gate_probe_ignores_a_stale_dead_tick_once_a_newer_tick_finished(tmp_path: Path) -> None:
    # A tick killed mid-flight (e.g. by a service restart) never writes its
    # completion event. Once a newer tick has started and finished, the dead
    # tick must not read as in flight -- ticks run serially, so only the most
    # recently started tick can be.
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    _backup_events_log(host_dir).write_text(
        _backup_event_lines(
            ("BACKUP_STARTED", "dead-tick"), ("BACKUP_STARTED", "t2"), ("RESTIC_BACKUP_SUCCEEDED", "t2")
        )
    )
    stub_bin = _make_stub_bin(tmp_path)

    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is False


_PEAK_RSS_MARKER: Final[str] = "PEAK_DESCENDANT_RSS_JSON:"
_PEAK_DESCENDANT_RSS_WRAPPER: Final[str] = (
    "import json, resource, subprocess, sys\n"
    "subprocess.run(['bash', '-c', sys.argv[1]], check=False)\n"
    "peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
    # ru_maxrss is in bytes on macOS and in kilobytes on Linux.
    "peak_bytes = peak if sys.platform == 'darwin' else peak * 1024\n"
    f"print({_PEAK_RSS_MARKER!r} + json.dumps({{'bytes': peak_bytes}}), flush=True)\n"
)


def test_gate_probe_reads_only_the_tail_of_a_huge_backup_events_log(tmp_path: Path) -> None:
    # Backup events embed restic's whole output, so the log reaches gigabytes on
    # an old workspace. A sparse gap stands in for that history; the probe must
    # answer from the events at the end without holding the file in memory.
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    history_bytes = 256 * 1024 * 1024
    with _backup_events_log(host_dir).open("wb") as fh:
        fh.seek(history_bytes)
        fh.write(
            (
                "\n"
                + _backup_event_lines(
                    ("BACKUP_STARTED", "t1"), ("RESTIC_BACKUP_SUCCEEDED", "t1"), ("BACKUP_STARTED", "t2")
                )
            ).encode()
        )
    stub_bin = _make_stub_bin(tmp_path)

    # A wrapper process owns the script's process tree, so its RUSAGE_CHILDREN
    # peak is the script's alone rather than any earlier child of this worker.
    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
        launcher=(sys.executable, "-c", _PEAK_DESCENDANT_RSS_WRAPPER),
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is True
    peak_rss = extract_marker_json(run["stdout"], _PEAK_RSS_MARKER)
    assert peak_rss is not None, run
    peak_rss_bytes = peak_rss["bytes"]
    assert isinstance(peak_rss_bytes, int)
    assert peak_rss_bytes < history_bytes // 4, peak_rss_bytes


def test_gate_probe_treats_a_tick_as_dead_when_the_backup_service_is_not_running(tmp_path: Path) -> None:
    # Self-healing: ticks are restic runs owned by the supervised host-backup
    # service, so a stopped service means no tick can be alive -- an orphaned
    # BACKUP_STARTED journal entry (e.g. from a tick a restore's `stop all`
    # killed) must not read as in flight, or a retry would wait 900s for a
    # tick that will never finish.
    repo = _make_workspace_repo(tmp_path)
    host_dir = tmp_path / "host"
    _backup_events_log(host_dir).write_text(_backup_event_lines(("BACKUP_STARTED", "orphan")))
    # The is_restart_ok=False supervisorctl stub reports the service STOPPED.
    stub_bin = _make_stub_bin(tmp_path, restart_ok=False)

    run = _run_program(
        repo,
        backup_gate_probe,
        ("--agent-id", "agent-x"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host_dir)},
    )

    payload = extract_marker_json(run["stdout"], GATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["backup_tick_in_flight"] is False


# Flaky for the reason noted above test_check_script_reports_matches_when_tag_equals_worktree.
@pytest.mark.flaky
def test_apply_update_commits_tag_content_and_restores_stash(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    # The target tag carries newer backup code on a side branch (outdated state).
    tag_newer_release_content(repo)
    # Uncommitted user work that must survive the update via the stash.
    (repo / "other.txt").write_text("user edit in progress\n")
    (repo / "untracked.txt").write_text("scratch\n")

    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["committed"] is True
    assert payload["stashed"] is True
    assert payload["stash_conflict"] is False
    # The backup code now matches the tag and is committed with the convention subject.
    assert (repo / "libs" / "host_backup" / "service.py").read_text() == "VERSION = 2\n"
    subject = run_git_for_backup_test(repo, "log", "-1", "--format=%s").strip()
    assert subject == "backup-update: minds-v2.0.0"
    # The user's uncommitted work came back.
    assert (repo / "other.txt").read_text() == "user edit in progress\n"
    assert (repo / "untracked.txt").read_text() == "scratch\n"


# Flaky for the reason noted above test_check_script_reports_matches_when_tag_equals_worktree.
@pytest.mark.flaky
def test_apply_update_converges_new_layout_code_to_the_tag(tmp_path: Path) -> None:
    # On a decluttered-template workspace the update must converge
    # system/libs/host_backup (a stale libs/host_backup checkout would fail or
    # touch nothing).
    repo = _make_workspace_repo(tmp_path, code_path="system/libs/host_backup")
    tag_newer_release_content(repo, code_path="system/libs/host_backup")

    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["committed"] is True
    assert (repo / "system" / "libs" / "host_backup" / "service.py").read_text() == "VERSION = 2\n"
    subject = run_git_for_backup_test(repo, "log", "-1", "--format=%s").strip()
    assert subject == "backup-update: minds-v2.0.0"


# Flaky for the reason noted above test_check_script_reports_matches_when_tag_equals_worktree.
@pytest.mark.flaky
def test_apply_update_converges_a_decluttered_workspace_onto_a_pre_declutter_tag(tmp_path: Path) -> None:
    # The update target (e.g. the shipped minimum tag) predates the declutter,
    # so its tree stores the code at libs/host_backup while the workspace runs
    # it from system/libs/host_backup. The converge must land the tag's content
    # at the workspace's path -- and afterwards the check must read "matches"
    # across the rename.
    repo = _make_workspace_repo(tmp_path, code_path="system/libs/host_backup")
    tag_cross_layout_release_content(
        repo, workspace_code_path="system/libs/host_backup", tag_code_path="libs/host_backup"
    )

    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["committed"] is True
    assert (repo / "system" / "libs" / "host_backup" / "service.py").read_text() == "VERSION = 2\n"
    assert not (repo / "libs" / "host_backup").exists()
    subject = run_git_for_backup_test(repo, "log", "-1", "--format=%s").strip()
    assert subject == "backup-update: minds-v2.0.0"

    recheck = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    recheck_payload = extract_marker_json(recheck["stdout"], CHECK_RESULT_MARKER)
    assert recheck_payload is not None, recheck
    assert recheck_payload["code_state"] == "matches"


def test_apply_update_converges_a_pre_declutter_workspace_onto_a_decluttered_tag(tmp_path: Path) -> None:
    # The production-critical reverse direction: an old-layout workspace
    # updating to a release cut after the declutter must receive the tag's
    # system/libs/host_backup content at its own libs/host_backup.
    repo = _make_workspace_repo(tmp_path)
    tag_cross_layout_release_content(
        repo, workspace_code_path="libs/host_backup", tag_code_path="system/libs/host_backup"
    )

    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["committed"] is True
    assert (repo / "libs" / "host_backup" / "service.py").read_text() == "VERSION = 2\n"
    assert not (repo / "system" / "libs" / "host_backup").exists()
    subject = run_git_for_backup_test(repo, "log", "-1", "--format=%s").strip()
    assert subject == "backup-update: minds-v2.0.0"

    recheck = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    recheck_payload = extract_marker_json(recheck["stdout"], CHECK_RESULT_MARKER)
    assert recheck_payload is not None, recheck
    assert recheck_payload["code_state"] == "matches"


def test_apply_update_removes_files_deleted_in_the_target_tag(tmp_path: Path) -> None:
    # A plain `git checkout <tag> -- <path>` never deletes files the tag
    # removed; the update must still converge to exactly the tag's content.
    repo = _make_workspace_repo(tmp_path)
    (repo / "libs" / "host_backup" / "stale.py").write_text("OBSOLETE = True\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "module the next release removes")
    tag_newer_release_content(repo, removed_file="libs/host_backup/stale.py")

    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["committed"] is True
    assert not (repo / "libs" / "host_backup" / "stale.py").exists()
    assert (repo / "libs" / "host_backup" / "service.py").read_text() == "VERSION = 2\n"
    # The content now matches the tag exactly, so a re-check reads clean.
    diffed = subprocess.run(
        ["git", "diff", "--quiet", "minds-v2.0.0", "--", "libs/host_backup"],
        cwd=repo,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert diffed.returncode == 0


def test_apply_update_is_blocked_by_running_chats_without_stop_flag(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    stub_bin = _make_stub_bin(tmp_path, agents_json=_running_chat_agents_json(repo))
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "1.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "blocked"
    assert payload["running_chats"] == ["chat-1"]


# Runs the apply-update script twice (apply, then re-check) over a real git
# repo, which exceeds the 10s default under a loaded parallel run. Same 120s
# budget the restore-script tests below already take for the same reason.
@pytest.mark.timeout(120)
def test_apply_update_rolls_back_when_service_restart_fails(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    tag_newer_release_content(repo)
    pre_content = (repo / "libs" / "host_backup" / "service.py").read_text()

    stub_bin = _make_stub_bin(tmp_path, restart_ok=False)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "2.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed"
    assert payload["rolled_back"] is True
    # The restore restart also fails here (the stub always fails restarts), and
    # that must be visible in the detail rather than silently swallowed.
    detail = payload["detail"]
    assert isinstance(detail, str)
    assert "restoring the service failed" in detail
    # The revert restored the pre-update content, keeping both commits in history.
    assert (repo / "libs" / "host_backup" / "service.py").read_text() == pre_content
    subjects = run_git_for_backup_test(repo, "log", "--format=%s").splitlines()
    assert subjects[0].startswith('Revert "backup-update: minds-v2.0.0"')
    assert subjects[1] == "backup-update: minds-v2.0.0"
    # The reverted update must not read as the installed version: the check
    # skips the reverted `backup-update:` subject and (here) falls back to an
    # empty identity, since the tag is not an ancestor of HEAD.
    check_run = _run_program(repo, backup_check, ("--minimum-tag", "minds-v2.0.0"), extra_path=stub_bin)
    check_payload = extract_marker_json(check_run["stdout"], CHECK_RESULT_MARKER)
    assert check_payload is not None, check_run
    assert check_payload["installed_version"] == ""


def test_apply_update_skips_commit_when_content_already_matches(tmp_path: Path) -> None:
    repo = _make_workspace_repo(tmp_path)
    run_git_for_backup_test(repo, "tag", "minds-v1.0.0")
    stub_bin = _make_stub_bin(tmp_path)
    run = _run_program(
        repo, backup_apply_update, ("--minds-version", "1.0.0", "--agent-id", "agent-x"), extra_path=stub_bin
    )
    payload = extract_marker_json(run["stdout"], UPDATE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok"
    assert payload["committed"] is False
    assert run_git_for_backup_test(repo, "log", "-1", "--format=%s").strip() == "initial"


_RESTIC_TEST_PASSWORD = "restore-test-password"


def _restic_for_test(restic_repo: Path, *args: str) -> str:
    """Run real restic against the test repo; return stdout."""
    env = dict(os.environ)
    env.update({"RESTIC_REPOSITORY": str(restic_repo), "RESTIC_PASSWORD": _RESTIC_TEST_PASSWORD})
    result = subprocess.run(
        [_get_restic_binary(), *args], capture_output=True, text=True, check=True, timeout=120, env=env
    )
    return result.stdout


def _make_restore_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A host dir shaped like /mngr (code repo + restic.env) and an initialized local restic repo.

    Returns (host_dir, code_dir, restic_repo). ``resolve()``d paths so the
    snapshot's recorded absolute path matches what the script computes via
    realpath (macOS tmp dirs live behind a /var -> /private/var symlink).
    """
    host = (tmp_path / "host").resolve()
    code = host / "code"
    code.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(code)], check=True, capture_output=True, timeout=60)
    backup_dir = code / "libs" / "host_backup"
    backup_dir.mkdir(parents=True)
    (backup_dir / "service.py").write_text("VERSION = 1\n")
    (code / "file.txt").write_text("version 1\n")
    restic_repo = (tmp_path / "restic-repo").resolve()
    env_path = code / "data" / ".secrets" / "restic.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(f"RESTIC_REPOSITORY={restic_repo}\nRESTIC_PASSWORD={_RESTIC_TEST_PASSWORD}\n")
    run_git_for_backup_test(code, "add", "-A")
    run_git_for_backup_test(code, "commit", "-q", "-m", "initial")
    _restic_for_test(restic_repo, "init")
    return host, code, restic_repo


def _stub_bin_with_restic(
    tmp_path: Path,
    *,
    agents_json: str = '{"agents": [], "errors": []}',
    restart_ok: bool = True,
    sync_ok: bool = True,
    list_ok: bool = True,
    supervisorctl_call_log: Path | None = None,
    supervisorctl_status_lines: tuple[str, ...] | None = None,
    supervisorctl_status_lines_after_restart: tuple[str, ...] | None = None,
    reread_ok: bool = True,
    manual_programs: tuple[str, ...] = (),
    restic_script: str | None = None,
) -> Path:
    """The usual uv/supervisorctl stub dir, plus a restic on PATH.

    By default the real restic is symlinked in; ``restic_script`` swaps it for
    a wrapper script (which typically ``exec``s the real binary after
    injecting a failure or recording a call), for exercising a chosen failure
    point in the restore script.
    """
    stub_bin = _make_stub_bin(
        tmp_path,
        agents_json=agents_json,
        restart_ok=restart_ok,
        sync_ok=sync_ok,
        list_ok=list_ok,
        supervisorctl_call_log=supervisorctl_call_log,
        supervisorctl_status_lines=supervisorctl_status_lines,
        supervisorctl_status_lines_after_restart=supervisorctl_status_lines_after_restart,
        reread_ok=reread_ok,
        manual_programs=manual_programs,
    )
    restic_path = shutil.which(_get_restic_binary())
    assert restic_path is not None, "restic binary not found; run `pnpm build` in apps/minds/"
    restic_entry = stub_bin / "restic"
    if restic_entry.exists() or restic_entry.is_symlink():
        restic_entry.unlink()
    if restic_script is None:
        os.symlink(restic_path, restic_entry)
    else:
        restic_entry.write_text(restic_script)
        restic_entry.chmod(0o755)
    return stub_bin


def _real_restic_path() -> str:
    restic_path = shutil.which(_get_restic_binary())
    assert restic_path is not None
    return restic_path


def _snapshot_entries(restic_repo: Path) -> list[dict]:
    entries = json.loads(_restic_for_test(restic_repo, "snapshots", "--json"))
    assert isinstance(entries, list)
    return entries


def _restore_args(
    restic_repo: Path, snapshot_id: str, *, subpath: str | None = None, extra: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """Build the restore script's argv, standing in for what Imbue Studio resolves and passes.

    In production the snapshot's subpath (the directory inside the snapshot
    that corresponds to the host dir) and time come from Imbue Studio's own view of
    the repository (``backup_update._resolve_restore_snapshot``); the script
    only consumes them, so these tests read them straight from restic. The
    default subpath is the snapshot's recorded root (the plain-docker shape);
    volume-level snapshots pass the nested ``<root>/host_dir`` explicitly.
    """
    entry = next(item for item in _snapshot_entries(restic_repo) if item["id"] == snapshot_id)
    return (
        "--agent-id",
        "agent-x",
        "--snapshot-id",
        snapshot_id,
        "--snapshot-subpath",
        subpath if subpath is not None else entry["paths"][0],
        "--source-time",
        entry["time"],
    ) + extra


def _kept_env_paths(code: Path) -> list[Path]:
    """Every copy of restic.env kept aside in the workspace, the pending one left out."""
    return sorted(
        path for path in (code / "data" / ".secrets").glob("restic.env.*") if path.name != "restic.env.pending"
    )


def _supervisorctl_calls(call_log: Path) -> list[str]:
    if not call_log.exists():
        return []
    return [line.strip() for line in call_log.read_text().splitlines() if line.strip()]


@pytest.mark.timeout(120)
def test_restore_script_rewinds_host_dir_in_place_and_takes_a_safety_snapshot(tmp_path: Path) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    source_entry = _snapshot_entries(restic_repo)[0]
    snapshot_id = source_entry["id"]
    source_time = source_entry["time"]

    # Work done after the snapshot: a changed file, a new file, and a changed
    # restic.env (the current env must survive the restore; the files must not).
    (code / "file.txt").write_text("version 2\n")
    (code / "extra.txt").write_text("added after the snapshot\n")
    env_path = code / "data" / ".secrets" / "restic.env"
    current_env = env_path.read_text() + "# current credentials marker\n"
    env_path.write_text(current_env)

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["safety_snapshot_taken"] is True
    assert payload["restored"] is True
    assert payload["restic_downloaded"] is False

    # The host dir is back at the snapshot's content...
    assert (code / "file.txt").read_text() == "version 1\n"
    assert not (code / "extra.txt").exists()
    # ...except the restic.env, which keeps the *current* credentials.
    assert env_path.read_text() == current_env
    # The script streamed a live accounting of its phases on stdout.
    assert "Backing up the current state (safety snapshot)..." in run["stdout"]
    assert "Restoring the selected backup into place..." in run["stdout"]
    # A pre-restore safety snapshot of the pre-restore state exists (it
    # carries the changed content, so this restore is itself undoable).
    entries = _snapshot_entries(restic_repo)
    safety = [entry for entry in entries if "pre-restore" in (entry.get("tags") or [])]
    assert len(safety) == 1
    # A `restored` snapshot of the restored state was appended, tagged with
    # the source snapshot's time so the UI can label it "Restored from ...".
    assert payload["restored_snapshot_taken"] is True
    restored = [entry for entry in entries if "restored" in (entry.get("tags") or [])]
    assert len(restored) == 1
    assert ("restored-from:" + source_time) in (restored[0].get("tags") or [])
    # It sits on top of the timeline: newer than the pre-restore safety backup.
    assert restored[0]["time"] > safety[0]["time"]


@pytest.mark.timeout(120)
def test_restore_script_clears_a_backup_setup_the_snapshot_caught_unfinished(tmp_path: Path) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    # The snapshot was taken in the middle of a change of destination: the workspace's own setup had been
    # asked for another repository, and held the storage offered for it.
    setup_state_path = code / "data" / ".state" / "backup_setup" / "state.json"
    setup_state_path.parent.mkdir(parents=True)
    setup_state_path.write_text('{"destination": "OWN_STORAGE", "state": "INITIALIZING"}\n')
    pending_env_path = code / "data" / ".secrets" / "restic.env.pending"
    pending_env_path.write_text("RESTIC_REPOSITORY=s3:https://s3.example/elsewhere\n")
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    # Since then that setup finished or was dropped: the workspace holds neither file now.
    setup_state_path.unlink()
    pending_env_path.unlink()
    env_path = code / "data" / ".secrets" / "restic.env"
    current_env = env_path.read_text()

    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=_stub_bin_with_restic(tmp_path),
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )

    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    # The restore brought both files back with the rest of the snapshot, and dropped them: the workspace
    # must not take that change of destination up again.
    assert not setup_state_path.exists()
    assert not pending_env_path.exists()
    assert env_path.read_text() == current_env
    # Storage offered without a password opens nothing, so none of it is kept.
    assert _kept_env_paths(code) == []


@pytest.mark.timeout(120)
def test_restore_script_keeps_aside_the_password_of_a_backup_setup_the_snapshot_caught_unfinished(
    tmp_path: Path,
) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    # The snapshot was taken after the workspace's own setup made the password of the repository it had been
    # asked for, and before it installed it: the repository may be initialised with that password already.
    setup_state_path = code / "data" / ".state" / "backup_setup" / "state.json"
    setup_state_path.parent.mkdir(parents=True)
    setup_state_path.write_text('{"destination": "OWN_STORAGE", "state": "INITIALIZING"}\n')
    secrets_dir = code / "data" / ".secrets"
    pending_env_path = secrets_dir / "restic.env.pending"
    pending_env_text = (
        "# backup-setup request 7d0f\n"
        "RESTIC_REPOSITORY=s3:https://s3.example/elsewhere\n"
        "RESTIC_PASSWORD=made-by-the-workspace\n"
    )
    pending_env_path.write_text(pending_env_text)
    pending_env_path.chmod(0o644)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    setup_state_path.unlink()
    pending_env_path.unlink()

    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=_stub_bin_with_restic(tmp_path),
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )

    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert not setup_state_path.exists()
    assert not pending_env_path.exists()
    # The one kept copy carries the name the workspace's setup reads its kept copies by.
    (kept_env_path,) = _kept_env_paths(code)
    assert re.fullmatch(r"restic\.env\.\d{8}T\d{6}Z", kept_env_path.name)
    assert kept_env_path.read_text() == pending_env_text
    assert kept_env_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.timeout(120)
def test_restore_script_keeps_aside_the_password_of_a_backup_setup_the_workspace_has_not_finished(
    tmp_path: Path,
) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    # Since the snapshot the workspace was asked for another repository, made its password, and failed before
    # it installed it: the repository may be initialised with that password already.
    setup_state_path = code / "data" / ".state" / "backup_setup" / "state.json"
    setup_state_path.parent.mkdir(parents=True)
    setup_state_path.write_text('{"destination": "OWN_STORAGE", "state": "FAILED"}\n')
    pending_env_path = code / "data" / ".secrets" / "restic.env.pending"
    pending_env_text = (
        "RESTIC_REPOSITORY=s3:https://s3.example/asked-since-the-snapshot\nRESTIC_PASSWORD=made-since-the-snapshot\n"
    )
    pending_env_path.write_text(pending_env_text)
    pending_env_path.chmod(0o644)

    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=_stub_bin_with_restic(tmp_path),
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )

    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    # The snapshot has neither file, and the restore deletes what the snapshot lacks.
    assert not setup_state_path.exists()
    assert not pending_env_path.exists()
    (kept_env_path,) = _kept_env_paths(code)
    assert re.fullmatch(r"restic\.env\.\d{8}T\d{6}Z", kept_env_path.name)
    assert kept_env_path.read_text() == pending_env_text
    assert kept_env_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.timeout(120)
def test_restore_script_keeps_the_credentials_the_workspace_kept_aside_since_the_snapshot(tmp_path: Path) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    secrets_dir = code / "data" / ".secrets"
    kept_before_the_snapshot = secrets_dir / "restic.env.20250101T000000Z"
    kept_before_the_snapshot.write_text("RESTIC_REPOSITORY=rest:https://store.example/first\nRESTIC_PASSWORD=first\n")
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    # Since the snapshot the workspace changed destination twice within one second, keeping each env it replaced.
    kept_since_the_snapshot = {
        secrets_dir / "restic.env.20260101T000000Z": "RESTIC_REPOSITORY=s3:https://s3.example/second\n"
        "RESTIC_PASSWORD=second\n",
        secrets_dir / "restic.env.20260101T000000Z-1": "RESTIC_REPOSITORY=s3:https://s3.example/third\n"
        "RESTIC_PASSWORD=third\n",
    }
    for kept_path, kept_text in kept_since_the_snapshot.items():
        kept_path.write_text(kept_text)
        kept_path.chmod(0o600)
    (secrets_dir / "notes.txt").write_text("not a kept env\n")

    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=_stub_bin_with_restic(tmp_path),
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )

    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    # The snapshot lacks the two newer copies, and the restore deletes what the snapshot lacks.
    assert not (secrets_dir / "notes.txt").exists()
    for kept_path, kept_text in kept_since_the_snapshot.items():
        assert kept_path.read_text() == kept_text
        assert kept_path.stat().st_mode & 0o777 == 0o600
    assert kept_before_the_snapshot.read_text().endswith("RESTIC_PASSWORD=first\n")


@pytest.mark.timeout(120)
def test_restore_script_keeps_the_authorized_keys_no_snapshot_carries(tmp_path: Path) -> None:
    # Backups exclude authorized_keys, and on remote workspaces root's home is
    # the backup root, so its sshd reads the laptop's key from exactly here.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    (host / ".ssh").mkdir()
    (host / ".ssh" / "known_hosts").write_text("example.com ssh-ed25519 AAAA\n")
    restic_backup_a_file(str(restic_repo), _RESTIC_TEST_PASSWORD, host, is_tree_at_snapshot_root=True)
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]

    authorized_keys = host / ".ssh" / "authorized_keys"
    authorized_keys.write_text("ssh-ed25519 AAAA laptop-key\n")
    (code / "extra.txt").write_text("added after the snapshot\n")

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, subpath="/"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert authorized_keys.read_text() == "ssh-ed25519 AAAA laptop-key\n"
    assert not (code / "extra.txt").exists()


@pytest.mark.timeout(120)
def test_restore_script_restores_the_nested_host_dir_of_a_volume_level_snapshot(tmp_path: Path) -> None:
    # On btrfs providers the hourly backup snapshots the whole unified host
    # volume: the snapshot root carries volume-level `agents/` +
    # `host_state.json` next to a `host_dir/` child that holds the actual
    # workspace. Imbue Studio resolves the nested subpath and passes it in; the
    # restore must land that subtree at the host dir root, without the
    # volume-level entries.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    volume = (tmp_path / "volume").resolve()
    volume.mkdir()
    shutil.copytree(host, volume / "host_dir")
    (volume / "host_dir" / "code" / "file.txt").write_text("volume snapshot content\n")
    (volume / "agents").mkdir()
    (volume / "host_state.json").write_text("{}\n")
    _restic_for_test(restic_repo, "backup", str(volume))
    entry = _snapshot_entries(restic_repo)[0]

    (code / "file.txt").write_text("current content\n")
    env_path = code / "data" / ".secrets" / "restic.env"
    current_env = env_path.read_text()

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, entry["id"], subpath=entry["paths"][0] + "/host_dir"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["restored"] is True
    # The nested host_dir's content landed at the host dir root...
    assert (code / "file.txt").read_text() == "volume snapshot content\n"
    assert env_path.read_text() == current_env
    # ...and the volume-level entries were not restored.
    assert not (host / "host_state.json").exists()
    assert not (host / "host_dir").exists()


@pytest.mark.timeout(120)
def test_restore_script_restores_a_snapshot_stored_at_the_tree_root(tmp_path: Path) -> None:
    # host_backup backs up `.` from inside the backup root, so the snapshot
    # holds the host dir's tree at its root and Imbue Studio passes `/` as the subpath.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    restic_backup_a_file(str(restic_repo), _RESTIC_TEST_PASSWORD, host, is_tree_at_snapshot_root=True)
    entry = _snapshot_entries(restic_repo)[0]

    (code / "file.txt").write_text("changed after the snapshot\n")
    (code / "extra.txt").write_text("added after the snapshot\n")

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, entry["id"], subpath="/"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["restored"] is True
    assert (code / "file.txt").read_text() == "version 1\n"
    assert not (code / "extra.txt").exists()


@pytest.mark.timeout(120)
def test_restore_script_reports_failure_when_the_restored_tree_lacks_a_checkout(tmp_path: Path) -> None:
    # Imbue Studio validates the subpath before dispatch, so this is a backstop: a
    # restore that leaves no workspace/ (or legacy code/) checkout must report
    # failure (and restart the services) rather than declare success over a
    # wrecked workspace.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    junk = (tmp_path / "junk").resolve()
    junk.mkdir()
    (junk / "unrelated.txt").write_text("not a machine\n")
    _restic_for_test(restic_repo, "backup", str(junk))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed"
    detail = payload["detail"]
    assert isinstance(detail, str)
    assert "no workspace/ or code/ checkout" in detail
    assert payload["services_restarted"] is True


@pytest.mark.timeout(120)
def test_restore_script_is_blocked_by_running_chats_and_mutates_nothing(tmp_path: Path) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")

    stub_bin = _stub_bin_with_restic(tmp_path, agents_json=_running_chat_agents_json(code))
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "blocked"
    assert payload["running_chats"] == ["chat-1"]
    assert (code / "file.txt").read_text() == "version 2\n"
    # No safety snapshot was taken either -- the gate fires before any mutation.
    assert len(_snapshot_entries(restic_repo)) == 1


@pytest.mark.timeout(120)
def test_restore_script_skips_the_chat_gate_only_when_forced(tmp_path: Path) -> None:
    # A workspace broken by an earlier failed restore may no longer answer
    # `uv run --no-sync mngr list`. That fails the gate (and the restore) -- unless the
    # user explicitly forced the restore, which skips only the chat half.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    stub_bin = _stub_bin_with_restic(tmp_path, list_ok=False)

    blocked_run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    blocked_payload = extract_marker_json(blocked_run["stdout"], RESTORE_RESULT_MARKER)
    assert blocked_payload is not None, blocked_run
    assert blocked_payload["status"] == "failed"
    assert "cannot determine running chats" in str(blocked_payload["detail"])
    assert blocked_payload["failure_reason"] == "CHAT_GATE_UNDETERMINED"
    assert (code / "file.txt").read_text() == "version 2\n"

    forced_run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--skip-chat-gate",)),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    forced_payload = extract_marker_json(forced_run["stdout"], RESTORE_RESULT_MARKER)
    assert forced_payload is not None, forced_run
    assert forced_payload["status"] == "ok", forced_payload
    assert (code / "file.txt").read_text() == "version 1\n"


@pytest.mark.timeout(120)
def test_restore_script_skips_the_safety_snapshot_only_when_asked(tmp_path: Path) -> None:
    # "Restore without backing up first": the user explicitly accepted no
    # safety net after the safety snapshot failed, so the re-dispatch skips
    # it entirely instead of burning minutes re-failing.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--skip-safety-snapshot",)),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["safety_snapshot_taken"] is False
    assert payload["safety_snapshot_skipped"] is True
    assert (code / "file.txt").read_text() == "version 1\n"
    # No pre-restore snapshot was appended; only the source snapshot and the
    # post-restore `restored` snapshot exist.
    entries = _snapshot_entries(restic_repo)
    assert [entry for entry in entries if "pre-restore" in (entry.get("tags") or [])] == []


def _restore_and_list_its_snapshots(
    tmp_path: Path, host: Path, code: Path, restic_repo: Path, snapshot_id: str
) -> tuple[str, str]:
    """Run a successful restore of `snapshot_id`; return `restic ls` of its safety and restored-state snapshots."""
    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    entries = _snapshot_entries(restic_repo)
    listings = []
    for tag in ("pre-restore", "restored"):
        tagged = [entry for entry in entries if tag in (entry.get("tags") or [])]
        assert len(tagged) == 1, (tag, entries)
        listings.append(_restic_for_test(restic_repo, "ls", tagged[0]["id"]))
    safety_listing, restored_listing = listings
    return safety_listing, restored_listing


@pytest.mark.timeout(120)
@pytest.mark.parametrize("backup_toml_relpath", ["data/system/backup.toml", "runtime/backup.toml"])
def test_restore_script_honors_the_current_backup_toml_excludes(tmp_path: Path, backup_toml_relpath: str) -> None:
    # The safety snapshot must look like the user's hourly snapshots: when
    # backup.toml customizes excludes, those excludes (not the defaults)
    # shape the safety snapshot -- otherwise a user who excluded a huge data
    # dir would get a surprise multi-GB pre-restore backup. The file lives at
    # data/system/backup.toml on decluttered workspaces and runtime/backup.toml
    # on pre-declutter ones; both locations must be honored.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    backup_toml = code / backup_toml_relpath
    backup_toml.parent.mkdir(parents=True, exist_ok=True)
    backup_toml.write_text('excludes = ["**/excluded-dir"]\n')
    excluded = code / "excluded-dir"
    excluded.mkdir()
    (excluded / "huge.txt").write_text("user excluded this from backups\n")
    (code / "file.txt").write_text("version 2\n")

    listing, _ = _restore_and_list_its_snapshots(tmp_path, host, code, restic_repo, snapshot_id)
    assert "excluded-dir" not in listing
    assert "file.txt" in listing


@pytest.mark.timeout(120)
def test_restore_script_snapshots_skip_extra_excludes_and_marked_caches(tmp_path: Path) -> None:
    # The source snapshot holds the excluded and marked trees, so the restore
    # brings them back for the restored-state snapshot to skip too.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    backup_toml = code / "data" / "system" / "backup.toml"
    backup_toml.parent.mkdir(parents=True, exist_ok=True)
    backup_toml.write_text('extra_excludes = ["**/extra-excluded"]\n')
    for relpath in ("extra-excluded/big.bin", ".venv/lib.py", "marked-cache/tree/main.py"):
        (code / relpath).parent.mkdir(parents=True, exist_ok=True)
        (code / relpath).write_text(relpath)
    (code / "marked-cache" / ".nobackup").touch()
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")

    for listing in _restore_and_list_its_snapshots(tmp_path, host, code, restic_repo, snapshot_id):
        assert "extra-excluded" not in listing
        assert ".venv" not in listing
        assert "marked-cache/.nobackup" in listing
        assert "marked-cache/tree" not in listing
        assert "file.txt" in listing


@pytest.mark.timeout(120)
def test_restore_script_clears_a_stale_repository_lock_and_retries(tmp_path: Path) -> None:
    # A tick killed by this restore's own `stop all` leaves a lock owned by a
    # dead process. The script must clear it (`restic unlock`) and retry once
    # rather than failing the whole restore on the first lock error.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    lock_state = tmp_path / "lock-injected"
    unlock_calls = tmp_path / "unlock-calls.log"
    restic_wrapper = (
        "#!/bin/bash\n"
        f'if [ "$1" = "backup" ] && [ ! -f "{lock_state}" ]; then\n'
        f'  touch "{lock_state}"\n'
        '  echo "Fatal: unable to create lock in backend: repository is already locked" >&2\n'
        "  exit 11\n"
        "fi\n"
        f'if [ "$1" = "unlock" ]; then echo unlock >> "{unlock_calls}"; fi\n'
        f'exec "{_real_restic_path()}" "$@"\n'
    )

    stub_bin = _stub_bin_with_restic(tmp_path, restic_script=restic_wrapper)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["safety_snapshot_taken"] is True
    assert "unlock" in _supervisorctl_calls(unlock_calls)
    assert (code / "file.txt").read_text() == "version 1\n"


@pytest.mark.timeout(120)
def test_restore_script_names_a_failed_safety_snapshot_as_its_failure_reason(tmp_path: Path) -> None:
    # The desktop words this failure from the reason (and offers "Restore
    # without backing up first"), so the program has to name it; nothing in
    # the workspace may change once the safety net is missing.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    failing_backup = (
        "#!/bin/bash\n"
        'if [ "$1" = "backup" ]; then echo "Fatal: unable to save snapshot: disk full" >&2; exit 1; fi\n'
        f'exec "{_real_restic_path()}" "$@"\n'
    )

    stub_bin = _stub_bin_with_restic(tmp_path, restic_script=failing_backup)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed", payload
    assert payload["failure_reason"] == "SAFETY_SNAPSHOT_FAILED"
    assert "disk full" in str(payload["detail"])
    assert (code / "file.txt").read_text() == "version 2\n"


@pytest.mark.timeout(120)
def test_restore_script_restores_from_a_previous_destination_without_writing_to_it(tmp_path: Path) -> None:
    # A restore from "previous storage": the snapshot lives in a repository
    # whose credentials are read-only (a frozen legacy bucket refuses even the
    # lock write), so the restore step reads it from --source-env-path without
    # a lock, while the safety and restored-state snapshots go to the current
    # repository in restic.env.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    previous_repo = (tmp_path / "previous-repo").resolve()
    _restic_for_test(previous_repo, "init")
    _restic_for_test(previous_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(previous_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    source_env = code / "data" / ".secrets" / "restic.previous.env"
    source_env.write_text(f"RESTIC_REPOSITORY={previous_repo}\nRESTIC_PASSWORD={_RESTIC_TEST_PASSWORD}\n")
    restic_wrapper = (
        "#!/bin/bash\n"
        'if [ "$1" = "restore" ]; then\n'
        '  echo "Fatal: unable to create lock in backend: AccessDenied: Access Denied" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'exec "{_real_restic_path()}" "$@"\n'
    )

    stub_bin = _stub_bin_with_restic(tmp_path, restic_script=restic_wrapper)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(previous_repo, snapshot_id, extra=("--source-env-path", "data/.secrets/restic.previous.env")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["safety_snapshot_taken"] is True
    assert payload["restored_snapshot_taken"] is True
    assert (code / "file.txt").read_text() == "version 1\n"
    assert not source_env.exists()
    # Nothing was written to the previous destination; both bookkeeping
    # snapshots landed in the current one.
    assert len(_snapshot_entries(previous_repo)) == 1
    current_tags = {tag for entry in _snapshot_entries(restic_repo) for tag in (entry.get("tags") or [])}
    assert {"pre-restore", "restored"} <= current_tags


@pytest.mark.timeout(120)
def test_restore_script_uses_a_preseeded_fallback_restic_when_path_restic_is_too_old(tmp_path: Path) -> None:
    # A workspace whose PATH restic predates `restore --delete` (bookworm apt
    # ships 0.14) must not use it; with the pinned build already installed at
    # the host-dir fallback location, the script uses that without any
    # download.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    old_restic = (
        '#!/bin/bash\nif [ "$1" = "version" ]; then echo "restic 0.14.0 compiled with go1.19"; exit 0; fi\nexit 1\n'
    )
    fallback_dir = host / ".minds-restic"
    fallback_dir.mkdir()
    os.symlink(_real_restic_path(), fallback_dir / "restic")

    stub_bin = _stub_bin_with_restic(tmp_path, restic_script=old_restic)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["restic_downloaded"] is False
    assert (code / "file.txt").read_text() == "version 1\n"
    # The snapshot predates the fallback, yet the restore keeps it, so the
    # restored-state snapshot can still run it.
    assert (fallback_dir / "restic").exists()
    assert payload["restored_snapshot_taken"] is True


# Stopping the workspace's services is a side effect that creates a cleanup
# obligation: every exit path afterwards must bring them back. These tests
# force a failure at chosen points (a restic subcommand, uv sync) and assert
# the obligation is discharged. The supervisorctl stub records its
# invocations, so lifecycle ordering is asserted rather than assumed.


@pytest.mark.timeout(120)
def test_restore_script_stops_all_services_before_the_restore_and_restarts_them_after(tmp_path: Path) -> None:
    # The destructive restore must run writer-free: every supervisord service
    # (not just host-backup) runs from and writes into the host dir, so the
    # script quiesces them all and brings them back at the end with a reload
    # of the restored config, checked by a reread first.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    call_log = tmp_path / "supervisorctl-calls.log"

    stub_bin = _stub_bin_with_restic(tmp_path, supervisorctl_call_log=call_log)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["services_restarted"] is True
    assert payload["services_resumed_by"] == "reload"
    assert "supervisord_config_error" not in payload
    calls = _supervisorctl_calls(call_log)
    assert "stop all" in calls
    assert calls.index("stop all") < calls.index("reread") < calls.index("reload")
    assert "restart all" not in calls
    # The whole workspace is quiesced, not just the backup service.
    assert "stop host-backup" not in calls


@pytest.mark.flaky
@pytest.mark.timeout(120)
def test_restore_script_resumes_services_when_the_restic_restore_fails(tmp_path: Path) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    call_log = tmp_path / "supervisorctl-calls.log"
    failing_restore = (
        "#!/bin/bash\n"
        'if [ "$1" = "restore" ]; then echo "injected restic failure" >&2; exit 1; fi\n'
        f'exec "{_real_restic_path()}" "$@"\n'
    )

    stub_bin = _stub_bin_with_restic(tmp_path, supervisorctl_call_log=call_log, restic_script=failing_restore)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed"
    detail = payload["detail"]
    assert isinstance(detail, str)
    assert "in-place restore failed" in detail
    assert "running the restore again" in detail
    assert payload["safety_snapshot_taken"] is True
    assert payload["restored"] is False
    # The services came back even though the restore failed.
    assert payload["services_restarted"] is True
    calls = _supervisorctl_calls(call_log)
    assert calls.index("stop all") < calls.index("reload")
    # Nothing was mutated: the injected failure fired before restic wrote.
    assert (code / "file.txt").read_text() == "version 2\n"


@pytest.mark.timeout(120)
def test_restore_script_keeps_the_current_backup_state_when_the_restore_fails_after_rewriting_the_tree(
    tmp_path: Path,
) -> None:
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    env_path = code / "data" / ".secrets" / "restic.env"
    current_env = env_path.read_text()
    # The snapshot was taken while the workspace backed up elsewhere and was in the middle of a change of
    # destination. Its repository is this same one, so the restore step can read it with either file.
    setup_state_path = code / "data" / ".state" / "backup_setup" / "state.json"
    setup_state_path.parent.mkdir(parents=True)
    setup_state_path.write_text('{"destination": "OWN_STORAGE", "state": "INITIALIZING"}\n')
    pending_env_path = code / "data" / ".secrets" / "restic.env.pending"
    pending_env_path.write_text("RESTIC_REPOSITORY=s3:https://s3.example/elsewhere\n")
    env_path.write_text(current_env + "SNAPSHOT_ONLY_VARIABLE=1\n")
    env_path.chmod(0o644)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    setup_state_path.unlink()
    pending_env_path.unlink()
    env_path.write_text(current_env)
    call_log = tmp_path / "supervisorctl-calls.log"
    # The restore step rewrites the tree and then reports a failure, as one that failed part of the way does.
    restore_that_fails_late = (
        "#!/bin/bash\n"
        f'if [ "$1" = "restore" ]; then "{_real_restic_path()}" "$@"; echo "injected late failure" >&2; exit 1; fi\n'
        f'exec "{_real_restic_path()}" "$@"\n'
    )

    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=_stub_bin_with_restic(
            tmp_path, supervisorctl_call_log=call_log, restic_script=restore_that_fails_late
        ),
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )

    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed", payload
    assert payload["services_restarted"] is True
    # The services come back on the credentials the workspace had, and on no setup the snapshot held.
    assert env_path.read_text() == current_env
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert not setup_state_path.exists()
    assert not pending_env_path.exists()


@pytest.mark.timeout(120)
def test_restore_script_resumes_services_when_uv_sync_fails_after_the_restore(tmp_path: Path) -> None:
    # A post-restore failure: the workspace content was already replaced, so
    # the report must say so (restored=True) and the services must still be
    # brought back for the user to retry from a live workspace.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    (code / "file.txt").write_text("version 2\n")
    call_log = tmp_path / "supervisorctl-calls.log"

    stub_bin = _stub_bin_with_restic(tmp_path, sync_ok=False, supervisorctl_call_log=call_log)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed"
    detail = payload["detail"]
    assert isinstance(detail, str)
    assert "uv sync failed" in detail
    assert payload["restored"] is True
    assert payload["services_restarted"] is True
    calls = _supervisorctl_calls(call_log)
    assert calls.index("stop all") < calls.index("reload")
    # The restore itself completed: the host dir carries the snapshot's content.
    assert (code / "file.txt").read_text() == "version 1\n"


@pytest.mark.timeout(120)
def test_restore_script_fails_cleanly_without_a_snapshot_subpath(tmp_path: Path) -> None:
    # Imbue Studio resolves the snapshot subpath and passes it in; a dispatch that
    # omits it must fail before anything is stopped or mutated, rather than
    # guessing.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    (code / "file.txt").write_text("version 2\n")

    stub_bin = _stub_bin_with_restic(tmp_path)
    run = _run_program(
        code,
        backup_restore,
        ("--agent-id", "agent-x", "--snapshot-id", "ffffffff"),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed"
    assert payload["safety_snapshot_taken"] is False
    assert "--snapshot-subpath" in str(payload["detail"])
    # Nothing was mutated.
    assert (code / "file.txt").read_text() == "version 2\n"


# The post-restore verdict contract: behaviors/backup-restore/restore-verdict.feature


@pytest.mark.timeout(120)
@pytest.mark.witnesses("backup-restore.full-recovery")
@pytest.mark.witnesses(
    "backup-restore.restore-critical-set",
    partial="only the all-healthy direction (verdict does not gate on the restart-all exit code); not the services-down clauses",
)
def test_restore_script_succeeds_when_restart_all_fails_but_services_recover(tmp_path: Path) -> None:
    # `supervisorctl restart all` exits non-zero when ANY program fails to
    # start immediately. That exit code must not decide the verdict: with
    # every service healthy afterwards, the restore is a plain success.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    healthy = (
        "host-backup RUNNING pid 123, uptime 0:00:01",
        "system_interface RUNNING pid 124, uptime 0:00:01",
    )
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        restart_ok=False,
        supervisorctl_status_lines=healthy,
        supervisorctl_status_lines_after_restart=healthy,
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["services_restarted"] is False
    assert "services_down" not in payload


@pytest.mark.timeout(120)
@pytest.mark.witnesses(
    "backup-restore.restore-critical-set",
    partial="one non-critical service (xvfb) down; not the 'however many services down' quantifier",
)
def test_restore_script_reports_non_critical_services_down_as_a_warning_not_failure(tmp_path: Path) -> None:
    # A service outside the restore-critical set that does not come back
    # surfaces via services_down (the desktop maps it to a completion
    # warning), never as a failed restore. The tiny
    # --service-verify-timeout-seconds keeps the recovery wait, which polls
    # to its deadline while any service it counts is down, from holding the
    # test for the production timeout.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        restart_ok=False,
        supervisorctl_status_lines=(
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
            "xvfb RUNNING pid 125, uptime 0:00:01",
        ),
        supervisorctl_status_lines_after_restart=(
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
            "xvfb BACKOFF Exited too quickly (process log may have details)",
        ),
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "0.2")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["services_down"] == ["xvfb"]


@pytest.mark.timeout(120)
@pytest.mark.witnesses(
    "backup-restore.only-services-that-were-up",
    partial="only services outside the restore-critical set; not the carve-out for the set itself",
)
@pytest.mark.witnesses("backup-restore.down-before-and-after")
def test_restore_script_ignores_a_service_that_was_already_down_when_it_started(tmp_path: Path) -> None:
    # An autostart=true program that was already crash-looping before the
    # restore is crash-looping again after the reload. The large
    # --service-verify-timeout-seconds is deliberate: a wait still counting
    # this program would poll to that deadline instead of returning on its
    # first sample.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    call_log = tmp_path / "supervisorctl-calls.log"
    roster = (
        "host-backup RUNNING pid 123, uptime 0:00:01",
        "system_interface RUNNING pid 124, uptime 0:00:01",
        "crash-looping BACKOFF Exited too quickly (process log may have details)",
    )
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        supervisorctl_call_log=call_log,
        supervisorctl_status_lines=roster,
        supervisorctl_status_lines_after_restart=roster,
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "30")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert "services_down" not in payload
    calls = _supervisorctl_calls(call_log)
    assert "reload" in calls, calls
    assert calls[calls.index("reload") + 1 :].count("status") == 1, calls


@pytest.mark.timeout(120)
@pytest.mark.witnesses(
    "backup-restore.only-services-that-were-up",
    partial="only the carve-out for the restore-critical set; not the services outside it",
)
def test_restore_script_fails_a_restore_critical_service_that_was_also_down_beforehand(tmp_path: Path) -> None:
    # The restore-critical set is absolute: its services must be up when the
    # restore reports, whatever state they were in before.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    roster = (
        "host-backup RUNNING pid 123, uptime 0:00:01",
        "system_interface BACKOFF Exited too quickly (process log may have details)",
    )
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        supervisorctl_status_lines=roster,
        supervisorctl_status_lines_after_restart=roster,
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "0.2")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed", payload
    assert "system_interface (BACKOFF)" in str(payload["detail"])


@pytest.mark.timeout(120)
@pytest.mark.witnesses("backup-restore.system-interface-down")
@pytest.mark.witnesses(
    "backup-restore.restore-critical-set",
    partial="only the system-interface-down direction of the 'may not succeed while a restore-critical service is down' clause",
)
def test_restore_script_fails_when_a_restore_critical_service_does_not_come_back(tmp_path: Path) -> None:
    # The restore-critical set decides the verdict: a workspace whose system
    # interface does not come back cannot serve its user, so the operation
    # fails and names it. The tiny --service-verify-timeout-seconds keeps the
    # recovery wait from holding the test for the production 60s.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        supervisorctl_status_lines=(
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
        ),
        supervisorctl_status_lines_after_restart=(
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface BACKOFF Exited too quickly (process log may have details)",
        ),
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "0.2")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "failed", payload
    assert "restore-critical" in str(payload["detail"])
    assert "system_interface (BACKOFF)" in str(payload["detail"])
    # The data restore itself had already succeeded when the verification
    # failed, so the payload still records it (and the safety snapshot).
    assert payload["restored"] is True


@pytest.mark.timeout(120)
@pytest.mark.witnesses("backup-restore.backup-service-down")
@pytest.mark.witnesses(
    "backup-restore.restore-critical-set",
    partial="only the backup-service instance of the non-critical direction; not the 'however many services down' quantifier",
)
def test_restore_script_treats_the_backup_service_as_non_critical(tmp_path: Path) -> None:
    # The backup service (host-backup) is deliberately outside the
    # restore-critical set: a restore whose system interface came back but
    # whose backup service did not is a success with a warning naming the
    # backup service, never a failure. The tiny --service-verify-timeout-seconds
    # keeps the recovery wait, which polls to its deadline while any service is
    # down, from holding the test for the production 60s.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        supervisorctl_status_lines=(
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
        ),
        supervisorctl_status_lines_after_restart=(
            "host-backup BACKOFF Exited too quickly (process log may have details)",
            "system_interface RUNNING pid 124, uptime 0:00:01",
        ),
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "0.2")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["services_down"] == ["host-backup"]


@pytest.mark.timeout(120)
@pytest.mark.witnesses("backup-restore.service-off-by-default")
@pytest.mark.witnesses(
    "backup-restore.services-started-on-their-own",
    partial="one autostart=false service; the reload-from-restored-config clause is asserted only as the reload call",
)
def test_restore_script_leaves_an_autostart_false_service_stopped_and_unjudged(tmp_path: Path) -> None:
    # A program configured autostart=false (the datalib app) is not started by
    # a boot, so the restore must not start it either: it reloads instead of
    # `restart all`, and a STOPPED autostart=false program is not reported as
    # down. Modelling it RUNNING before the restore (started by hand) shows
    # the exemption is its autostart setting, not its pre-restore state.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    call_log = tmp_path / "supervisorctl-calls.log"
    stub_bin = _stub_bin_with_restic(
        tmp_path,
        supervisorctl_call_log=call_log,
        supervisorctl_status_lines=(
            "datalib RUNNING pid 122, uptime 0:00:01",
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
        ),
        supervisorctl_status_lines_after_restart=(
            "datalib STOPPED Not started",
            "host-backup RUNNING pid 123, uptime 0:00:01",
            "system_interface RUNNING pid 124, uptime 0:00:01",
        ),
        manual_programs=("datalib",),
    )
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id, extra=("--service-verify-timeout-seconds", "0.2")),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert "services_down" not in payload
    calls = _supervisorctl_calls(call_log)
    assert "reload" in calls
    assert "restart all" not in calls


@pytest.mark.timeout(120)
@pytest.mark.witnesses(
    "backup-restore.restored-configuration-unreadable", partial="covers the in-workspace program's fallback and report"
)
def test_restore_script_falls_back_to_restart_all_when_the_restored_config_does_not_parse(tmp_path: Path) -> None:
    # `supervisorctl reload` on a config supervisord cannot parse takes
    # supervisord down with every service, so a failed reread must route the
    # resume to `restart all` (the config loaded before the restore) and
    # report the parse error for the desktop to surface.
    host, code, restic_repo = _make_restore_workspace(tmp_path)
    _restic_for_test(restic_repo, "backup", str(host))
    snapshot_id = _snapshot_entries(restic_repo)[0]["id"]
    call_log = tmp_path / "supervisorctl-calls.log"
    stub_bin = _stub_bin_with_restic(tmp_path, supervisorctl_call_log=call_log, reread_ok=False)
    run = _run_program(
        code,
        backup_restore,
        _restore_args(restic_repo, snapshot_id),
        extra_path=stub_bin,
        env_overrides={"MNGR_HOST_DIR": str(host)},
    )
    payload = extract_marker_json(run["stdout"], RESTORE_RESULT_MARKER)
    assert payload is not None, run
    assert payload["status"] == "ok", payload
    assert payload["services_resumed_by"] == "restart all"
    assert "CANT_REREAD" in str(payload["supervisord_config_error"])
    calls = _supervisorctl_calls(call_log)
    assert calls.index("stop all") < calls.index("reread") < calls.index("restart all")
    assert "reload" not in calls
