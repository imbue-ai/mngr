"""The rules by which a workspace record is written when more than one client writes it.

A record has several writers: every desktop signed in to the account, and the
web client. Each of them holds a copy that can be a minute old, so a writer
never sends its copy. It sends a change, and these are the rules a change
follows:

1. A write is a change applied to the record as stored.
2. A write the connector refuses because the record moved is built again, from
   the same change and the record the refusal answered, a bounded number of
   times (``rebuilt_write.py``). What was built before the refusal is never
   sent again.
3. A field of the encrypted part is set or moved only by an action that
   means it (:class:`RecordSecretsActionKind`). No action removes backup
   credentials outright: the ones taken out of use move to
   ``restic_env_archived``, since each holds the only password that opens
   its repository.
4. ``FILL_MISSING``, the action of a periodic sync, sets a field the record
   lacks and leaves every field it has. It never carries the key a
   workspace's doorway signs its answers with: that key is set by
   ``SET_DOORWAY_ANSWER_KEY`` alone, by a client that knows what it is now.
5. Outside the encrypted part a change names the fields it changes, and the
   others keep what is stored.

The connector merges a write the same way for the fields a request leaves out
(``put_record`` in the connector's ``sync.py``), which is what rule 5 relies on
for the optional fields, among them ``backup_bucket``, which no answer carries.

Whether a client may write a record's encrypted part at all is the sealing rule
(:func:`is_record_part_sealable`): an account with no master password seals
under a key the connector can derive, so only the part of an Imbue Cloud
record, whose machine Imbue's operators can read anyway, is sealed for it
(``specs/master-password/spec.md``, section 5.3).

``apps/minds/frontend/record-write-cases.json`` holds the cases these rules are
tested against. It is a file of its own, in the front end, so that a TypeScript
implementation of the rules for the web client is tested against the same ones.
"""

from collections.abc import Callable
from collections.abc import Mapping
from enum import auto
from typing import Any
from typing import Final
from typing import assert_never

from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backup_env_store import repository_of_env
from imbue.minds.desktop_client.rebuilt_write import MovedCopy
from imbue.minds.desktop_client.rebuilt_write import WriteEnded
from imbue.minds.desktop_client.rebuilt_write import write_rebuilding_on_refusal
from imbue.minds.errors import StoredCopyKeptMovingError
from imbue.minds.errors import WorkspaceRecordChangeError
from imbue.minds.errors import WorkspaceRecordConflictError
from imbue.minds.errors import WorkspaceRecordPayloadTooNewError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

# The newest format of the encrypted part this app understands. Format 2 added
# ``host_access``; a payload without it is still written as format 1.
SUPPORTED_PAYLOAD_FORMAT: Final[int] = 2

RECORD_TOO_NEW_MESSAGE: Final[str] = (
    "This workspace was managed by a newer version of the app; update the app to manage it."
)

_FIRST_REVISION: Final[int] = 1
_HOST_ACCESS_PAYLOAD_FORMAT: Final[int] = 2

_BACKUP_CREDENTIALS_KEY: Final[str] = "restic_env"
# The credentials of the repositories a workspace used before, as a map from a
# repository's address (``repository_of_env``) to the text of its restic.env.
_ARCHIVED_BACKUP_CREDENTIALS_KEY: Final[str] = "restic_env_archived"
# The public half of the key the workspace's doorway signs its answers with, as an OpenSSH public key line
# with no comment. A client that reaches the doorway through the workspace's container checks answers against it.
_DOORWAY_ANSWER_KEY_KEY: Final[str] = "doorway_answer_key"

# The fields a request to the connector must carry, whether or not the change names them.
_REQUIRED_WIRE_FIELDS: Final[tuple[str, ...]] = ("host_id", "display_name", "provider_kind", "state")
_VALUE_OF_ABSENT_REQUIRED_FIELD: Final[Mapping[str, str]] = {
    "display_name": "",
    "provider_kind": "",
    "state": "active",
}


# The provider a leased machine's record names: this spelling alone, or followed by an underscore and the account.
_IMBUE_CLOUD_PROVIDER_KIND: Final[str] = "imbue_cloud"


class AccountKeyState(UpperCaseStrEnum):
    """Which key an account's blobs are sealed under."""

    # No master password: the default key, which the connector derives for the account's signed-in owner.
    DEFAULT = auto()
    # A master password: a random key only that password unwraps.
    PROTECTED = auto()


@pure
def is_imbue_cloud_provider_kind(provider_kind: str) -> bool:
    """Whether a record's provider is Imbue Cloud, in either spelling the connector writes on a leased machine's record."""
    return provider_kind == _IMBUE_CLOUD_PROVIDER_KIND or provider_kind.startswith(f"{_IMBUE_CLOUD_PROVIDER_KIND}_")


