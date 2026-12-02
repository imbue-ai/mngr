"""Tests for the desktop-side backup operation workers.

The restore worker resolves its target snapshot from Imbue Studio's own view of the
repository before it touches the machine, so these run against a real local
restic repo and never need a reachable machine.
"""

import re
from datetime import datetime
from datetime import timezone
from pathlib import Path

import pytest
from pydantic import AnyUrl
from pydantic import ValidationError

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client import backup_status
from imbue.minds.desktop_client import restic_cli
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_provisioning import RESTIC_PREVIOUS_ENV_REMOTE_PATH
from imbue.minds.desktop_client.backup_provisioning import run_mngr_exec_on_agent
from imbue.minds.desktop_client.backup_update import BELOW_UPDATE_FLOOR_MESSAGE
from imbue.minds.desktop_client.backup_update import BackupGateProbeAnswer
from imbue.minds.desktop_client.backup_update import BackupOperationFailure
from imbue.minds.desktop_client.backup_update import BackupRestoreAnswer
from imbue.minds.desktop_client.backup_update import BackupUpdateAnswer
from imbue.minds.desktop_client.backup_update import _apply_update_and_verify
from imbue.minds.desktop_client.backup_update import _chained_update_warning
from imbue.minds.desktop_client.backup_update import _complete_restore
from imbue.minds.desktop_client.backup_update import _end_unfinished_restore
from imbue.minds.desktop_client.backup_update import _put_backup_state_back_after_a_restore_that_died
from imbue.minds.desktop_client.backup_update import _resolve_restore_snapshot
from imbue.minds.desktop_client.backup_update import _resolve_restore_subpath
from imbue.minds.desktop_client.backup_update import build_restore_program_arguments
from imbue.minds.desktop_client.backup_update import run_backup_configure_sequence
from imbue.minds.desktop_client.backup_update import run_backup_disable_sequence
from imbue.minds.desktop_client.backup_update import run_backup_restore_sequence
from imbue.minds.desktop_client.backup_update import run_backup_update_sequence
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryCredentials
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.testing import FakeLeasingWorkspace
from imbue.minds.desktop_client.testing import install_fake_leasing_workspace
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import install_stub_on_path
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import restic_backup_a_file
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseHolder
from imbue.minds.desktop_client.workspace_backup_lease import HeldBackupLease
from imbue.minds.desktop_client.workspace_backup_lease import take_workspace_backup_lease
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_operations import InMemoryWorkspaceOperationRegistry
from imbue.minds.desktop_client.workspace_operations import OperationFailureReason
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationStatus
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.primitives import BackupProvider
from imbue.minds.workspace_programs.backup_protocol import BackupProgramFailureReason
from imbue.minds.workspace_programs.backup_protocol import GATE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import RESTORE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import UPDATE_RESULT_MARKER
from imbue.minds.workspace_programs.backup_restore import CLEAR_UNFINISHED_BACKUP_SETUP_COMMAND
from imbue.minds.workspace_programs.backup_restore import RESTORE_STEP_PROGRESS_LINE
from imbue.mngr.primitives import AgentId


