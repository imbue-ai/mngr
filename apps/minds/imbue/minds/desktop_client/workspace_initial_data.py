"""The document a new workspace is handed when it is created, as a cloud machine is handed its user data.

A create leaves one JSON file in the new machine's host directory, ``initial_data.json``, and the workspace's
boot applies it before any of its services run: the profile snapshot, the timezone, the update settings, and
where its backups go. Each part has the shape of the request of the workspace route that writes the same thing
(``PUT /api/workspace/profile``, ``.../timezone``, ``.../update/settings`` and ``.../backups/destination``), and
a part that is left out writes nothing. Nothing is left for a client to finish once the create has ended.

``mngr create`` uploads the file with the create's other uploads. The repository's password is never in it: the
workspace makes its own. Storage of the user's own is carried as they typed it. Imbue Cloud storage is not known
when the document is built, since the connector issues a repository only for a workspace that exists: this app
supplies it once the create has written the workspace's record (``backup_storage_supply``).

``workspace_initial_data_contract.json``, beside this module, holds the documents this module builds for one
set of inputs, and this module's tests hold it to them. It is published here for the template to vendor, as it
vendors the profile snapshot's contract: the template's tests apply each of its documents with the template's
reader, and a release test (``test_workspace_routes_alignment.py``) holds the template's copy equal to this one.
"""

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from typing import assert_never

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backup_env_store import parse_restic_env
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestinationRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceOwnStorage
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import ResticPasswordNotAllowedError
from imbue.minds.mngr_settings.provider_blocks import WORKSPACE_HOST_DIR
from imbue.minds.primitives import BackupProvider

INITIAL_DATA_FILE_NAME: Final[str] = "initial_data.json"
INITIAL_DATA_SCHEMA: Final[int] = 1
# Every provider block this app writes keeps a machine's host directory at ``WORKSPACE_HOST_DIR``, which is
# where the workspace's boot looks for the document.
INITIAL_DATA_REMOTE_PATH: Final[str] = f"{WORKSPACE_HOST_DIR}/{INITIAL_DATA_FILE_NAME}"
# The document can hold the credentials of the user's own storage.
_INITIAL_DATA_FILE_MODE: Final[int] = 0o600

_REPOSITORY_VARIABLE: Final[str] = "RESTIC_REPOSITORY"
# What the workspace refuses among the variables of the user's own storage, as its ``workspace_backup_setup``
# checks a destination: the password in each form restic reads one, the repository named by a file, a name that
# is no variable's, and a value its ``restic.env`` cannot carry on one line as it is.
_PASSWORD_VARIABLES: Final[frozenset[str]] = frozenset(
    {"RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"}
)
_REPOSITORY_FILE_VARIABLE: Final[str] = "RESTIC_REPOSITORY_FILE"
_VARIABLE_NAME: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_QUOTES: Final[tuple[str, ...]] = ('"', "'")


class InitialDataTimezone(FrozenModel):
    """The timezone a new workspace starts in, which it records only where it has none."""

    zone: str = Field(description="An IANA timezone name")


class InitialDataUpdateSettings(FrozenModel):
    """The update settings a new workspace starts with: the account's, and where this app reads releases from.

    The workspace's own answers (``is_auto_update_enabled_here`` and its own hours) are left out: a workspace
    that was just created has none.
    """

    channel: str = Field(description="The release channel the workspace follows")
    feed_base_url: str = Field(description="Where that channel's file is read from; '' where none is published")
    is_auto_update_enabled: bool = Field(description="Whether the account's workspaces arm their own updates")
    window_start_hour: int = Field(description="The hour of the owner's day an armed update may start from")
    window_end_hour: int = Field(description="The hour it may no longer start at")


class WorkspaceInitialData(FrozenModel):
    """What a new workspace is handed: each part as its route takes it, or None to write nothing."""

    profile: dict[str, object] | None = Field(description="The profile snapshot, whole")
    timezone: InitialDataTimezone | None = Field(description="The creating computer's timezone")
    update_settings: InitialDataUpdateSettings | None = Field(description="The account's update settings")
    backups: WorkspaceBackupDestinationRequest | None = Field(description="Where the workspace's backups go")


@pure
def _is_value_the_workspace_takes(value: str) -> bool:
    is_quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in _QUOTES
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # Half of a surrogate pair, which a request can carry and a file cannot.
        return False
    return (
        bool(value)
        and value == value.strip()
        and not is_quoted
        and value.splitlines() == [value]
        and "\0" not in value
    )


