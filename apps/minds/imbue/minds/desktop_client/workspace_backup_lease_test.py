from pathlib import Path

import pytest

from imbue.minds.desktop_client.backup_provisioning import run_mngr_exec_on_agent
from imbue.minds.desktop_client.testing import install_fake_leasing_workspace
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseAnswer
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseHeldError
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseHolder
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseUnreadableError
from imbue.minds.desktop_client.workspace_backup_lease import _BackupLeaseReading
from imbue.minds.desktop_client.workspace_backup_lease import _is_lease_of_the_take
from imbue.minds.desktop_client.workspace_backup_lease import backup_lease_holder_name
from imbue.minds.desktop_client.workspace_backup_lease import parse_backup_lease_output
from imbue.minds.desktop_client.workspace_backup_lease import take_workspace_backup_lease

_ADDRESS = "workspace-address"


def test_each_program_holds_the_lease_under_the_name_the_workspace_answers() -> None:
    assert [backup_lease_holder_name(holder) for holder in BackupLeaseHolder] == [
        "restore",
        "backup-service-update",
        "store-migration",
    ]


def test_the_lease_programs_answer_is_read_out_of_noisy_output() -> None:
    held = 'warning: noise\n{"holder": "setup", "taken_at": 1.0, "expires_at": 601.0}\nMINDS_BACKUP_LEASE_EXIT=75\n'

    assert parse_backup_lease_output(held) == BackupLeaseAnswer(
        is_program_present=True, exit_code=75, holder_name="setup"
    )
    assert parse_backup_lease_output("null\nMINDS_BACKUP_LEASE_EXIT=0\n") == BackupLeaseAnswer(
        is_program_present=True, exit_code=0, holder_name=""
    )
    assert parse_backup_lease_output("MINDS_BACKUP_LEASE_ABSENT\n").is_program_present is False
    assert parse_backup_lease_output("ssh: connection refused\n").exit_code is None


def test_a_free_lease_is_taken_kept_across_commands_and_given_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)

    lease = take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)

    assert lease.is_leased is True
    assert workspace.lease_holder() == "restore"

    held = run_mngr_exec_on_agent(_ADDRESS, lease.holding("echo ran-held; exit 7"), parent_cg=None)

    # The command ran, with its own output and exit code, and the lease is still the program's afterwards.
    assert (held.stdout.strip(), held.returncode) == ("ran-held", 7)
    assert workspace.lease_holder() == "restore"

    lease.renew(None)
    lease.release(None)

    assert workspace.lease_holder() is None
    assert workspace.exec_log() == [
        "lease take --holder restore",
        "lease hold --holder restore --keep -- <command>",
        "lease hold --holder restore --keep -- true",
        "lease release --holder restore",
    ]


@pytest.mark.parametrize(
    ("holder_name", "sentence"),
    [
        ("setup", "This workspace is setting up its backups. Try again once it has finished."),
        ("restore", "A restore is running in this workspace. Try again once it has finished."),
        (
            "something-newer",
            "Another backup operation (something-newer) is running in this workspace. Try again once it has finished.",
        ),
    ],
)
def test_a_lease_someone_holds_is_not_taken_and_the_refusal_says_who_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder_name: str, sentence: str
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)
    workspace.hold_lease_as(holder_name)

    with pytest.raises(BackupLeaseHeldError) as raised:
        take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)

    assert str(raised.value) == sentence
    assert raised.value.holder_name == holder_name
    assert workspace.lease_holder() == holder_name


def test_a_lease_someone_else_took_meanwhile_is_not_renewed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)
    lease = take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.BACKUP_SERVICE_UPDATE, parent_cg=None)
    workspace.hold_lease_as("setup")

    with pytest.raises(BackupLeaseHeldError) as raised:
        lease.renew(None)

    assert raised.value.holder_name == "setup"
    # Giving back a lease that is someone else's leaves it theirs.
    lease.release(None)
    assert workspace.lease_holder() == "setup"