@pytest.mark.timeout(60)
def test_restore_fails_for_an_unknown_snapshot_without_dispatching_a_worker(tmp_path: Path) -> None:
    # An id that is not in the repository must fail the operation outright --
    # before the gate waits, before the workspace is touched at all. Nothing
    # here can reach a workspace, so a run that got as far as dispatching an
    # exec would fail loudly rather than pass.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = str(tmp_path / "repo")
    password = "workspace-key"
    restic_cli.init_repo(repository=repository, backend_env={}, password=password)
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("backed up\n")
    restic_backup_a_file(repository, password, source)
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={repository}\nRESTIC_PASSWORD={password}\n")

    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)

    run_backup_restore_sequence(
        agent_id=agent_id,
        paths=paths,
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        snapshot_id="ffffffffffffffff",
        is_stop_chats=False,
        is_update_after=True,
        is_skip_safety_snapshot=False,
        is_skip_chat_gate=False,
        workspace_version_ref="minds-v0.5.2",
        note_credentials_set=lambda: None,
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.error is not None
    assert "ffffffffffffffff" in record.error
    # A backup that is not there is told apart from one that could not be read.
    assert record.failure_reason == OperationFailureReason.SNAPSHOT_UNRESTORABLE
    # It never reached the point of no return, so it stayed cancellable.
    assert record.is_mutating is False


def _write_env_for_local_repo(paths: InstallationPaths, agent_id: AgentId, repository: Path) -> None:
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={repository}\nRESTIC_PASSWORD=workspace-key\n")


def _backup_tree(repository: Path, source: Path, *, is_tree_at_snapshot_root: bool = False) -> None:
    restic_backup_a_file(str(repository), "workspace-key", source, is_tree_at_snapshot_root=is_tree_at_snapshot_root)


@pytest.mark.timeout(60)
def test_resolve_restore_subpath_uses_the_snapshot_root_for_current_layout_snapshots(tmp_path: Path) -> None:
    # Current layout: the snapshot root is the unified /home/user tree, whose
    # repo checkout is a workspace/ child; the subpath is the recorded root.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    _write_env_for_local_repo(paths, agent_id, repository)
    home = (tmp_path / "home-user").resolve()
    (home / "workspace").mkdir(parents=True)
    (home / "workspace" / "file.txt").write_text("content\n")
    (home / ".mngr").mkdir()
    _backup_tree(repository, home)

    snapshot = _resolve_restore_snapshot(
        agent_id=agent_id, paths=paths, snapshot_id=_only_snapshot_id(paths, agent_id), archive_id=None, parent_cg=None
    )
    subpath = _resolve_restore_subpath(
        agent_id=agent_id, paths=paths, snapshot=snapshot, archive_id=None, parent_cg=None
    )

    assert subpath == snapshot.paths[0]


@pytest.mark.timeout(60)
def test_resolve_restore_subpath_uses_the_tree_root_for_snapshots_stored_at_the_root(tmp_path: Path) -> None:
    # host_backup backs up `.` from inside the backup root, so the snapshot
    # holds workspace/ at its tree root while its recorded path is still the
    # absolute directory it ran in -- which, in the snapshot, is empty.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    _write_env_for_local_repo(paths, agent_id, repository)
    home = (tmp_path / "snapshots" / "2026-09-24T10:00:00.000000Z" / "home").resolve()
    (home / "workspace").mkdir(parents=True)
    (home / "workspace" / "file.txt").write_text("content\n")
    _backup_tree(repository, home, is_tree_at_snapshot_root=True)

    snapshot = _resolve_restore_snapshot(
        agent_id=agent_id, paths=paths, snapshot_id=_only_snapshot_id(paths, agent_id), archive_id=None, parent_cg=None
    )
    subpath = _resolve_restore_subpath(
        agent_id=agent_id, paths=paths, snapshot=snapshot, archive_id=None, parent_cg=None
    )

    assert snapshot.paths[0] == str(home)
    assert subpath == "/"


@pytest.mark.timeout(60)
def test_resolve_restore_subpath_uses_the_snapshot_root_for_plain_snapshots(tmp_path: Path) -> None:
    # Legacy plain-docker shape: the snapshot root is the host dir itself (it
    # carries code/ directly), so the subpath is just the recorded root.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    _write_env_for_local_repo(paths, agent_id, repository)
    host = (tmp_path / "host").resolve()
    (host / "code").mkdir(parents=True)
    (host / "code" / "file.txt").write_text("content\n")
    _backup_tree(repository, host)

    snapshot = _resolve_restore_snapshot(
        agent_id=agent_id, paths=paths, snapshot_id=_only_snapshot_id(paths, agent_id), archive_id=None, parent_cg=None
    )
    subpath = _resolve_restore_subpath(
        agent_id=agent_id, paths=paths, snapshot=snapshot, archive_id=None, parent_cg=None
    )

    assert subpath == snapshot.paths[0]


@pytest.mark.flaky
@pytest.mark.timeout(60)
def test_resolve_restore_subpath_descends_into_the_nested_host_dir(tmp_path: Path) -> None:
    # Btrfs-volume shape: the snapshot root carries volume-level entries next
    # to a host_dir/ child holding the workspace; the subpath must point at
    # that child, never the volume level.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    _write_env_for_local_repo(paths, agent_id, repository)
    volume = (tmp_path / "volume").resolve()
    (volume / "host_dir" / "code").mkdir(parents=True)
    (volume / "host_dir" / "code" / "file.txt").write_text("content\n")
    (volume / "agents").mkdir()
    (volume / "host_state.json").write_text("{}\n")
    _backup_tree(repository, volume)

    snapshot = _resolve_restore_snapshot(
        agent_id=agent_id, paths=paths, snapshot_id=_only_snapshot_id(paths, agent_id), archive_id=None, parent_cg=None
    )
    subpath = _resolve_restore_subpath(
        agent_id=agent_id, paths=paths, snapshot=snapshot, archive_id=None, parent_cg=None
    )

    assert subpath == snapshot.paths[0] + "/host_dir"


@pytest.mark.timeout(60)
def test_resolve_restore_subpath_rejects_a_snapshot_without_a_workspace(tmp_path: Path) -> None:
    # A snapshot with no workspace/ or code/ checkout anywhere cannot be
    # restored; the dispatch must fail before the workspace is touched, not after.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    _write_env_for_local_repo(paths, agent_id, repository)
    junk = (tmp_path / "junk").resolve()
    junk.mkdir()
    (junk / "unrelated.txt").write_text("not a machine\n")
    _backup_tree(repository, junk)

    snapshot = _resolve_restore_snapshot(
        agent_id=agent_id, paths=paths, snapshot_id=_only_snapshot_id(paths, agent_id), archive_id=None, parent_cg=None
    )

    with pytest.raises(BackupProvisioningError, match="no workspace/ or code/ checkout"):
        _resolve_restore_subpath(agent_id=agent_id, paths=paths, snapshot=snapshot, archive_id=None, parent_cg=None)


def _only_snapshot_id(paths: InstallationPaths, agent_id: AgentId) -> str:
    snapshots = backup_status.list_workspace_snapshots(paths, agent_id, parent_cg=None)
    assert len(snapshots) == 1
    return snapshots[0].snapshot_id


def test_program_answers_read_the_fields_the_desktop_acts_on_and_leave_the_rest_unread() -> None:
    # The programs answer with more than the desktop acts on (the schema version, the
    # stash detail, ...), and a field a program did not set reads as its default.
    probe = BackupGateProbeAnswer.model_validate(
        {"schema": 1, "running_chats": ["chat-1"], "backup_tick_in_flight": True}
    )
    assert probe == BackupGateProbeAnswer(running_chats=("chat-1",), backup_tick_in_flight=True)

    update = BackupUpdateAnswer.model_validate(
        {
            "schema": 1,
            "committed": True,
            "stashed": True,
            "stash_detail": "conflict",
            "tag": "minds-v1.0.0",
            "status": "ok",
        }
    )
    assert update == BackupUpdateAnswer(status="ok", committed=True, tag="minds-v1.0.0")

    # A clean restore names no services down and no config error, so it completes caveat-free.
    restore = BackupRestoreAnswer.model_validate({"schema": 1, "status": "ok", "restored": True})
    assert restore == BackupRestoreAnswer(status="ok")


def test_a_program_answer_naming_a_reason_the_desktop_does_not_know_is_refused() -> None:
    # The programs are shipped from this very package, so a reason the desktop's enum lacks is a
    # bug to surface, not a failure to word by a fallback.
    with pytest.raises(ValidationError):
        BackupRestoreAnswer.model_validate({"status": "failed", "failure_reason": "NOT_A_REASON"})


_UNREADABLE_CONFIG_OUTPUT = "ERROR: CANT_REREAD: File contains no section headers."


def _started_restore() -> tuple[InMemoryWorkspaceOperationRegistry, AgentId]:
    registry = InMemoryWorkspaceOperationRegistry()
    agent_id = AgentId.generate()
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    return registry, agent_id


@pytest.mark.witnesses(
    "backup-restore.restored-configuration-unreadable", partial="covers the operation record the UI words it from"
)
def test_a_restore_whose_restored_service_config_is_unreadable_completes_with_it_as_data() -> None:
    # The restore program brings the services back with `restart all` when the
    # restored supervisord config does not parse. The restore still succeeded,
    # and the record carries supervisorctl's output for the UI to word.
    registry, agent_id = _started_restore()

    _complete_restore(
        registry,
        agent_id,
        None,
        BackupRestoreAnswer(
            status="ok", services_down=("browser",), supervisord_config_error=_UNREADABLE_CONFIG_OUTPUT
        ),
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.DONE
    assert record.service_config_error == _UNREADABLE_CONFIG_OUTPUT
    assert record.services_down == ("browser",)
    assert record.warning is None


def test_a_failed_restore_keeps_its_reason_and_carries_an_unreadable_service_config_apart() -> None:
    # The program resumes the services on its way out of a failure too, so a
    # failed restore can also report the restored config unreadable. It rides
    # on the record next to the failure, not inside the failure text.
    registry, agent_id = _started_restore()

    is_ended = _end_unfinished_restore(
        registry,
        agent_id,
        BackupRestoreAnswer(
            status="failed",
            detail="restored, but uv sync failed: resolver error",
            safety_snapshot_taken=True,
            supervisord_config_error=_UNREADABLE_CONFIG_OUTPUT,
        ),
    )

    assert is_ended
    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.failure_reason == OperationFailureReason.RESTORE_INCOMPLETE_AFTER_SAFETY_BACKUP
    assert record.service_config_error == _UNREADABLE_CONFIG_OUTPUT
    assert record.error is not None
    assert _UNREADABLE_CONFIG_OUTPUT not in record.error


def test_a_failed_restore_takes_the_reason_its_program_named() -> None:
    # The UI words the failure from the reason the in-workspace program named.
    registry, agent_id = _started_restore()

    is_ended = _end_unfinished_restore(
        registry,
        agent_id,
        BackupRestoreAnswer(
            status="failed",
            detail="pre-restore safety snapshot failed: disk full",
            failure_reason=BackupProgramFailureReason.SAFETY_SNAPSHOT_FAILED,
        ),
    )

    assert is_ended
    record = registry.get(agent_id)
    assert record is not None
    assert record.failure_reason == BackupProgramFailureReason.SAFETY_SNAPSHOT_FAILED
    assert record.service_config_error is None


def test_a_restore_its_program_reported_ok_is_left_running_for_the_later_phases() -> None:
    registry, agent_id = _started_restore()

    assert not _end_unfinished_restore(registry, agent_id, BackupRestoreAnswer(status="ok"))

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.RUNNING


@pytest.mark.parametrize("workspace_version_ref", ["minds-v0.3.9", "minds-v0.2.0"])
def test_backup_service_update_refuses_a_machine_below_the_in_place_floor(
    tmp_path: Path, workspace_version_ref: str
) -> None:
    """A machine too old for the running release's backup service is refused, untouched.

    Its volume layout predates the one that service reads the backup root out
    of, so installing it would leave every backup failing. Nothing here can
    reach a machine, so a run that got as far as probing one would fail with a
    different error rather than pass.
    """
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc), None)

    run_backup_update_sequence(
        agent_id=agent_id,
        paths=paths,
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        is_stop_chats=False,
        workspace_version_ref=workspace_version_ref,
        note_credentials_set=lambda: None,
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.error == BELOW_UPDATE_FLOOR_MESSAGE
    assert record.failure_reason == OperationFailureReason.BELOW_UPDATE_FLOOR
    # Refused before the gate probe, so nothing about the machine was read.
    assert record.is_mutating is False


def test_the_mutating_apply_step_refuses_a_machine_below_the_in_place_floor(tmp_path: Path) -> None:
    """The floor is enforced where the mutation happens, so the restore's chained update honours it.

    That chained update does not go through the phase runner the test above
    drives, so this guard is the only thing standing between a restore and a
    backup service the machine cannot run.
    """
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc), None)

    refusal = _apply_update_and_verify(
        agent_id=agent_id,
        paths=paths,
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        is_stop_chats=False,
        workspace_version_ref="minds-v0.3.9",
        note_credentials_set=lambda: None,
        lease=HeldBackupLease(
            agent_address=str(agent_id), holder=BackupLeaseHolder.BACKUP_SERVICE_UPDATE, is_leased=False
        ),
    )

    # The exact message, not merely "some error": nothing here can reach a
    # machine, so a run that got as far as the apply script would also return
    # non-None -- with restic's or mngr's words rather than the refusal.
    assert refusal == BackupOperationFailure(
        detail=BELOW_UPDATE_FLOOR_MESSAGE, reason=OperationFailureReason.BELOW_UPDATE_FLOOR
    )
    assert registry.log_lines_by_agent_id[agent_id] == []


