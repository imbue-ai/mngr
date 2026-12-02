"""Unit tests for the pure / cli-driven logic in backup_provisioning.

The remote-injection (``mngr exec``) and restic-init paths are exercised by
the local-restic integration test (``restic_cli_test.py``) and release tests
against a real agent; here we cover the pure helpers, repo/creds resolution,
the quota-eviction retry with a canned cli, and, with a stub ``mngr`` in the
workspace's place, when a setup tells the workspace's record.
"""

import os
import shlex
import subprocess
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import httpx2
import pytest
from pydantic import AnyUrl

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env
from imbue.minds.desktop_client.backup_env_store import archived_password_for_repository
from imbue.minds.desktop_client.backup_env_store import backup_env_dir
from imbue.minds.desktop_client.backup_env_store import has_canonical_env
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import parse_restic_env
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_provisioning import _resolve_repository_and_backend_env
from imbue.minds.desktop_client.backup_provisioning import build_backup_exec_argv
from imbue.minds.desktop_client.backup_provisioning import build_canonical_env_content
from imbue.minds.desktop_client.backup_provisioning import build_write_file_command
from imbue.minds.desktop_client.backup_provisioning import change_backup_destination_for_host
from imbue.minds.desktop_client.backup_provisioning import configure_backups_for_host
from imbue.minds.desktop_client.backup_provisioning import create_repository_evicting_on_quota
from imbue.minds.desktop_client.backup_provisioning import disable_backups_for_host
from imbue.minds.desktop_client.backup_provisioning import env_text_defines_restic_password
from imbue.minds.desktop_client.backup_provisioning import generate_workspace_password
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import QuotaThenSuccessCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.testing import FakeLeasingWorkspace
from imbue.minds.desktop_client.testing import ForwardAnswer
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import store_repository_url
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.primitives import BackupProvider
from imbue.mngr.primitives import AgentId

_WORKSPACE_ID = "agent-" + "a" * 32


def _make_cli() -> FakeImbueCloudCli:
    return FakeImbueCloudCli(connector_url=AnyUrl("http://connector.example"))


def test_env_text_defines_restic_password_detects_plain_and_export() -> None:
    assert env_text_defines_restic_password("RESTIC_PASSWORD=x\n") is True
    assert env_text_defines_restic_password("export RESTIC_PASSWORD=x\n") is True


def test_env_text_defines_restic_password_ignores_comment_and_absence() -> None:
    assert env_text_defines_restic_password("# RESTIC_PASSWORD=x\n") is False
    assert env_text_defines_restic_password("AWS_ACCESS_KEY_ID=k\n") is False


def test_generate_workspace_password_is_long_and_unique() -> None:
    first = generate_workspace_password()
    second = generate_workspace_password()
    assert len(first) >= 32
    assert first != second


def test_build_canonical_env_content_round_trips() -> None:
    content = build_canonical_env_content(
        repository=store_repository_url(_WORKSPACE_ID),
        backend_env={"RESTIC_REST_USERNAME": _WORKSPACE_ID, "RESTIC_REST_PASSWORD": "tok"},
        workspace_password="rndpw",
    )
    parsed = parse_restic_env(content)
    assert parsed["RESTIC_REPOSITORY"] == store_repository_url(_WORKSPACE_ID)
    assert parsed["RESTIC_REST_USERNAME"] == _WORKSPACE_ID
    assert parsed["RESTIC_REST_PASSWORD"] == "tok"
    assert parsed["RESTIC_PASSWORD"] == "rndpw"


def _run_write_file_command(cwd: Path, content: str, rotate_timestamp: str | None) -> None:
    command = build_write_file_command(
        "data/.secrets/restic.env", content, mode="600", rotate_timestamp=rotate_timestamp
    )
    subprocess.run(["sh", "-c", command], cwd=cwd, check=True, timeout=30)