def test_a_workspace_on_a_template_from_before_the_lease_runs_every_command_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch, is_lease_program_present=False)

    lease = take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.STORE_MIGRATION, parent_cg=None)

    assert lease.is_leased is False
    assert lease.holding("echo as-it-is") == "echo as-it-is"
    lease.renew(None)
    lease.release(None)
    # Nothing but the take was sent: there is no lease to renew or give back.
    assert workspace.exec_log() == ["absent"]
    assert workspace.lease_holder() is None


def test_a_command_is_still_run_once_a_restore_has_replaced_the_checkout_with_one_that_has_no_lease_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)
    lease = take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)
    workspace.remove_lease_program()

    held = run_mngr_exec_on_agent(_ADDRESS, lease.holding("echo still-ran"), parent_cg=None)
    lease.renew(None)
    lease.release(None)

    assert held.stdout.strip() == "still-ran"


def test_a_take_whose_answer_is_lost_gives_back_the_lease_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch, is_take_answer_lost=True)

    with pytest.raises(BackupLeaseUnreadableError):
        take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)

    # The take ran in the workspace, which would hold the lease for ten minutes with nobody to give it back.
    assert workspace.exec_log() == [
        "lease take --holder restore",
        "lease read",
        "lease release --holder restore",
    ]
    assert workspace.lease_holder() is None


@pytest.mark.parametrize("holder_name", ["restore", "setup"])
def test_a_take_whose_answer_is_lost_leaves_a_lease_that_was_held_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder_name: str
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch, is_take_answer_lost=True)
    # Under this program's own name it is another computer's run of the program, which took it before this one.
    workspace.hold_lease_as(holder_name, taken_seconds_ago=120.0)

    with pytest.raises(BackupLeaseUnreadableError):
        take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)

    assert workspace.exec_log() == ["lease take --holder restore", "lease read"]
    assert workspace.lease_holder() == holder_name


def test_a_lease_read_after_a_lost_take_is_that_takes_only_when_it_is_no_older_than_the_take() -> None:
    reading = _BackupLeaseReading(holder_name="restore", taken_at=1000.4, read_at=1002.0)

    assert _is_lease_of_the_take(reading, "restore", seconds_since_take_started=1.7)
    # Taken a tenth of a second before this take began: another computer's run of the same program.
    assert not _is_lease_of_the_take(reading, "restore", seconds_since_take_started=1.5)
    assert not _is_lease_of_the_take(reading, "setup", seconds_since_take_started=1.7)


def test_a_restore_runs_without_a_lease_in_a_checkout_whose_lease_program_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)
    workspace.break_lease_program("SyntaxError: conflict marker\n")

    lease = take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)

    # A restore is what repairs such a checkout, so it starts, and runs its commands as they are.
    assert lease.is_leased is False
    assert lease.holding("echo as-it-is") == "echo as-it-is"


@pytest.mark.parametrize("holder", [BackupLeaseHolder.BACKUP_SERVICE_UPDATE, BackupLeaseHolder.STORE_MIGRATION])
def test_no_program_but_a_restore_starts_in_a_checkout_whose_lease_program_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: BackupLeaseHolder
) -> None:
    workspace = install_fake_leasing_workspace(tmp_path, monkeypatch)
    workspace.break_lease_program("SyntaxError: conflict marker\n")

    with pytest.raises(BackupLeaseUnreadableError) as raised:
        take_workspace_backup_lease(_ADDRESS, holder, parent_cg=None)

    # The refusal carries what the program itself said was wrong.
    assert str(raised.value) == "The workspace's backup lease program exited 1: SyntaxError: conflict marker"


def test_a_workspace_that_gives_no_readable_answer_is_not_read_as_one_with_no_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, 'echo "host is offline" >&2; exit 1')

    with pytest.raises(BackupLeaseUnreadableError, match="host is offline"):
        take_workspace_backup_lease(_ADDRESS, BackupLeaseHolder.RESTORE, parent_cg=None)