@pure
def is_record_part_sealable(key_state: AccountKeyState, provider_kind: str) -> bool:
    """Whether a client may seal a record's encrypted part: any record's with a master password, else an Imbue Cloud record's alone."""
    match key_state:
        case AccountKeyState.PROTECTED:
            return True
        case AccountKeyState.DEFAULT:
            return is_imbue_cloud_provider_kind(provider_kind)
        case _ as unreachable:
            assert_never(unreachable)


class RecordSecretsActionKind(UpperCaseStrEnum):
    """What a change does to a record's encrypted part."""

    SET_SSH_KEY = auto()
    SET_HOST_ACCESS = auto()
    SET_BACKUP_CREDENTIALS = auto()
    ARCHIVE_BACKUP_CREDENTIALS = auto()
    SET_DOORWAY_ANSWER_KEY = auto()
    FILL_MISSING = auto()


class RecordSecretsAction(FrozenModel):
    """One action on a record's encrypted part, with the values it carries."""

    action: RecordSecretsActionKind = Field(description="What the action does")
    restic_env: str | None = Field(default=None, description="The backup credentials, as the text of restic.env")
    restic_env_archived: dict[str, str] | None = Field(
        default=None,
        description=(
            "For FILL_MISSING: the credentials of repositories the workspace used before, as the text of "
            "each one's restic.env by its repository's address"
        ),
    )
    ssh_private_key: str | None = Field(default=None, description="The private key that opens the host")
    ssh_known_hosts: str | None = Field(default=None, description="known_hosts lines that pin the host's key")
    host_access: dict[str, Any] | None = Field(
        default=None, description="The per-host files and pins by which the host is reached, in its backend's layout"
    )
    doorway_answer_key: str | None = Field(
        default=None, description="The public half of the key the workspace's doorway signs its answers with"
    )


class RecordFieldsChange(FrozenModel):
    """The fields outside the encrypted part that a change names: exactly the ones given a value, null included."""

    host_id: str | None = Field(default=None, description="The machine the workspace runs on")
    display_name: str | None = Field(default=None, description="The workspace's name")
    color: str | None = Field(default=None, description="The workspace's accent colour")
    provider_kind: str | None = Field(default=None, description="The mngr provider instance name")
    hosting_device_id: str | None = Field(default=None, description="The install that hosts a local workspace")
    device_label: str | None = Field(default=None, description="That install's name")
    state: str | None = Field(default=None, description="'active' or 'destroyed'")
    restored_from_host_id: str | None = Field(default=None, description="The machine a restored workspace came from")
    backup_bucket: str | None = Field(default=None, description="Where the workspace's backups live")


class RecordChange(FrozenModel):
    """One change to a workspace record: the fields it names and the actions on the encrypted part."""

    fields: RecordFieldsChange = Field(default_factory=RecordFieldsChange, description="The named fields")
    secrets: tuple[RecordSecretsAction, ...] = Field(default=(), description="Actions on the encrypted part, in order")


class RecordWrite(FrozenModel):
    """The request one change makes of a stored record."""

    is_needed: bool = Field(description="False when the stored record already holds everything the change asks for")
    record: dict[str, Any] = Field(description="The fields to send, apart from the encrypted part")
    is_secrets_named: bool = Field(description="Whether the request carries the encrypted part")
    secrets: dict[str, Any] | None = Field(description="The encrypted part's contents, when the request carries it")


class RecordWriteRefusal(FrozenModel):
    """The connector refused a write because the record's revision had moved."""

    stored_record: dict[str, Any] = Field(description="The record as the connector now holds it")


class RecordWriteOutcome(FrozenModel):
    """How applying a change ended."""

    stored_record: dict[str, Any] | None = Field(
        description="The record after the last write, or as it stood when no write was needed"
    )
    is_stored_record_answered: bool = Field(
        description="Whether the connector answered that record, to a write or a refusal; False for the caller's own"
    )
    write_count: int = Field(description="How many writes the connector accepted: 0 or 1")


@pure
def _payload_format_of(secrets: Mapping[str, Any] | None) -> int:
    stamped = secrets.get("payload_format") if secrets is not None else None
    return stamped if isinstance(stamped, int) else 1


@pure
def _required_action_value(action: RecordSecretsAction, value: Any, name: str) -> Any:
    if value is None:
        raise WorkspaceRecordChangeError(f"{action.action.value} needs a value for {name}")
    return value


def _fill_if_lacking(payload: dict[str, Any], name: str, value: Any) -> None:
    if value is not None and payload.get(name) is None:
        payload[name] = value


def _set_if_given(payload: dict[str, Any], name: str, value: Any) -> None:
    if value is not None:
        payload[name] = value


