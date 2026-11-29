import json
import stat
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest

from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_FILE_NAME
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_REMOTE_PATH
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_SCHEMA
from imbue.minds.desktop_client.workspace_initial_data import InitialDataUpdateSettings
from imbue.minds.desktop_client.workspace_initial_data import backup_destination_for_create
from imbue.minds.desktop_client.workspace_initial_data import build_workspace_initial_data
from imbue.minds.desktop_client.workspace_initial_data import initial_data_document
from imbue.minds.desktop_client.workspace_initial_data import write_initial_data_file
from imbue.minds.desktop_client.workspace_profile_writer import build_profile_snapshot_document
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestinationRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceImbueCloudStorage
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import ResticPasswordNotAllowedError
from imbue.minds.primitives import BackupProvider

_CONTRACT_PATH = Path(__file__).parent / "workspace_initial_data_contract.json"
_NOW = datetime(2026, 10, 28, tzinfo=timezone.utc)
_WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef"

_ACCOUNT_PROFILE = build_profile_snapshot_document("user-7c4d", "device-1", _NOW, {"chat": {"send": ("ctrl+enter",)}})
_ACCOUNT_UPDATE_SETTINGS = InitialDataUpdateSettings(
    channel="stable",
    feed_base_url="https://updates.example.com",
    is_auto_update_enabled=True,
    window_start_hour=2,
    window_end_hour=5,
)
_OWN_STORAGE_ENV_TEXT = (
    "RESTIC_REPOSITORY=s3:https://s3.example.com/bucket/workspace\n"
    "AWS_ACCESS_KEY_ID=access-key\n"
    'export AWS_SECRET_ACCESS_KEY="secret-key"\n'
)
_TYPED_SECRET = "typed-secret-58213"


def _contract_documents() -> dict[str, dict[str, Any]]:
    return json.loads(_CONTRACT_PATH.read_text(encoding="utf-8"))["documents"]


def _account_document(backup_request: BackupSetupRequest | None) -> dict[str, object]:
    return initial_data_document(
        build_workspace_initial_data(
            profile_snapshot=_ACCOUNT_PROFILE,
            timezone_name="Europe/Berlin",
            update_settings=_ACCOUNT_UPDATE_SETTINGS,
            backup_request=backup_request,
        )
    )


# These tests hold the builder to the contract fixture's documents, member for member.
@pytest.mark.parametrize(
    ("contract_name", "backup_request"),
    [
        (
            "imbue_cloud_backups",
            BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="owner@example.com"),
        ),
        (
            "own_storage_backups",
            BackupSetupRequest(backup_provider=BackupProvider.API_KEY, api_key_env_text=_OWN_STORAGE_ENV_TEXT),
        ),
        ("no_backups", BackupSetupRequest(backup_provider=BackupProvider.CONFIGURE_LATER)),
    ],
)
def test_the_document_for_each_backup_choice_is_the_contracts(
    contract_name: str, backup_request: BackupSetupRequest
) -> None:
    assert _account_document(backup_request) == _contract_documents()[contract_name]


def test_a_document_with_no_timezone_and_no_backup_choice_leaves_both_parts_out() -> None:
    document = initial_data_document(
        build_workspace_initial_data(
            profile_snapshot=build_profile_snapshot_document("local", "device-1", _NOW, {}),
            timezone_name="",
            update_settings=InitialDataUpdateSettings(
                channel="beta",
                feed_base_url="",
                is_auto_update_enabled=False,
                window_start_hour=22,
                window_end_hour=6,
            ),
            backup_request=None,
        )
    )

    assert document == _contract_documents()["no_timezone_and_no_backup_choice"]
    assert "timezone" not in document and "backups" not in document