def test_write_file_command_leaves_an_identical_file_untouched_and_rotates_a_different_one(tmp_path: Path) -> None:
    env_path = tmp_path / "data" / ".secrets" / "restic.env"
    _run_write_file_command(tmp_path, "RESTIC_PASSWORD=one\n", "20260925T000000Z")
    assert env_path.read_text() == "RESTIC_PASSWORD=one\n"
    assert oct(env_path.stat().st_mode & 0o777) == "0o600"
    os.utime(env_path, (1_000_000_000, 1_000_000_000))
    env_path.chmod(0o644)

    _run_write_file_command(tmp_path, "RESTIC_PASSWORD=one\n", "20260925T000001Z")
    assert env_path.stat().st_mtime == 1_000_000_000
    assert oct(env_path.stat().st_mode & 0o777) == "0o600"
    assert sorted(path.name for path in env_path.parent.iterdir()) == ["restic.env"]

    _run_write_file_command(tmp_path, "RESTIC_PASSWORD=two\n", "20260925T000002Z")
    assert env_path.read_text() == "RESTIC_PASSWORD=two\n"
    assert (env_path.parent / "restic.env.20260925T000002Z").read_text() == "RESTIC_PASSWORD=one\n"

    # Without a rotation timestamp a differing file is overwritten in place.
    _run_write_file_command(tmp_path, "RESTIC_PASSWORD=three\n", None)
    assert env_path.read_text() == "RESTIC_PASSWORD=three\n"
    assert sorted(path.name for path in env_path.parent.iterdir()) == ["restic.env", "restic.env.20260925T000002Z"]


def test_create_repository_mints_credentials_for_the_workspace() -> None:
    cli = _make_cli()
    credentials = create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, None)
    assert credentials.workspace_id == _WORKSPACE_ID
    assert credentials.rest_username == _WORKSPACE_ID
    assert credentials.repository_url == store_repository_url(_WORKSPACE_ID)
    assert cli.created_backup_repositories == [_WORKSPACE_ID]


def test_create_repository_is_idempotent_and_mints_a_fresh_token_each_time() -> None:
    cli = _make_cli()
    first = create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, None)
    second = create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, None)
    assert first.rest_password.get_secret_value() != second.rest_password.get_secret_value()
    assert len(cli.backup_repositories) == 1


def test_resolve_imbue_cloud_builds_rest_repo_and_creds() -> None:
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")
    repository, backend_env = _resolve_repository_and_backend_env(
        request, _WORKSPACE_ID, imbue_cloud_cli=_make_cli(), quota_evictor=None
    )
    assert repository == store_repository_url(_WORKSPACE_ID)
    assert backend_env == {"RESTIC_REST_USERNAME": _WORKSPACE_ID, "RESTIC_REST_PASSWORD": "fake-token-1"}


def test_resolve_imbue_cloud_requires_cli() -> None:
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")
    with pytest.raises(BackupProvisioningError):
        _resolve_repository_and_backend_env(request, _WORKSPACE_ID, imbue_cloud_cli=None, quota_evictor=None)


def test_resolve_imbue_cloud_requires_account() -> None:
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="")
    with pytest.raises(BackupProvisioningError):
        _resolve_repository_and_backend_env(request, _WORKSPACE_ID, imbue_cloud_cli=_make_cli(), quota_evictor=None)


def test_resolve_imbue_cloud_requires_workspace_id() -> None:
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")
    with pytest.raises(BackupProvisioningError):
        _resolve_repository_and_backend_env(request, "", imbue_cloud_cli=_make_cli(), quota_evictor=None)


def test_change_backup_destination_restores_the_previous_env_when_provisioning_fails(tmp_path: Path) -> None:
    # The old env is archived before provisioning; a failed change (here:
    # imbue_cloud without a CLI) must put it back rather than leave the
    # workspace with no canonical env, which the desktop reads as "backups off"
    # and the legacy-to-store migration never retries.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId(_WORKSPACE_ID)
    legacy_env = (
        "RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/prefix--"
        + _WORKSPACE_ID
        + "\nRESTIC_PASSWORD=pw\n"
    )
    write_canonical_env(paths, agent_id, legacy_env)
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")
    notes: list[str] = []

    with pytest.raises(BackupProvisioningError):
        change_backup_destination_for_host(
            agent_id=agent_id,
            agent_address=f"{agent_id}@host",
            request=request,
            imbue_cloud_cli=None,
            paths=paths,
            note_credentials_set=lambda: notes.append("set"),
        )

    assert notes == []

    assert read_canonical_env(paths, agent_id) == legacy_env
    assert sorted(path.name for path in backup_env_dir(paths).iterdir()) == [f"{agent_id}.env"]