@pure
def _checked_own_storage(typed_env: Mapping[str, str]) -> WorkspaceOwnStorage:
    """The user's own storage as the workspace takes it. Raises for what the workspace would refuse.

    No refusal quotes a value, and a name is quoted only once it is known to be a variable's: a line typed
    ``NAME: value`` is read as a name that holds the value.
    """
    for name in typed_env:
        if name in _PASSWORD_VARIABLES:
            raise ResticPasswordNotAllowedError(
                f"{name} must not be set for backups to your own storage: each workspace makes its own password."
            )
        if name == _REPOSITORY_FILE_VARIABLE:
            raise BackupProvisioningError(
                f"{name} must not be set for backups to your own storage: name the repository with "
                f"{_REPOSITORY_VARIABLE}."
            )
        if _VARIABLE_NAME.fullmatch(name) is None:
            raise BackupProvisioningError(
                "A line of the env block has a name that is not the name of an environment variable. Write each "
                "line as NAME=value."
            )
    if not typed_env.get(_REPOSITORY_VARIABLE, ""):
        raise BackupProvisioningError(
            f"Backups to your own storage need {_REPOSITORY_VARIABLE} to be set in the env block."
        )
    for name, value in typed_env.items():
        if not _is_value_the_workspace_takes(value):
            raise BackupProvisioningError(
                f"{name} must be one line that is not empty, does not start or end with a space, and is not quoted."
            )
    return WorkspaceOwnStorage(
        repository=typed_env[_REPOSITORY_VARIABLE],
        backend_env={name: value for name, value in typed_env.items() if name != _REPOSITORY_VARIABLE},
    )


@pure
def backup_destination_for_create(backup_request: BackupSetupRequest) -> WorkspaceBackupDestinationRequest:
    """Where a create's backup choice sends the new workspace's backups, with the storage this app holds for it.

    Imbue Cloud is named with no storage (see the module docstring). Storage of the user's own is the
    repository and the variables they typed. Raises ``ResticPasswordNotAllowedError`` when a password is among
    those variables, and ``BackupProvisioningError`` when they name no repository or hold anything else the
    workspace would refuse.
    """
    match backup_request.backup_provider:
        case BackupProvider.CONFIGURE_LATER:
            return WorkspaceBackupDestinationRequest(
                destination=WorkspaceBackupDestination.NONE, imbue_cloud_storage=None, own_storage=None
            )
        case BackupProvider.IMBUE_CLOUD:
            return WorkspaceBackupDestinationRequest(
                destination=WorkspaceBackupDestination.IMBUE_CLOUD, imbue_cloud_storage=None, own_storage=None
            )
        case BackupProvider.API_KEY:
            return WorkspaceBackupDestinationRequest(
                destination=WorkspaceBackupDestination.OWN_STORAGE,
                imbue_cloud_storage=None,
                own_storage=_checked_own_storage(parse_restic_env(backup_request.api_key_env_text)),
            )
        case _ as unreachable:
            assert_never(unreachable)


@pure
def build_workspace_initial_data(
    *,
    # The profile snapshot document, as ``build_profile_snapshot_document`` builds it.
    profile_snapshot: Mapping[str, object],
    # The creating computer's IANA timezone; '' when it could not be determined, which hands over none.
    timezone_name: str,
    # None hands over none, and the workspace is given its update settings when a window first opens it.
    update_settings: InitialDataUpdateSettings | None,
    # The create's backup choice; None for a create that made none, which says nothing of backups.
    backup_request: BackupSetupRequest | None,
) -> WorkspaceInitialData:
    """The initial data of one create. Raises what ``backup_destination_for_create`` raises."""
    return WorkspaceInitialData(
        profile=dict(profile_snapshot),
        timezone=InitialDataTimezone(zone=timezone_name) if timezone_name else None,
        update_settings=update_settings,
        backups=backup_destination_for_create(backup_request) if backup_request is not None else None,
    )


@pure
def initial_data_document(initial_data: WorkspaceInitialData) -> dict[str, object]:
    """The document as it is written: its schema, and each part there is. A part left out writes nothing."""
    document: dict[str, object] = {"schema": INITIAL_DATA_SCHEMA}
    if initial_data.profile is not None:
        document["profile"] = initial_data.profile
    if initial_data.timezone is not None:
        document["timezone"] = initial_data.timezone.model_dump(mode="json")
    if initial_data.update_settings is not None:
        document["update_settings"] = initial_data.update_settings.model_dump(mode="json")
    if initial_data.backups is not None:
        # Storage this app does not hold is left out, not sent as null, as the contract's documents leave it out.
        document["backups"] = initial_data.backups.model_dump(mode="json", exclude_none=True)
    return document


@pure
def initial_data_upload_spec(local_path: Path) -> str:
    """What ``mngr create --upload-file`` is given for the document at ``local_path``: where it goes on the
    machine, and the mode it is written with there, since a provider that provisions by upload would
    otherwise leave it readable by every user of the machine until the workspace's boot deletes it."""
    return f"{local_path}:{INITIAL_DATA_REMOTE_PATH}:{_INITIAL_DATA_FILE_MODE:04o}"


def write_initial_data_file(directory: Path, initial_data: WorkspaceInitialData) -> Path:
    """Write the document into ``directory`` for ``mngr create`` to upload, readable by its owner alone."""
    path = directory / INITIAL_DATA_FILE_NAME
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _INITIAL_DATA_FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(initial_data_document(initial_data), handle, indent=2)
    return path