def _archive_backup_credentials(payload: dict[str, Any], archived_by_repository: Mapping[str, str]) -> None:
    """Keep ``archived_by_repository`` in the payload's archive, each replacing an earlier entry of its repository."""
    if not archived_by_repository:
        return
    stored = payload.get(_ARCHIVED_BACKUP_CREDENTIALS_KEY)
    payload[_ARCHIVED_BACKUP_CREDENTIALS_KEY] = {
        **(stored if isinstance(stored, Mapping) else {}),
        **archived_by_repository,
    }


def _set_backup_credentials(payload: dict[str, Any], restic_env: str) -> None:
    """Put ``restic_env`` in use, archiving the credentials it replaces when they open another repository.

    Replaced credentials of the same repository are dropped: the new ones hold the same password.
    """
    replaced = payload.get(_BACKUP_CREDENTIALS_KEY)
    if isinstance(replaced, str) and repository_of_env(replaced) != repository_of_env(restic_env):
        _archive_backup_credentials(payload, {repository_of_env(replaced): replaced})
    payload[_BACKUP_CREDENTIALS_KEY] = restic_env


def _move_backup_credentials_to_the_archive(payload: dict[str, Any]) -> None:
    in_use = payload.get(_BACKUP_CREDENTIALS_KEY)
    if not isinstance(in_use, str):
        return
    _archive_backup_credentials(payload, {repository_of_env(in_use): in_use})
    del payload[_BACKUP_CREDENTIALS_KEY]


def _fill_backup_credentials(
    payload: dict[str, Any], restic_env: str | None, archived_by_repository: Mapping[str, str] | None
) -> None:
    """Fill the credentials in use, and each archived repository, where the payload holds none for that repository.

    Credentials whose repository the payload has archived are not put back in
    use: that repository was taken out of use, and a copy some device still
    holds must not bring it back.
    """
    stored_archive = payload.get(_ARCHIVED_BACKUP_CREDENTIALS_KEY)
    archived_repositories = set(stored_archive) if isinstance(stored_archive, Mapping) else set()
    if (
        restic_env is not None
        and payload.get(_BACKUP_CREDENTIALS_KEY) is None
        and repository_of_env(restic_env) not in archived_repositories
    ):
        payload[_BACKUP_CREDENTIALS_KEY] = restic_env
    _archive_backup_credentials(
        payload,
        {
            repository: text
            for repository, text in (archived_by_repository or {}).items()
            if repository not in archived_repositories
        },
    )


@pure
def apply_secrets_actions(
    stored_secrets: Mapping[str, Any] | None, actions: tuple[RecordSecretsAction, ...]
) -> dict[str, Any]:
    """The encrypted part after ``actions``, with every key the actions do not touch kept as stored.

    The format stamp is raised to what the result holds and never lowered, and
    is left as stored when the actions changed nothing.
    """
    stored = dict(stored_secrets) if stored_secrets is not None else {}
    payload = dict(stored)
    for action in actions:
        match action.action:
            case RecordSecretsActionKind.SET_BACKUP_CREDENTIALS:
                _set_backup_credentials(payload, _required_action_value(action, action.restic_env, "restic_env"))
            case RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS:
                _move_backup_credentials_to_the_archive(payload)
            case RecordSecretsActionKind.SET_SSH_KEY:
                payload["ssh_private_key"] = _required_action_value(action, action.ssh_private_key, "ssh_private_key")
                _set_if_given(payload, "ssh_known_hosts", action.ssh_known_hosts)
            case RecordSecretsActionKind.SET_HOST_ACCESS:
                payload["host_access"] = _required_action_value(action, action.host_access, "host_access")
                _set_if_given(payload, "ssh_private_key", action.ssh_private_key)
                _set_if_given(payload, "ssh_known_hosts", action.ssh_known_hosts)
            case RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY:
                # No action removes the key, so one that carries none, or an empty one, is refused.
                payload[_DOORWAY_ANSWER_KEY_KEY] = _required_action_value(
                    action, action.doorway_answer_key or None, _DOORWAY_ANSWER_KEY_KEY
                )
            case RecordSecretsActionKind.FILL_MISSING:
                _fill_backup_credentials(payload, action.restic_env, action.restic_env_archived)
                _fill_if_lacking(payload, "ssh_private_key", action.ssh_private_key)
                _fill_if_lacking(payload, "ssh_known_hosts", action.ssh_known_hosts)
                _fill_if_lacking(payload, "host_access", action.host_access)
            case _ as unreachable:
                assert_never(unreachable)
    if payload == stored:
        return stored
    needed_format = _HOST_ACCESS_PAYLOAD_FORMAT if payload.get("host_access") is not None else 1
    payload["payload_format"] = max(_payload_format_of(stored), needed_format)
    return payload