def test_change_backup_destination_asks_for_fresh_provisioning(tmp_path: Path) -> None:
    # The record sync can put a missing canonical env back between the archive
    # and the provisioning; the change must provision fresh regardless, or it
    # would re-inject the old env and report the destination as changed.
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId(_WORKSPACE_ID)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=s3:https://old/bucket\nRESTIC_PASSWORD=pw\n")
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")
    configure_calls: list[dict[str, object]] = []
    notes: list[str] = []

    def recording_configure(**kwargs: object) -> None:
        configure_calls.append(kwargs)

    def note_credentials_set() -> None:
        notes.append("set")

    change_backup_destination_for_host(
        agent_id=agent_id,
        agent_address=f"{agent_id}@host",
        request=request,
        imbue_cloud_cli=None,
        paths=paths,
        note_credentials_set=note_credentials_set,
        configure_fn=recording_configure,
    )

    (call,) = configure_calls
    assert call["is_existing_env_reused"] is False
    assert call["request"] is request
    # The provisioning is what installs the new credentials, so it is the one that tells the record.
    assert call["note_credentials_set"] is note_credentials_set
    assert notes == []


@pytest.mark.parametrize("is_rolled_back_on_failure", [True, False])
def test_change_backup_destination_rolls_back_a_half_applied_change_only_when_asked(
    tmp_path: Path, is_rolled_back_on_failure: bool
) -> None:
    # Provisioning writes the new canonical env before it injects it; a change
    # that fails at injection keeps the new env by default (Imbue Studio can
    # still reach the repository) and puts the old one back for a caller that
    # retries from scratch (the legacy-to-store migration).
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId(_WORKSPACE_ID)
    legacy_env = (
        "RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/prefix--"
        + _WORKSPACE_ID
        + "\nRESTIC_PASSWORD=pw\n"
    )
    store_env = "RESTIC_REPOSITORY=rest:https://backups.example.com/u/" + _WORKSPACE_ID + "/\nRESTIC_PASSWORD=pw2\n"
    write_canonical_env(paths, agent_id, legacy_env)
    request = BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com")

    notes: list[str] = []

    def half_applied_configure(*, agent_id: AgentId, paths: InstallationPaths, **_kwargs: object) -> None:
        write_canonical_env(paths, agent_id, store_env)
        raise BackupProvisioningError("injection failed")

    with pytest.raises(BackupProvisioningError, match="injection failed"):
        change_backup_destination_for_host(
            agent_id=agent_id,
            agent_address=f"{agent_id}@host",
            request=request,
            imbue_cloud_cli=None,
            paths=paths,
            note_credentials_set=lambda: notes.append("set"),
            is_rolled_back_on_failure=is_rolled_back_on_failure,
            configure_fn=half_applied_configure,
        )

    assert notes == []

    env_names = sorted(path.name for path in backup_env_dir(paths).iterdir())
    assert len(env_names) == 2
    if is_rolled_back_on_failure:
        assert read_canonical_env(paths, agent_id) == legacy_env
        # The half-applied store env is kept as an archive: it holds the
        # password the store repository was keyed with, which the retry reuses.
        archived_store_env = (backup_env_dir(paths) / env_names[1]).read_text()
        assert archived_store_env == store_env
        assert (
            archived_password_for_repository(
                paths, agent_id, "rest:https://backups.example.com/u/" + _WORKSPACE_ID + "/"
            )
            == "pw2"
        )
    else:
        assert read_canonical_env(paths, agent_id) == store_env