def test_the_restore_does_not_offer_a_retry_for_an_update_it_will_always_refuse() -> None:
    """The below-floor refusal is not a failure to retry, and Settings hides the button for it.

    A restore of such a machine still restores the data and reports the skipped
    update, so this warning is what its user actually reads.
    """
    refused = _chained_update_warning(
        BackupOperationFailure(detail=BELOW_UPDATE_FLOOR_MESSAGE, reason=OperationFailureReason.BELOW_UPDATE_FLOOR)
    )
    assert BELOW_UPDATE_FLOOR_MESSAGE in refused.warning
    assert "Update backup software" not in refused.warning
    assert refused.is_update_suggested is False

    failed = _chained_update_warning(
        BackupOperationFailure(detail="restic snapshots timed out after 90s", reason=None)
    )
    assert "restic snapshots timed out after 90s" in failed.warning
    assert failed.is_update_suggested is True


class _OverQuotaImbueCloudCli(ImbueCloudCli):
    """Refuses every repository create the way the connector refuses one over the plan's quota."""

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        raise ImbueCloudQuotaExceededCliError("backup repository create: storage quota exceeded")


def test_a_backup_setup_refused_by_the_plan_quota_fails_with_that_reason(tmp_path: Path) -> None:
    # The UI words this as the plan having no room (not as a bug to report),
    # the same way the creation-time failure of the same cause is worded.
    registry = InMemoryWorkspaceOperationRegistry()
    agent_id = AgentId.generate()
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))
    credentials_set_notes: list[AgentId] = []

    run_backup_configure_sequence(
        agent_id=agent_id,
        agent_address="unreachable",
        request=BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com"),
        imbue_cloud_cli=_OverQuotaImbueCloudCli(connector_url=AnyUrl("http://connector.invalid")),
        paths=InstallationPaths(data_dir=tmp_path),
        parent_cg=None,
        registry=registry,
        is_destination_change=False,
        note_credentials_set=lambda: credentials_set_notes.append(agent_id),
        quota_evictor=lambda: False,
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.failure_reason == OperationFailureReason.STORAGE_QUOTA_EXCEEDED
    assert record.error == "backup repository create: storage quota exceeded"
    # No credentials were installed, so the workspace's record is told of none.
    assert credentials_set_notes == []


@pytest.mark.parametrize(
    ("mngr_exit_code", "expected_status", "expected_notes"),
    [(0, WorkspaceOperationStatus.DONE, ["archived"]), (1, WorkspaceOperationStatus.FAILED, [])],
)
def test_turning_backups_off_tells_the_record_only_once_the_workspace_was_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mngr_exit_code: int,
    expected_status: WorkspaceOperationStatus,
    expected_notes: list[str],
) -> None:
    """The record's sync never reads a missing env as backups turned off, so the worker says so itself,
    and says nothing while the workspace still holds its env."""
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, f"exit {mngr_exit_code}")
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    agent_id = AgentId.generate()
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=/tmp/repo\nRESTIC_PASSWORD=p\n")
    registry = InMemoryWorkspaceOperationRegistry()
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))
    notes: list[str] = []

    run_backup_disable_sequence(
        agent_id=agent_id,
        agent_address=str(agent_id),
        paths=paths,
        parent_cg=None,
        registry=registry,
        note_credentials_archived=lambda: notes.append("archived"),
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == expected_status
    assert notes == expected_notes


def test_restore_program_arguments_name_the_previous_storage_env_only_for_an_archived_restore() -> None:
    agent_id = AgentId.generate()
    at = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
    current = build_restore_program_arguments(
        agent_id=agent_id,
        snapshot_id="abcdef12",
        snapshot_subpath="/home/user",
        snapshot_time=at,
        is_from_previous_storage=False,
        is_stop_chats=False,
        is_skip_chat_gate=False,
        is_skip_safety_snapshot=False,
    )
    assert current == (
        "--agent-id",
        str(agent_id),
        "--snapshot-id",
        "abcdef12",
        "--snapshot-subpath",
        "/home/user",
        "--source-time",
        at.isoformat(),
    )

    previous = build_restore_program_arguments(
        agent_id=agent_id,
        snapshot_id="abcdef12",
        snapshot_subpath="/home/user",
        snapshot_time=at,
        is_from_previous_storage=True,
        is_stop_chats=True,
        is_skip_chat_gate=True,
        is_skip_safety_snapshot=True,
    )
    assert previous[8:] == (
        "--source-env-path",
        RESTIC_PREVIOUS_ENV_REMOTE_PATH,
        "--stop-chats",
        "--skip-chat-gate",
        "--skip-safety-snapshot",
    )


def _stub_restic_and_a_reachable_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine whose ``restic`` answers a version check and whose ``mngr exec`` lands in the workspace."""
    install_stub_on_path(tmp_path / "bin", monkeypatch, "restic", 'echo "restic 0.18.0 compiled with go"')
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, "exit 0")


def test_turning_backups_off_archives_this_devices_env_and_then_tells_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_restic_and_a_reachable_workspace(tmp_path, monkeypatch)
    paths = InstallationPaths(data_dir=tmp_path / "data")
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=s3:https://s3.example/backups\nRESTIC_PASSWORD=pw\n"
    write_canonical_env(paths, agent_id, env_text)
    registry = InMemoryWorkspaceOperationRegistry()
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))
    env_when_the_record_was_told: list[str | None] = []

    run_backup_disable_sequence(
        agent_id=agent_id,
        agent_address=str(agent_id),
        paths=paths,
        parent_cg=None,
        registry=registry,
        note_credentials_archived=lambda: env_when_the_record_was_told.append(read_canonical_env(paths, agent_id)),
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.DONE
    assert env_when_the_record_was_told == [None]
    assert [archive.path.read_text() for archive in list_archived_envs(paths, agent_id)] == [env_text]


def test_a_configure_that_wrote_the_workspaces_env_tells_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_restic_and_a_reachable_workspace(tmp_path, monkeypatch)
    paths = InstallationPaths(data_dir=tmp_path / "data")
    agent_id = AgentId.generate()
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=s3:https://s3.example/backups\nRESTIC_PASSWORD=pw\n")
    registry = InMemoryWorkspaceOperationRegistry()
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))
    credentials_set_notes: list[AgentId] = []

    run_backup_configure_sequence(
        agent_id=agent_id,
        agent_address=str(agent_id),
        request=BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com"),
        imbue_cloud_cli=None,
        paths=paths,
        parent_cg=None,
        registry=registry,
        is_destination_change=False,
        note_credentials_set=lambda: credentials_set_notes.append(agent_id),
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.DONE
    assert credentials_set_notes == [agent_id]


def _assert_failed_as_too_new(registry: InMemoryWorkspaceOperationRegistry, agent_id: AgentId) -> None:
    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.error == NEWER_WORKSPACE_SENTENCE
    assert record.is_mutating is False


def test_the_backup_service_of_a_workspace_that_is_too_new_is_not_updated(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc), None)
    requests, too_new_routes = too_new_workspace_routes_client()

    # Nothing here can reach a machine, so a run that got as far as probing one would fail for another reason.
    run_backup_update_sequence(
        agent_id=agent_id,
        paths=InstallationPaths(data_dir=tmp_path),
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        is_stop_chats=False,
        workspace_version_ref="minds-v0.9.1",
        workspace_routes=too_new_routes,
        note_credentials_set=lambda: None,
    )

    _assert_failed_as_too_new(registry, agent_id)
    assert workspace_route_requests(requests) == []


def test_a_backup_is_not_restored_into_a_workspace_that_is_too_new(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)
    requests, too_new_routes = too_new_workspace_routes_client()

    run_backup_restore_sequence(
        agent_id=agent_id,
        paths=InstallationPaths(data_dir=tmp_path),
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        snapshot_id="ffffffffffffffff",
        is_stop_chats=False,
        is_update_after=True,
        is_skip_safety_snapshot=False,
        is_skip_chat_gate=False,
        workspace_version_ref="minds-v0.9.1",
        workspace_routes=too_new_routes,
        note_credentials_set=lambda: None,
    )

    _assert_failed_as_too_new(registry, agent_id)
    assert workspace_route_requests(requests) == []


def test_the_backups_of_a_workspace_that_is_too_new_are_not_disabled_and_its_record_keeps_its_credentials(
    tmp_path: Path,
) -> None:
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=s3:https://s3.example/backups\nRESTIC_PASSWORD=pw\n"
    write_canonical_env(paths, agent_id, env_text)
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc), None)
    requests, too_new_routes = too_new_workspace_routes_client()
    archivals: list[str] = []

    run_backup_disable_sequence(
        agent_id=agent_id,
        agent_address=str(agent_id),
        paths=paths,
        parent_cg=None,
        registry=registry,
        workspace_routes=too_new_routes,
        note_credentials_archived=lambda: archivals.append("archived"),
    )

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.error == NEWER_WORKSPACE_SENTENCE
    assert archivals == []
    assert read_canonical_env(paths, agent_id) == env_text
    assert workspace_route_requests(requests) == []


_QUIET_GATE_ANSWER = GATE_RESULT_MARKER + '{"running_chats": [], "backup_tick_in_flight": false}'
_UPDATED_ANSWER = UPDATE_RESULT_MARKER + '{"status": "ok", "committed": true, "tag": "minds-v0.9.1"}'
_RESTORED_ANSWER = RESTORE_RESULT_MARKER + '{"status": "ok", "safety_snapshot_taken": true}'


def _run_update(
    tmp_path: Path, agent_id: AgentId, *, is_cancelled_before_it_runs: bool = False
) -> InMemoryWorkspaceOperationRegistry:
    """Run the backup-service update of a workspace nothing is known about but how to reach it."""
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc), None)
    if is_cancelled_before_it_runs:
        assert registry.request_cancel(agent_id)
    run_backup_update_sequence(
        agent_id=agent_id,
        paths=InstallationPaths(data_dir=tmp_path / "data"),
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        is_stop_chats=False,
        workspace_version_ref="minds-v0.9.1",
        note_credentials_set=lambda: None,
    )
    return registry


def test_the_backup_service_update_holds_the_lease_across_its_commands_and_gives_it_back(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, _UPDATED_ANSWER)
    agent_id = AgentId.generate()
    # This device holds credentials for the workspace, which sets up its own backups (it has a lease).
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "data"), agent_id, "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=pw\n"
    )

    registry = _run_update(tmp_path, agent_id)

    record = registry.get(agent_id)
    assert record is not None
    assert (record.status, record.error) == (WorkspaceOperationStatus.DONE, None)
    # The gate probe and the apply each ran under the lease, which was renewed before the closing check and
    # given back at the end. No command wrote this device's copy of the credentials into the workspace: an
    # exec that is not the lease program's would be logged as a bare ``exec``.
    assert leasing_workspace.exec_log() == [
        "lease take --holder backup-service-update",
        "lease hold --holder backup-service-update --keep -- <command>",
        "lease hold --holder backup-service-update --keep -- <command>",
        "lease hold --holder backup-service-update --keep -- true",
        "lease release --holder backup-service-update",
    ]
    assert leasing_workspace.lease_holder() is None


@pytest.mark.parametrize("holder_name", ["setup", "restore"])
def test_the_backup_service_update_does_not_start_while_the_lease_is_held_and_says_who_holds_it(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace, holder_name: str
) -> None:
    leasing_workspace.hold_lease_as(holder_name)
    agent_id = AgentId.generate()

    registry = _run_update(tmp_path, agent_id)

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.failure_reason == OperationFailureReason.BACKUP_OPERATION_RUNNING
    assert record.error is not None and record.error.endswith("Try again once it has finished.")
    assert record.is_mutating is False
    # Nothing but the take was sent, and the lease is still its holder's.
    assert leasing_workspace.exec_log() == ["lease take --holder backup-service-update"]
    assert leasing_workspace.lease_holder() == holder_name


def test_the_backup_service_update_gives_the_lease_back_when_it_fails(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    leasing_workspace.answer_held_commands(
        _QUIET_GATE_ANSWER, UPDATE_RESULT_MARKER + '{"status": "failed", "detail": "uv sync failed"}'
    )
    agent_id = AgentId.generate()

    registry = _run_update(tmp_path, agent_id)

    record = registry.get(agent_id)
    assert record is not None
    assert (record.status, record.error) == (WorkspaceOperationStatus.FAILED, "uv sync failed")
    assert leasing_workspace.lease_holder() is None


def test_the_backup_service_update_gives_the_lease_back_when_it_is_cancelled_while_it_waits(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    agent_id = AgentId.generate()

    registry = _run_update(tmp_path, agent_id, is_cancelled_before_it_runs=True)

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.CANCELLED
    assert leasing_workspace.exec_log() == [
        "lease take --holder backup-service-update",
        "lease release --holder backup-service-update",
    ]
    assert leasing_workspace.lease_holder() is None


def test_the_backup_service_update_gives_the_lease_back_when_a_command_under_it_raises(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    # A gate answer of a shape the update cannot read, which raises where it is read.
    leasing_workspace.answer_held_commands(GATE_RESULT_MARKER + '{"running_chats": "not a list"}')
    agent_id = AgentId.generate()

    with pytest.raises(ValidationError):
        _run_update(tmp_path, agent_id)

    assert leasing_workspace.exec_log()[-1] == "lease release --holder backup-service-update"
    assert leasing_workspace.lease_holder() is None


def test_the_backup_service_update_runs_without_a_lease_in_a_workspace_on_a_template_from_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_workspace = install_fake_leasing_workspace(tmp_path, monkeypatch, is_lease_program_present=False)
    agent_id = AgentId.generate()

    registry = _run_update(tmp_path, agent_id)

    # The take found no lease program, and the gate probe was sent as it is, under no lease. The stand-in
    # answers it with nothing, which is as far as this run gets.
    assert older_workspace.exec_log() == ["absent", "exec"]
    record = registry.get(agent_id)
    assert record is not None
    assert record.failure_reason == OperationFailureReason.WORKSPACE_PROBE_FAILED


def _restorable_workspace(tmp_path: Path) -> tuple[InstallationPaths, AgentId, str]:
    """A workspace this device holds credentials for, with one snapshot of a tree that has a checkout."""
    paths = InstallationPaths(data_dir=tmp_path / "data")
    agent_id = AgentId.generate()
    repository = tmp_path / "repo"
    restic_cli.init_repo(repository=str(repository), backend_env={}, password="workspace-key")
    source = tmp_path / "source"
    (source / "workspace").mkdir(parents=True)
    (source / "workspace" / "file.txt").write_text("backed up\n")
    _backup_tree(repository, source)
    _write_env_for_local_repo(paths, agent_id, repository)
    (snapshot,) = backup_status.list_workspace_snapshots(paths, agent_id, parent_cg=None, timeout_seconds=60.0)
    return paths, agent_id, snapshot.snapshot_id


def _run_restore(
    tmp_path: Path, paths: InstallationPaths, agent_id: AgentId, snapshot_id: str
) -> InMemoryWorkspaceOperationRegistry:
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)
    run_backup_restore_sequence(
        agent_id=agent_id,
        paths=paths,
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        snapshot_id=snapshot_id,
        is_stop_chats=False,
        is_update_after=False,
        is_skip_safety_snapshot=False,
        is_skip_chat_gate=False,
        workspace_version_ref="minds-v0.9.1",
        note_credentials_set=lambda: None,
    )
    return registry


@pytest.mark.timeout(60)
def test_a_restore_holds_the_lease_across_its_commands_and_gives_it_back(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, _RESTORED_ANSWER)

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert (record.status, record.error) == (WorkspaceOperationStatus.DONE, None)
    # A restore is the one program that writes this device's copy of the credentials into the workspace
    # (the two bare execs, each after a renewal of the lease): once the gate is passed, and after the
    # restore itself.
    assert leasing_workspace.exec_log() == [
        "lease take --holder restore",
        "lease hold --holder restore --keep -- <command>",
        "lease hold --holder restore --keep -- true",
        "exec",
        "lease hold --holder restore --keep -- <command>",
        "lease hold --holder restore --keep -- true",
        "exec",
        "lease release --holder restore",
    ]
    assert leasing_workspace.lease_holder() is None


@pytest.mark.timeout(60)
def test_a_restore_blocked_by_running_chats_writes_no_credentials_into_a_workspace_that_sets_up_its_own_backups(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(
        GATE_RESULT_MARKER + '{"running_chats": ["chat-1"], "backup_tick_in_flight": false}'
    )

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert (record.status, record.error) == (WorkspaceOperationStatus.FAILED, "BLOCKED_BY_RUNNING_CHATS:chat-1")
    # The workspace's own credentials are the ones that are right until a restore is under way: no bare exec.
    assert leasing_workspace.exec_log() == [
        "lease take --holder restore",
        "lease hold --holder restore --keep -- <command>",
        "lease release --holder restore",
    ]


@pytest.mark.timeout(60)
def test_a_restore_writes_the_credentials_before_its_gate_in_a_workspace_on_a_template_from_before_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_workspace = install_fake_leasing_workspace(tmp_path, monkeypatch, is_lease_program_present=False)
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    # The take, which found no lease program, then the credentials, then the gate probe, which the stand-in
    # answers with nothing: as far as this run gets.
    assert older_workspace.exec_log() == ["absent", "exec", "exec"]
    record = registry.get(agent_id)
    assert record is not None
    assert record.failure_reason == OperationFailureReason.WORKSPACE_PROBE_FAILED


@pytest.mark.timeout(60)
def test_a_restore_does_not_start_while_the_workspace_is_setting_up_its_own_backups(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.hold_lease_as("setup")

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.failure_reason == OperationFailureReason.BACKUP_OPERATION_RUNNING
    assert record.error == "This workspace is setting up its backups. Try again once it has finished."
    assert record.is_mutating is False
    # Not even the credentials were written: the restore refused before it touched the workspace.
    assert leasing_workspace.exec_log() == ["lease take --holder restore"]
    assert leasing_workspace.lease_holder() == "setup"


@pytest.mark.timeout(60)
def test_a_restore_gives_the_lease_back_when_the_restore_program_fails(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(
        _QUIET_GATE_ANSWER, RESTORE_RESULT_MARKER + '{"status": "failed", "detail": "restic restore failed"}'
    )

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert (record.status, record.error) == (WorkspaceOperationStatus.FAILED, "restic restore failed")
    assert leasing_workspace.lease_holder() is None


_LEASING_WORKSPACE_ADDRESS = "agent-with-a-lease@host.docker"
_PENDING_STORAGE_TEXT = "RESTIC_REPOSITORY=s3:https://s3.example/elsewhere\n"
_PENDING_PASSWORD_LINE = "RESTIC_PASSWORD=made-here\n"


def _leave_an_unfinished_backup_setup(
    leasing_workspace: FakeLeasingWorkspace, pending_env_text: str
) -> tuple[Path, Path]:
    """Put the record and the pending credentials of a backup setup in the checkout; answers their paths."""
    record_path = leasing_workspace.root / "data" / ".state" / "backup_setup" / "state.json"
    record_path.parent.mkdir(parents=True)
    record_path.write_text('{"destination": "OWN_STORAGE", "state": "INITIALIZING"}\n')
    pending_env_path = leasing_workspace.root / "data" / ".secrets" / "restic.env.pending"
    pending_env_path.parent.mkdir(parents=True)
    pending_env_path.write_text(pending_env_text)
    return record_path, pending_env_path


@pytest.mark.timeout(60)
def test_a_restore_whose_program_dies_past_its_restore_step_puts_the_backup_state_back_before_the_services(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    # The program began its restore step and never reported: the tree may hold what the snapshot held.
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, RESTORE_STEP_PROGRESS_LINE)
    record_path, pending_env_path = _leave_an_unfinished_backup_setup(
        leasing_workspace, _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE
    )

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert record.status == WorkspaceOperationStatus.FAILED
    assert record.failure_reason == OperationFailureReason.NO_RESULT
    # After the restore command: the lease renewed, this computer's copy of the credentials written, the
    # unfinished setup cleared under the lease, and only then the services brought back.
    assert leasing_workspace.exec_log()[5:] == [
        "lease hold --holder restore --keep -- true",
        "exec",
        "lease hold --holder restore --keep -- <command>",
        "exec",
        "lease release --holder restore",
    ]
    # The clearing ran for real in the checkout: the record is gone, and the pending credentials, which
    # name a repository and a password, are kept under the name the workspace reads its kept copies by.
    assert not record_path.exists()
    assert not pending_env_path.exists()
    (kept_env_path,) = pending_env_path.parent.glob("restic.env.*")
    assert re.fullmatch(r"restic\.env\.\d{8}T\d{6}Z", kept_env_path.name)
    assert kept_env_path.read_text() == _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE
    assert kept_env_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.timeout(60)
def test_a_restore_whose_program_dies_past_its_restore_step_keeps_no_pending_storage_that_has_no_password(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, RESTORE_STEP_PROGRESS_LINE)
    record_path, pending_env_path = _leave_an_unfinished_backup_setup(leasing_workspace, _PENDING_STORAGE_TEXT)

    _run_restore(tmp_path, paths, agent_id, snapshot_id)

    assert not record_path.exists()
    assert list(pending_env_path.parent.iterdir()) == []


@pytest.mark.timeout(60)
def test_a_restore_whose_program_dies_before_its_restore_step_leaves_the_backup_state_alone(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, "Stopping the workspace services...")
    record_path, pending_env_path = _leave_an_unfinished_backup_setup(
        leasing_workspace, _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE
    )

    registry = _run_restore(tmp_path, paths, agent_id, snapshot_id)

    record = registry.get(agent_id)
    assert record is not None
    assert record.failure_reason == OperationFailureReason.NO_RESULT
    # Only the services are brought back: the tree is as the workspace left it, its own setup included.
    assert leasing_workspace.exec_log()[5:] == ["exec", "lease release --holder restore"]
    assert record_path.exists()
    assert pending_env_path.exists()


@pytest.mark.timeout(60)
def test_a_restore_whose_program_dies_clears_the_unfinished_setup_of_a_tree_whose_lease_program_cannot_run(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths = InstallationPaths(data_dir=tmp_path / "data")
    agent_id = AgentId.generate()
    _write_env_for_local_repo(paths, agent_id, tmp_path / "repo")
    lease = take_workspace_backup_lease(_LEASING_WORKSPACE_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)
    # The restore step brought back a checkout whose lease program does not run, and the program died there.
    leasing_workspace.break_lease_program("SyntaxError: conflict marker\n")
    leasing_workspace.run_for_real(CLEAR_UNFINISHED_BACKUP_SETUP_COMMAND)
    record_path, pending_env_path = _leave_an_unfinished_backup_setup(
        leasing_workspace, _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE
    )

    _put_backup_state_back_after_a_restore_that_died(
        agent_id=agent_id,
        agent_address=_LEASING_WORKSPACE_ADDRESS,
        paths=paths,
        parent_cg=None,
        lease=lease,
    )

    # The credentials, then the clearing, each sent as it is: the services that come back next must not take
    # the snapshot's unfinished setup up again.
    assert leasing_workspace.exec_log() == ["lease take --holder restore", "exec", "exec"]
    assert not record_path.exists()
    assert not pending_env_path.exists()
    (kept_env_path,) = pending_env_path.parent.glob("restic.env.*")
    assert kept_env_path.read_text() == _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE


@pytest.mark.timeout(60)
def test_clearing_an_unfinished_backup_setup_fails_when_its_pending_credentials_cannot_be_kept_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leasing_workspace: FakeLeasingWorkspace
) -> None:
    lease = take_workspace_backup_lease(_LEASING_WORKSPACE_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)
    record_path, pending_env_path = _leave_an_unfinished_backup_setup(
        leasing_workspace, _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE
    )
    install_stub_on_path(tmp_path / "failing-bin", monkeypatch, "mv", "exit 1")

    cleared = run_mngr_exec_on_agent(
        _LEASING_WORKSPACE_ADDRESS, lease.holding(CLEAR_UNFINISHED_BACKUP_SETUP_COMMAND), parent_cg=None
    )

    # The caller warns on this exit code. The record is removed all the same, and the password is not deleted.
    assert cleared.returncode != 0
    assert not record_path.exists()
    assert pending_env_path.read_text() == _PENDING_STORAGE_TEXT + _PENDING_PASSWORD_LINE


@pytest.mark.timeout(60)
def test_a_restore_forgets_what_the_workspace_served_since_the_snapshot_may_be_another_templates(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths, agent_id, snapshot_id = _restorable_workspace(tmp_path)
    leasing_workspace.answer_held_commands(_QUIET_GATE_ANSWER, _RESTORED_ANSWER)
    requests, handler = routing_workspace_forward({})
    workspace_routes = make_fake_workspace_routes_client(handler)
    registry = InMemoryWorkspaceOperationRegistry()
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)

    run_backup_restore_sequence(
        agent_id=agent_id,
        paths=paths,
        resolver=StaticBackendResolver(url_by_agent_and_service={}),
        facts_cache=WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
        registry=registry,
        parent_cg=None,
        snapshot_id=snapshot_id,
        is_stop_chats=False,
        is_update_after=False,
        is_skip_safety_snapshot=False,
        is_skip_chat_gate=False,
        workspace_version_ref="minds-v0.9.1",
        note_credentials_set=lambda: None,
        workspace_routes=workspace_routes,
    )
    workspace_routes.read_status(agent_id)

    # Asked once before the restore (whether the workspace is too new) and again after it, the kept answer
    # having been dropped.
    assert len(requests) == 2