@pure
def plan_record_write(
    agent_id: str,
    # The record as the connector answered it, or None when the account has none for this workspace.
    stored_record: Mapping[str, Any] | None,
    # The stored record's encrypted part, decrypted, or None when it has none.
    stored_secrets: Mapping[str, Any] | None,
    change: RecordChange,
) -> RecordWrite:
    """The request that applies ``change`` to the stored record.

    Raises ``WorkspaceRecordTooNewError`` for a record whose format is above
    what this app knows, and its payload subclass for a change to an encrypted
    part whose format is.
    """
    stored_format = stored_record.get("record_format", 1) if stored_record is not None else 1
    if isinstance(stored_format, int) and stored_format > SUPPORTED_RECORD_FORMAT:
        raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
    if change.secrets and _payload_format_of(stored_secrets) > SUPPORTED_PAYLOAD_FORMAT:
        raise WorkspaceRecordPayloadTooNewError(RECORD_TOO_NEW_MESSAGE)

    named = change.fields.model_dump(include=set(change.fields.model_fields_set))
    stored = dict(stored_record) if stored_record is not None else {}
    changed = {name: value for name, value in named.items() if name not in stored or stored[name] != value}

    record: dict[str, Any] = {"agent_id": agent_id}
    for name in _REQUIRED_WIRE_FIELDS:
        if name in named:
            record[name] = named[name]
        elif name in stored:
            record[name] = stored[name]
        elif name in _VALUE_OF_ABSENT_REQUIRED_FIELD:
            record[name] = _VALUE_OF_ABSENT_REQUIRED_FIELD[name]
        else:
            raise WorkspaceRecordChangeError(f"A new record for {agent_id} needs a value for {name}")
    for name, value in changed.items():
        record[name] = value
    if stored_record is None:
        record["revision"] = _FIRST_REVISION
    else:
        record["revision"] = int(stored.get("revision", 0)) + 1
        if stored_format != 1:
            # A request without the field reads as format 1, which the connector
            # refuses for a record stored at a higher one.
            record["record_format"] = stored_format

    secrets = apply_secrets_actions(stored_secrets, change.secrets)
    is_secrets_named = secrets != (dict(stored_secrets) if stored_secrets is not None else {})
    return RecordWrite(
        is_needed=stored_record is None or bool(changed) or is_secrets_named,
        record=record,
        is_secrets_named=is_secrets_named,
        secrets=secrets if is_secrets_named else None,
    )


def _attempt_record_write(
    agent_id: str,
    change: RecordChange,
    read_secrets: Callable[[Mapping[str, Any]], Mapping[str, Any] | None],
    send_write: Callable[[RecordWrite], Mapping[str, Any] | RecordWriteRefusal],
    # The record the write is built on, and how many writes were refused before this one.
    current: dict[str, Any] | None,
    refusal_count: int,
) -> WriteEnded[RecordWriteOutcome] | MovedCopy[dict[str, Any] | None]:
    """Build one write of ``change`` on ``current`` and send it."""
    write = plan_record_write(agent_id, current, read_secrets(current) if current is not None else None, change)
    if not write.is_needed:
        return WriteEnded(
            result=RecordWriteOutcome(
                stored_record=current, is_stored_record_answered=refusal_count > 0, write_count=0
            )
        )
    answer = send_write(write)
    if isinstance(answer, RecordWriteRefusal):
        return MovedCopy(stored=answer.stored_record)
    return WriteEnded(
        result=RecordWriteOutcome(stored_record=dict(answer), is_stored_record_answered=True, write_count=1)
    )


def apply_record_change(
    agent_id: str,
    stored_record: Mapping[str, Any] | None,
    change: RecordChange,
    # Reads the encrypted part of a record the connector answered. Returns None for a record with none.
    read_secrets: Callable[[Mapping[str, Any]], Mapping[str, Any] | None],
    # Sends one request. Returns the record the connector stored, or its refusal.
    send_write: Callable[[RecordWrite], Mapping[str, Any] | RecordWriteRefusal],
) -> RecordWriteOutcome:
    """Apply ``change`` to the stored record, building the write again each time the connector refuses it.

    Raises ``WorkspaceRecordConflictError`` when the record is still moving
    after ``REWRITE_LIMIT`` rebuilt writes.
    """
    try:
        return write_rebuilding_on_refusal(
            dict(stored_record) if stored_record is not None else None,
            lambda current, refusal_count: _attempt_record_write(
                agent_id, change, read_secrets, send_write, current, refusal_count
            ),
        )
    except StoredCopyKeptMovingError as e:
        raise WorkspaceRecordConflictError(
            f"The record of {agent_id} kept changing while it was written; the change was not saved"
        ) from e