@pytest.mark.parametrize("is_destination_change", [False, True])
def test_an_env_taken_out_of_use_is_archived_after_every_archive_the_workspace_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_destination_change: bool
) -> None:
    """An archive is named by its second, and the record's sync makes archives too. One it made in the
    second backups are turned off, or moved, holds another repository's only password and is not replaced."""
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, "exit 0")
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    agent_id = AgentId.generate()
    earlier_env = "RESTIC_REPOSITORY=s3:earlier\nRESTIC_PASSWORD=one\n"
    env_in_use = "RESTIC_REPOSITORY=s3:in-use\nRESTIC_PASSWORD=two\n"
    write_canonical_env(paths, agent_id, earlier_env)
    # Stamped in the future, so an archive made now cannot be named by a later second by itself.
    newest_archive_time = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
    archive_canonical_env(paths, agent_id, now=newest_archive_time)
    write_canonical_env(paths, agent_id, env_in_use)

    if is_destination_change:
        change_backup_destination_for_host(
            agent_id=agent_id,
            agent_address=str(agent_id),
            request=BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="a@b.com"),
            imbue_cloud_cli=None,
            paths=paths,
            note_credentials_set=lambda: None,
            configure_fn=lambda **_kwargs: None,
        )
    else:
        disable_backups_for_host(agent_id=agent_id, agent_address=str(agent_id), paths=paths)

    assert read_canonical_env(paths, agent_id) is None
    newest, older = list_archived_envs(paths, agent_id)
    assert newest.archived_at == newest_archive_time + timedelta(seconds=1)
    assert newest.path.read_text() == env_in_use
    assert older.path.read_text() == earlier_env


@pytest.mark.timeout(60)
@pytest.mark.parametrize("is_env_held_already", [True, False])
def test_configure_tells_the_record_once_the_workspace_holds_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_env_held_already: bool
) -> None:
    """The record's sync reads no change of backup credentials from the env files, so the setup says what
    it installed: an env this device already held and injected again, or one it has just provisioned."""
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, "exit 0")
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    agent_id = AgentId.generate()
    repository = str(tmp_path / "repo")
    if is_env_held_already:
        write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={repository}\nRESTIC_PASSWORD=pw\n")
    env_at_each_note: list[str | None] = []

    configure_backups_for_host(
        agent_id=agent_id,
        agent_address=str(agent_id),
        request=BackupSetupRequest(
            backup_provider=BackupProvider.API_KEY, api_key_env_text=f"RESTIC_REPOSITORY={repository}\n"
        ),
        imbue_cloud_cli=None,
        paths=paths,
        note_credentials_set=lambda: env_at_each_note.append(read_canonical_env(paths, agent_id)),
    )

    canonical_env = read_canonical_env(paths, agent_id)
    assert canonical_env is not None
    assert parse_restic_env(canonical_env)["RESTIC_REPOSITORY"] == repository
    # Told once, with the env already in place for the record store to read.
    assert env_at_each_note == [canonical_env]


def test_configure_tells_the_record_nothing_when_the_workspace_does_not_take_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, "exit 1")
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    agent_id = AgentId.generate()
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=/tmp/repo\nRESTIC_PASSWORD=pw\n")
    notes: list[str] = []

    with pytest.raises(BackupProvisioningError):
        configure_backups_for_host(
            agent_id=agent_id,
            agent_address=str(agent_id),
            request=BackupSetupRequest(
                backup_provider=BackupProvider.API_KEY, api_key_env_text="RESTIC_REPOSITORY=/tmp/repo\n"
            ),
            imbue_cloud_cli=None,
            paths=paths,
            note_credentials_set=lambda: notes.append("set"),
        )

    assert notes == []


def test_resolve_api_key_extracts_repo_and_backend_env() -> None:
    request = BackupSetupRequest(
        backup_provider=BackupProvider.API_KEY,
        api_key_env_text="RESTIC_REPOSITORY=s3:r\nAWS_ACCESS_KEY_ID=k\nAWS_SECRET_ACCESS_KEY=s\n",
    )
    repository, backend_env = _resolve_repository_and_backend_env(
        request, _WORKSPACE_ID, imbue_cloud_cli=None, quota_evictor=None
    )
    assert repository == "s3:r"
    assert backend_env == {"AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s"}


def test_resolve_api_key_rejects_restic_password() -> None:
    request = BackupSetupRequest(
        backup_provider=BackupProvider.API_KEY,
        api_key_env_text="RESTIC_REPOSITORY=s3:r\nRESTIC_PASSWORD=nope\n",
    )
    with pytest.raises(BackupProvisioningError):
        _resolve_repository_and_backend_env(request, _WORKSPACE_ID, imbue_cloud_cli=None, quota_evictor=None)


def test_resolve_api_key_requires_repository() -> None:
    request = BackupSetupRequest(backup_provider=BackupProvider.API_KEY, api_key_env_text="AWS_ACCESS_KEY_ID=k\n")
    with pytest.raises(BackupProvisioningError):
        _resolve_repository_and_backend_env(request, _WORKSPACE_ID, imbue_cloud_cli=None, quota_evictor=None)