# this tests: IF the document this app builds for Imbue Cloud backups is given the storage the connector issued,
# as the connector gives it to the document of a workspace it claims
# THEN: the result is the contract's document with storage, which is what such a workspace's reader is handed
def test_the_contracts_document_with_storage_is_this_apps_document_with_the_storage_added() -> None:
    document = _account_document(
        BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="owner@example.com")
    )
    assert document["backups"] == {"destination": "IMBUE_CLOUD"}

    destination_with_storage = WorkspaceBackupDestinationRequest(
        destination=WorkspaceBackupDestination.IMBUE_CLOUD,
        imbue_cloud_storage=WorkspaceImbueCloudStorage(
            repository_url=f"rest:https://store.example.com/user-7c4d/{_WORKSPACE_ID}/",
            rest_username=_WORKSPACE_ID,
            rest_password="the-repository-token",
        ),
        own_storage=None,
    )

    assert {
        **document,
        "backups": destination_with_storage.model_dump(mode="json", exclude_none=True),
    } == _contract_documents()["imbue_cloud_backups_with_storage"]


def test_the_contract_names_the_schema_the_file_and_where_it_goes_on_the_machine() -> None:
    contract = json.loads(_CONTRACT_PATH.read_text(encoding="utf-8"))

    assert contract["schema"] == INITIAL_DATA_SCHEMA
    assert contract["file_name"] == INITIAL_DATA_FILE_NAME
    assert contract["remote_path"] == INITIAL_DATA_REMOTE_PATH
    assert all(document["schema"] == INITIAL_DATA_SCHEMA for document in contract["documents"].values())


def test_every_backup_part_of_the_contract_is_a_destination_request() -> None:
    """The backup part is the body of ``PUT /api/workspace/backups/destination``, which this app also sends."""
    for name, document in _contract_documents().items():
        if "backups" in document:
            request = WorkspaceBackupDestinationRequest.model_validate(
                {"imbue_cloud_storage": None, "own_storage": None, **document["backups"]}
            )
            assert request.model_dump(mode="json", exclude_none=True) == document["backups"], name


def test_own_storage_carries_what_the_user_typed_and_never_the_repository_as_a_variable() -> None:
    destination = backup_destination_for_create(
        BackupSetupRequest(backup_provider=BackupProvider.API_KEY, api_key_env_text=_OWN_STORAGE_ENV_TEXT)
    )

    assert destination.destination is WorkspaceBackupDestination.OWN_STORAGE
    assert destination.imbue_cloud_storage is None
    assert destination.own_storage is not None
    assert destination.own_storage.repository == "s3:https://s3.example.com/bucket/workspace"
    assert destination.own_storage.backend_env == {
        "AWS_ACCESS_KEY_ID": "access-key",
        "AWS_SECRET_ACCESS_KEY": "secret-key",
    }


def test_a_typed_password_is_refused() -> None:
    with pytest.raises(ResticPasswordNotAllowedError, match="RESTIC_PASSWORD"):
        backup_destination_for_create(
            BackupSetupRequest(
                backup_provider=BackupProvider.API_KEY,
                api_key_env_text="RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=typed\n",
            )
        )


def test_own_storage_that_names_no_repository_is_refused() -> None:
    with pytest.raises(BackupProvisioningError, match="RESTIC_REPOSITORY"):
        backup_destination_for_create(
            BackupSetupRequest(backup_provider=BackupProvider.API_KEY, api_key_env_text="AWS_ACCESS_KEY_ID=ak\n")
        )