def test_backup_exec_argv_never_starts_a_stopped_host() -> None:
    """Every backup-stack exec -- verification check, env injection, update
    scripts -- must pass --no-start: ``mngr exec`` auto-starts the host by
    default, and the periodic backup checker was observed cold-booting a
    stopped container it believed online off a stale RUNNING snapshot.
    """
    argv = build_backup_exec_argv(AgentId.generate(), "echo hi")
    assert argv[1] == "exec"
    assert "--no-start" in argv


def test_create_repository_evicts_and_retries_on_quota_pressure() -> None:
    cli = QuotaThenSuccessCli(connector_url=AnyUrl("http://connector.example"), quota_failures=2)
    evictions: list[int] = []

    def evictor() -> bool:
        evictions.append(1)
        return True

    credentials = create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, evictor)

    assert credentials.workspace_id == _WORKSPACE_ID
    assert len(evictions) == 2
    assert cli.attempt_count == 3


def test_create_repository_raises_quota_error_when_nothing_to_evict() -> None:
    cli = QuotaThenSuccessCli(connector_url=AnyUrl("http://connector.example"), quota_failures=99)

    with pytest.raises(ImbueCloudQuotaExceededCliError):
        create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, lambda: False)

    # The failed eviction aborts immediately: exactly one create was attempted.
    assert cli.attempt_count == 1


def test_create_repository_raises_quota_error_without_an_evictor() -> None:
    cli = QuotaThenSuccessCli(connector_url=AnyUrl("http://connector.example"), quota_failures=1)
    with pytest.raises(ImbueCloudQuotaExceededCliError):
        create_repository_evicting_on_quota(cli, "a@b.com", _WORKSPACE_ID, None)


_OWN_REPOSITORY = "s3:https://s3.example/workspace-backups"
_OWN_BACKEND_REQUEST = BackupSetupRequest(
    backup_provider=BackupProvider.API_KEY,
    api_key_env_text=f"RESTIC_REPOSITORY={_OWN_REPOSITORY}\nAWS_ACCESS_KEY_ID=key-id\n",
)
_PREVIOUS_REPOSITORY = "s3:https://s3.example/previous-backups"
_PREVIOUS_ENV = f"RESTIC_REPOSITORY={_PREVIOUS_REPOSITORY}\nRESTIC_PASSWORD=previous-password\n"
_RESTIC_RUNS_FILE_NAME = "restic-runs"


def _routed_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers_by_route: Mapping[tuple[str, str], ForwardAnswer | Sequence[ForwardAnswer]],
    status: ForwardAnswer | None = None,
) -> tuple[list[httpx2.Request], WorkspaceRoutesClient, InstallationPaths, AgentId]:
    """A workspace behind a fake shell, on a machine whose ``restic`` records every run and fails all but a
    version check (``_restic_runs`` reads the record)."""
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    restic = bin_directory / "restic"
    restic.write_text(
        f'#!/bin/sh\necho "$*" >> {shlex.quote(str(tmp_path / _RESTIC_RUNS_FILE_NAME))}\n'
        'if [ "$1" = "version" ]; then echo "restic 0.18.0 compiled with go"; exit 0; fi\n'
        'echo "Fatal: this restic only records that it was run" >&2\nexit 1\n'
    )
    restic.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_directory}{os.pathsep}{os.environ['PATH']}")
    requests, handler = routing_workspace_forward(answers_by_route, status=status)
    paths = InstallationPaths(data_dir=tmp_path / "data")
    return requests, make_fake_workspace_routes_client(handler), paths, AgentId.generate()


def _restic_runs(tmp_path: Path) -> list[str]:
    """Each run of this machine's ``restic`` so far, by its arguments."""
    runs_file = tmp_path / _RESTIC_RUNS_FILE_NAME
    return runs_file.read_text().splitlines() if runs_file.exists() else []


def _configure_own_backend(paths: InstallationPaths, agent_id: AgentId, client: WorkspaceRoutesClient) -> None:
    configure_backups_for_host(
        agent_id=agent_id,
        agent_address=str(agent_id),
        request=_OWN_BACKEND_REQUEST,
        imbue_cloud_cli=None,
        paths=paths,
        workspace_routes=client,
        note_credentials_set=lambda: None,
    )


def _change_destination_to_own_backend(
    paths: InstallationPaths, agent_id: AgentId, client: WorkspaceRoutesClient
) -> None:
    change_backup_destination_for_host(
        agent_id=agent_id,
        agent_address=str(agent_id),
        request=_OWN_BACKEND_REQUEST,
        imbue_cloud_cli=None,
        paths=paths,
        workspace_routes=client,
        note_credentials_set=lambda: None,
    )


@pytest.mark.timeout(60)
def test_a_program_that_holds_the_backup_lease_renews_it_between_initializing_the_repository_and_writing_the_env(
    tmp_path: Path, leasing_workspace: FakeLeasingWorkspace
) -> None:
    paths = InstallationPaths(data_dir=tmp_path / "data")
    agent_id = AgentId.generate()
    repository = tmp_path / "repository"
    seen_at_renewal: list[tuple[list[str], bool, bool]] = []

    configure_backups_for_host(
        agent_id=agent_id,
        agent_address=str(agent_id),
        request=BackupSetupRequest(
            backup_provider=BackupProvider.API_KEY, api_key_env_text=f"RESTIC_REPOSITORY={repository}\n"
        ),
        imbue_cloud_cli=None,
        paths=paths,
        note_credentials_set=lambda: None,
        renew_backup_lease=lambda: seen_at_renewal.append(
            (leasing_workspace.exec_log(), (repository / "config").exists(), has_canonical_env(paths, agent_id))
        ),
    )

    # Renewed once: after the repository was initialized here, which is the slow part, and before anything
    # was written into the workspace.
    assert seen_at_renewal == [([], True, True)]
    assert leasing_workspace.exec_log() == ["exec"]


@pytest.mark.parametrize("status", [WORKSPACE_STATUS_NOT_FOUND, None], ids=["older-template", "serving-the-routes"])
def test_the_repository_is_initialized_here_and_no_route_is_called_whatever_the_workspace_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: ForwardAnswer | None
) -> None:
    requests, client, paths, agent_id = _routed_workspace(tmp_path, monkeypatch, {}, status=status)

    with pytest.raises(BackupProvisioningError, match="restic init"):
        _configure_own_backend(paths, agent_id, client)

    assert workspace_route_requests(requests) == []
    assert any(run.endswith("init") for run in _restic_runs(tmp_path))
    # The repository was not initialized, so no env was kept for it.
    assert read_canonical_env(paths, agent_id) is None


def test_configuring_backups_for_a_workspace_that_is_too_new_is_refused_and_nothing_is_provisioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests, client, paths, agent_id = _routed_workspace(
        tmp_path,
        monkeypatch,
        {},
        status=too_new_workspace_status_response(),
    )

    with pytest.raises(BackupProvisioningError) as raised:
        _configure_own_backend(paths, agent_id, client)

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert _restic_runs(tmp_path) == []
    assert read_canonical_env(paths, agent_id) is None


def test_changing_the_destination_of_a_workspace_that_is_too_new_is_refused_and_its_env_is_left_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests, client, paths, agent_id = _routed_workspace(
        tmp_path,
        monkeypatch,
        {},
        status=too_new_workspace_status_response(),
    )
    write_canonical_env(paths, agent_id, _PREVIOUS_ENV)

    with pytest.raises(BackupProvisioningError) as raised:
        _change_destination_to_own_backend(paths, agent_id, client)

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert _restic_runs(tmp_path) == []
    assert read_canonical_env(paths, agent_id) == _PREVIOUS_ENV
    assert list_archived_envs(paths, agent_id) == []


def test_disabling_the_backups_of_a_workspace_that_is_too_new_is_refused_and_its_env_is_left_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests, client, paths, agent_id = _routed_workspace(
        tmp_path,
        monkeypatch,
        {},
        status=too_new_workspace_status_response(),
    )
    write_canonical_env(paths, agent_id, _PREVIOUS_ENV)

    with pytest.raises(BackupProvisioningError) as raised:
        disable_backups_for_host(agent_id=agent_id, agent_address=str(agent_id), paths=paths, workspace_routes=client)

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert read_canonical_env(paths, agent_id) == _PREVIOUS_ENV
    assert list_archived_envs(paths, agent_id) == []