# this tests: IF the env block holds something the workspace refuses of the user's own storage
# THEN: the create's form refuses it, naming the variable where its name is one, and quoting no value and no
# name that is not a variable's (a line typed `NAME: value` is read as a name that holds the value)
@pytest.mark.parametrize(
    ("typed_line", "error_class", "named"),
    [
        (f"RESTIC_PASSWORD_FILE={_TYPED_SECRET}", ResticPasswordNotAllowedError, "RESTIC_PASSWORD_FILE"),
        (f"RESTIC_PASSWORD_COMMAND={_TYPED_SECRET}", ResticPasswordNotAllowedError, "RESTIC_PASSWORD_COMMAND"),
        (f"RESTIC_REPOSITORY_FILE={_TYPED_SECRET}", BackupProvisioningError, "RESTIC_REPOSITORY_FILE"),
        (f"AZURE_ACCOUNT_KEY: {_TYPED_SECRET}==", BackupProvisioningError, "NAME=value"),
        (f"{_TYPED_SECRET}-key=value", BackupProvisioningError, "NAME=value"),
        ("AWS_ACCESS_KEY_ID=", BackupProvisioningError, "AWS_ACCESS_KEY_ID"),
        (f'AWS_SECRET_ACCESS_KEY=" {_TYPED_SECRET}"', BackupProvisioningError, "AWS_SECRET_ACCESS_KEY"),
        (f"AWS_SECRET_ACCESS_KEY=\"'{_TYPED_SECRET}'\"", BackupProvisioningError, "AWS_SECRET_ACCESS_KEY"),
        (f"AWS_SECRET_ACCESS_KEY={_TYPED_SECRET}\0", BackupProvisioningError, "AWS_SECRET_ACCESS_KEY"),
        (f"AWS_SECRET_ACCESS_KEY={_TYPED_SECRET}\ud800", BackupProvisioningError, "AWS_SECRET_ACCESS_KEY"),
    ],
)
def test_own_storage_the_workspace_would_refuse_is_refused_without_quoting_what_was_typed(
    typed_line: str, error_class: type[BackupProvisioningError], named: str
) -> None:
    with pytest.raises(BackupProvisioningError) as exc_info:
        backup_destination_for_create(
            BackupSetupRequest(
                backup_provider=BackupProvider.API_KEY,
                api_key_env_text=f"RESTIC_REPOSITORY=s3:https://s3.example.com/bucket\n{typed_line}\n",
            )
        )

    assert type(exc_info.value) is error_class
    assert named in str(exc_info.value)
    assert _TYPED_SECRET not in str(exc_info.value)


# this tests: IF the repository itself is typed in a form the workspace's `restic.env` cannot carry
# THEN: the form refuses it by the variable's name, and quotes nothing of the address
@pytest.mark.parametrize(
    "typed_repository", [f'" s3:https://{_TYPED_SECRET}@s3.example.com/bucket"', f"\"'s3:{_TYPED_SECRET}'\""]
)
def test_a_repository_the_workspace_would_refuse_is_refused(typed_repository: str) -> None:
    with pytest.raises(BackupProvisioningError, match="^RESTIC_REPOSITORY must be one line") as exc_info:
        backup_destination_for_create(
            BackupSetupRequest(
                backup_provider=BackupProvider.API_KEY, api_key_env_text=f"RESTIC_REPOSITORY={typed_repository}\n"
            )
        )

    assert _TYPED_SECRET not in str(exc_info.value)


def test_imbue_cloud_is_named_with_no_storage_whatever_the_account() -> None:
    destination = backup_destination_for_create(
        BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="owner@example.com")
    )

    assert destination == WorkspaceBackupDestinationRequest(
        destination=WorkspaceBackupDestination.IMBUE_CLOUD, imbue_cloud_storage=None, own_storage=None
    )


def test_the_file_is_written_whole_and_readable_by_its_owner_alone(tmp_path: Path) -> None:
    initial_data = build_workspace_initial_data(
        profile_snapshot=_ACCOUNT_PROFILE,
        timezone_name="Europe/Berlin",
        update_settings=_ACCOUNT_UPDATE_SETTINGS,
        backup_request=BackupSetupRequest(
            backup_provider=BackupProvider.API_KEY, api_key_env_text=_OWN_STORAGE_ENV_TEXT
        ),
    )

    path = write_initial_data_file(tmp_path, initial_data)

    assert path == tmp_path / INITIAL_DATA_FILE_NAME
    assert json.loads(path.read_text(encoding="utf-8")) == _contract_documents()["own_storage_backups"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
