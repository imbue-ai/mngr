"""Setting, changing, removing and entering an account's master password.

A master password is optional and per account (``specs/master-password/spec.md``).
An account with none seals under its default key, which the connector derives,
and an account with one under a random key that only the password unwraps.
Each operation here names one account and either completes or raises the
``MasterPasswordError`` that says why not:

- **Set** makes a new random key, seals what the account holds under it, and
  has the connector store the bundle and the blobs together.
- **Change** wraps the key this device holds under the new password, and
  replaces the stored bundle only while it is still the one that key came
  from. The old password is not asked for, and no blob changes.
- **Remove** seals every blob under the default key again and has the
  connector drop the bundle, which it does only for an account that holds
  nothing a master password alone may protect.
- **Unlock** unwraps the bundle the connector stores, which is not this
  device's mirror of it, so a password changed since the mirror was written
  unlocks at the first attempt.
- **Confirm a removal** follows the connector's answer that an account this
  device knows to have a master password has none. A device never follows
  that answer by itself (``WorkspaceRecordStore.reconcile_key_bundle``): the
  account's owner confirms it here, or sets a master password again instead.

A set and a removal fetch the default key from the connector for each request
they build, and never take it from what this run of the app remembers: a
rotation of the connector's secret replaces it.

The connector can derive an account's default key, so it could store a blob
of its own making under one. A set would seal such a blob under the new key,
and every device would then take it for what the master password protects.
So a set tries the default key only where a client seals under it, which is
the part of an Imbue Cloud record (``DefaultKeyForImbueCloudParts``), and
leaves any other blob that is under it as stored.

A change of key is one request to the connector (a rekey) that replaces the
bundle and every sealed blob together or changes nothing, built from the
connector's own listing of the account's sealed blobs. It names the key its
blobs are sealed under, and the connector refuses one whose key is not the
key it would leave the account with. No operation here leaves a sequence to
finish, and none writes this device's key files before the connector has
accepted what they hold.
"""

import json
from base64 import b64decode
from base64 import b64encode
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from typing import Final

from loguru import logger
from pydantic import Field
from pydantic import SecretStr
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import WrongPasswordOrCorruptDataError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import encrypt_secrets
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.imbue_common.secret_wrapping import normalize_password
from imbue.minds.desktop_client import dek_store
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_env_store import holds_own_storage_credentials
from imbue.minds.desktop_client.connections.data_types import ConnectionReplicaRecord
from imbue.minds.desktop_client.connections.primitives import CONNECTION_DOCUMENT_KIND
from imbue.minds.desktop_client.data_types import MasterPasswordRemovalBlocker
from imbue.minds.desktop_client.data_types import MasterPasswordRemovalBlockerKind
from imbue.minds.desktop_client.data_types import MasterPasswordState
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudDefaultKeyUnavailableCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyBundleChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyNotCurrentCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudMasterPasswordRequiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSealedBlobsChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import SealedBlobsCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SealedRecordBlobCliInfo
from imbue.minds.desktop_client.sealed_blob_binding import provider_kind_sealed_in
from imbue.minds.desktop_client.workspace_record_changes import is_imbue_cloud_provider_kind
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_DESTROYED
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import WorkspaceSecretsPayload
from imbue.minds.errors import AccountKeyLockedError
from imbue.minds.errors import AccountKeyNotCurrentError
from imbue.minds.errors import DamagedKeyBundleError
from imbue.minds.errors import DefaultKeyUnavailableError
from imbue.minds.errors import MasterPasswordAlreadySetError
from imbue.minds.errors import MasterPasswordNotSetError
from imbue.minds.errors import MasterPasswordRemovalBlockedError
from imbue.minds.errors import MasterPasswordRequestFailedError
from imbue.minds.errors import MasterPasswordTooShortError
from imbue.minds.errors import SealedBlobsKeptChangingError
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.errors import WrongMasterPasswordError

# The least a new master password may have, counted in Unicode code points of
# its normalized form. A shorter one set before this rule keeps unlocking until
# it is changed.
MIN_MASTER_PASSWORD_CODE_POINTS: Final[int] = 8

# How many times a rekey the connector refuses as built for a state the
# account has left is built again: its sealed blobs moved, or the default key
# it names was replaced, so the blobs are listed and the default key is read
# afresh.
REKEY_REBUILD_LIMIT: Final[int] = 3

_FIRST_KEY_EPOCH: Final[int] = 1


class MasterPasswordStatus(FrozenModel):
    """An account's master password as this device knows it."""

    state: MasterPasswordState = Field(description="Whether the account has one, and whether it was entered here")
    removal_blockers: tuple[MasterPasswordRemovalBlocker, ...] = Field(
        default=(), description="When SET: what stands in the way of removing it; empty when nothing does"
    )


class DefaultKeyForImbueCloudParts(FrozenModel):
    """An account's default key as a set may try it: on the part of an Imbue Cloud record, and on no other blob."""

    key: bytes = Field(description="The account's default key")
    workspace_ids_discovered_elsewhere: frozenset[str] = Field(
        description=(
            "The workspaces this device's own discovery places on a provider that is not Imbue Cloud, whose "
            "records are not taken as Imbue Cloud records whatever the connector's listing names them as"
        )
    )


@pure
def is_new_master_password_long_enough(password: str) -> bool:
    """Whether a password may be set as a new master password: it is counted in Unicode code points, in the form a key is derived from."""
    return len(normalize_password(password)) >= MIN_MASTER_PASSWORD_CODE_POINTS


def _opened_blob(encoded_blob: str, opening_keys: Sequence[bytes]) -> bytes | None:
    """What a sealed blob holds, or None when none of ``opening_keys`` opens it."""
    try:
        blob = b64decode(encoded_blob)
    except ValueError as e:
        logger.warning("Leaving a sealed blob that is not base64 as stored: {}", e)
        return None
    for key in opening_keys:
        try:
            return decrypt_secrets(key, blob)
        except SecretWrappingError as e:
            logger.trace("A sealed blob did not open with one of the keys tried: {}", e)
    return None


def _is_record_part_protected_material(
    # The provider the record's own field names.
    provider_kind: str,
    encoded_part: str,
    opening_keys: Sequence[bytes],
) -> bool:
    """Whether a record's encrypted part is one only a master password may protect.

    That is the part of a record that is not an Imbue Cloud record, by the
    record's own field or by the provider the part itself names, and the part
    of an Imbue Cloud record that holds backup credentials for storage of the
    user's own. The record's field is the connector's to answer, so a part
    that was sealed for a workspace on another provider stays protected
    material whatever that field says now. A part that none of
    ``opening_keys`` opens, or that does not read, is judged by the field
    alone.
    """
    if not is_imbue_cloud_provider_kind(provider_kind):
        return True
    plaintext = _opened_blob(encoded_part, opening_keys)
    if plaintext is None:
        return False
    try:
        raw = json.loads(plaintext)
    except ValueError:
        logger.warning(
            "Taking a record's encrypted part that is not JSON as holding nothing a master password protects"
        )
        return False
    if not isinstance(raw, dict):
        return False
    sealed_provider_kind = provider_kind_sealed_in(raw)
    if sealed_provider_kind is not None and not is_imbue_cloud_provider_kind(sealed_provider_kind):
        return True
    try:
        secrets = WorkspaceSecretsPayload.model_validate(raw)
    except ValidationError:
        logger.warning("Taking a record's encrypted part that does not read as holding no backup credentials")
        return False
    return holds_own_storage_credentials(secrets.restic_env, secrets.restic_env_archived)


def find_removal_blockers(
    blobs: SealedBlobsCliInfo,
    # The keys to try on a record's encrypted part, in order.
    opening_keys: Sequence[bytes],
    # The records that stand in the way, by workspace id, and the documents, by kind and id.
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """What, among an account's sealed blobs, only a master password may protect.

    That is every document's payload and every record's part that is
    protected material (:func:`_is_record_part_protected_material`),
    destroyed records included. The connector cannot read a part, so what a
    part itself says is a rule only a client keeps.
    """
    workspace_ids = tuple(
        record.workspace_id
        for record in blobs.records
        if _is_record_part_protected_material(record.provider_kind, record.encrypted_secrets, opening_keys)
    )
    document_keys = tuple((document.kind, document.doc_id) for document in blobs.documents)
    return workspace_ids, document_keys


def _is_sealed_for_no_provider_but_imbue_cloud(plaintext: bytes) -> bool:
    """Whether what a record's part holds names no provider other than Imbue Cloud as the one it was sealed for.

    A part from before parts named their records names none. What does not
    read as a part names nothing that can be judged, and is not one.
    """
    try:
        raw = json.loads(plaintext.decode("utf-8"))
    except ValueError:
        return False
    if not isinstance(raw, dict):
        return False
    sealed_provider_kind = provider_kind_sealed_in(raw)
    return sealed_provider_kind is None or is_imbue_cloud_provider_kind(sealed_provider_kind)


def _record_part_opened_with_default_key(
    record: SealedRecordBlobCliInfo, default_key: DefaultKeyForImbueCloudParts
) -> bytes | None:
    """What an Imbue Cloud record's part holds under the default key, or None for any part a client never seals under it.

    The listing's provider is the connector's to answer, so the record is
    also one this device's discovery does not place elsewhere, and the part
    itself names no other provider.
    """
    if (
        not is_imbue_cloud_provider_kind(record.provider_kind)
        or record.workspace_id in default_key.workspace_ids_discovered_elsewhere
    ):
        return None
    plaintext = _opened_blob(record.encrypted_secrets, (default_key.key,))
    if plaintext is None:
        return None
    if not _is_sealed_for_no_provider_but_imbue_cloud(plaintext):
        logger.warning(
            "Leaving the part of record {} as stored: it is under the default key and is not an Imbue Cloud workspace's",
            record.workspace_id,
        )
        return None
    return plaintext


def _sealed_under(new_key: bytes, plaintext: bytes | None) -> str | None:
    """What a sealed blob holds sealed under ``new_key``, or None for a blob that did not open."""
    return b64encode(encrypt_secrets(new_key, plaintext)).decode("ascii") if plaintext is not None else None


def _opened_record_part(
    record: SealedRecordBlobCliInfo,
    opening_keys: Sequence[bytes],
    default_key_for_imbue_cloud_parts: DefaultKeyForImbueCloudParts | None,
) -> bytes | None:
    plaintext = _opened_blob(record.encrypted_secrets, opening_keys)
    if plaintext is not None or default_key_for_imbue_cloud_parts is None:
        return plaintext
    return _record_part_opened_with_default_key(record, default_key_for_imbue_cloud_parts)


def build_rekey_request(
    blobs: SealedBlobsCliInfo,
    # The keys to try on each blob, in order.
    opening_keys: Sequence[bytes],
    # The default key to try on the part of an Imbue Cloud record that none of ``opening_keys`` opens, as a set does;
    # None to try none.
    default_key_for_imbue_cloud_parts: DefaultKeyForImbueCloudParts | None,
    new_key: bytes,
    # The wrapped key of the bundle the connector is expected to store; None when it is expected to store none.
    expected_wrapped_dek: str | None,
    # The bundle the account is to be left with; None to leave it with none.
    bundle: Mapping[str, object] | None,
) -> dict[str, Any]:
    """The rekey that seals every blob of ``blobs`` under ``new_key``, each row at the revision it was listed at.

    A blob that does not open is listed with no new blob, and the connector
    leaves it as stored: it was unreadable before and is unreadable after.
    So is a blob that only the default key opens, where a set does not try
    that key on it. What a blob holds is sealed again as it is, the row it
    names included.
    The request names ``new_key`` by its check value, as the key its blobs
    are sealed under.
    """
    return {
        "expected_wrapped_dek": expected_wrapped_dek,
        "bundle": dict(bundle) if bundle is not None else None,
        "records": [
            {
                "workspace_id": record.workspace_id,
                "revision": record.revision,
                "encrypted_secrets": _sealed_under(
                    new_key, _opened_record_part(record, opening_keys, default_key_for_imbue_cloud_parts)
                ),
            }
            for record in blobs.records
        ],
        "documents": [
            {
                "kind": document.kind,
                "doc_id": document.doc_id,
                "revision": document.revision,
                "encrypted_payload": _sealed_under(new_key, _opened_blob(document.encrypted_payload, opening_keys)),
            }
            for document in blobs.documents
        ],
        "sealing_key_check": b64encode(compute_key_check(new_key)).decode("ascii"),
    }


def _workspace_blocker(record: ReplicaRecord | None, workspace_id: str) -> MasterPasswordRemovalBlocker:
    return MasterPasswordRemovalBlocker(
        kind=MasterPasswordRemovalBlockerKind.WORKSPACE,
        id=workspace_id,
        name=(record.display_name if record is not None else "") or workspace_id,
        is_destroyed=record is not None and record.state == RECORD_STATE_DESTROYED,
    )


def _connection_blocker(connection: ConnectionReplicaRecord | None, doc_id: str) -> MasterPasswordRemovalBlocker:
    alias = connection.metadata.get("alias") if connection is not None else None
    return MasterPasswordRemovalBlocker(
        kind=MasterPasswordRemovalBlockerKind.CONNECTION,
        id=doc_id,
        name=alias if isinstance(alias, str) and alias else doc_id,
    )


def name_removal_blockers(
    record_store: WorkspaceRecordStore,
    user_id: str,
    workspace_ids: Sequence[str],
    document_keys: Sequence[tuple[str, str]],
) -> tuple[MasterPasswordRemovalBlocker, ...]:
    """What stands in the way of removing a master password, each named as this device's copy of it is named."""
    record_by_workspace_id = {record.agent_id: record for record in record_store.list_records(user_id)}
    connection_store = record_store.connection_store
    connection_by_doc_id = (
        {connection.doc_id: connection for connection in connection_store.list_connections(user_id)}
        if connection_store is not None
        else {}
    )
    connections = tuple(
        _connection_blocker(connection_by_doc_id.get(doc_id), doc_id)
        for kind, doc_id in document_keys
        if kind == CONNECTION_DOCUMENT_KIND
    )
    workspaces = tuple(
        _workspace_blocker(record_by_workspace_id.get(workspace_id), workspace_id) for workspace_id in workspace_ids
    )
    other_documents = tuple(
        MasterPasswordRemovalBlocker(
            kind=MasterPasswordRemovalBlockerKind.DOCUMENT, id=f"{kind}/{doc_id}", name=f"{kind}/{doc_id}"
        )
        for kind, doc_id in document_keys
        if kind != CONNECTION_DOCUMENT_KIND
    )
    return connections + workspaces + other_documents


def read_master_password_status(record_store: WorkspaceRecordStore, user_id: str) -> MasterPasswordStatus:
    """The account's master password as this device knows it, with no request to the connector.

    What stands in the way of a removal is read from this device's copies of
    the account's records and connections, which a sync pass keeps current,
    and judged as the removal judges the connector's listing
    (:func:`find_removal_blockers`). The removal itself asks the connector.
    """
    paths = record_store.paths
    if record_store.is_master_password_removal_unconfirmed(user_id):
        return MasterPasswordStatus(state=MasterPasswordState.REMOVED_ELSEWHERE)
    if not dek_store.is_master_password_set_for_account(paths, user_id):
        return MasterPasswordStatus(state=MasterPasswordState.NOT_SET)
    if dek_store.is_account_locked(paths, user_id):
        return MasterPasswordStatus(state=MasterPasswordState.LOCKED)
    connection_store = record_store.connection_store
    sealed_connection_ids = (
        tuple(
            connection.doc_id
            for connection in connection_store.list_connections(user_id)
            if connection.encrypted_payload is not None
        )
        if connection_store is not None
        else ()
    )
    held_key = record_store.readable_held_key(user_id)
    opening_keys = () if held_key is None else (held_key,)
    protected_workspace_ids = tuple(
        record.agent_id
        for record in record_store.list_records(user_id)
        if record.encrypted_secrets is not None
        and _is_record_part_protected_material(record.provider_kind, record.encrypted_secrets, opening_keys)
    )
    return MasterPasswordStatus(
        state=MasterPasswordState.SET,
        removal_blockers=name_removal_blockers(
            record_store,
            user_id,
            protected_workspace_ids,
            tuple((CONNECTION_DOCUMENT_KIND, doc_id) for doc_id in sealed_connection_ids),
        ),
    )


def _check_new_password(new_password: SecretStr) -> None:
    if not is_new_master_password_long_enough(new_password.get_secret_value()):
        raise MasterPasswordTooShortError(
            f"A master password has at least {MIN_MASTER_PASSWORD_CODE_POINTS} characters"
        )


def _cli_of(record_store: WorkspaceRecordStore) -> ImbueCloudCli:
    if record_store.cli is None:
        raise MasterPasswordRequestFailedError("Sync is not configured on this device")
    return record_store.cli


def _stored_bundle(cli: ImbueCloudCli, account_email: str) -> dict[str, Any] | None:
    try:
        return cli.sync_bundle_pull(account_email)
    except ImbueCloudCliError as e:
        raise MasterPasswordRequestFailedError(f"Could not read the account's key bundle: {e}") from e


def _wrapped_dek_of(stored_bundle: Mapping[str, object]) -> str:
    wrapped_dek = stored_bundle.get("wrapped_dek")
    if not isinstance(wrapped_dek, str):
        raise DamagedKeyBundleError("The account's stored key bundle holds no wrapped key")
    return wrapped_dek


def _default_key_fetched_now(record_store: WorkspaceRecordStore, user_id: str, account_email: str) -> bytes:
    """The account's default key as the connector answers it now, and never one this run of the app remembers."""
    try:
        return record_store.fetch_default_key_of_account(user_id, account_email)
    except ImbueCloudDefaultKeyUnavailableCliError as e:
        raise DefaultKeyUnavailableError(f"The account's default key is not available: {e}") from e
    except (ImbueCloudCliError, WorkspaceSyncError) as e:
        raise MasterPasswordRequestFailedError(f"Could not fetch the account's default key: {e}") from e


def _held_key_of_stored_bundle(
    record_store: WorkspaceRecordStore, user_id: str, account_email: str, stored_bundle: Mapping[str, object]
) -> bytes:
    """The key this device holds, once it is known to be the one ``stored_bundle`` wraps.

    Raises ``AccountKeyLockedError`` for a device that holds no key. For one
    whose key is not the bundle's, the device's check of its key is run, which
    drops the key, and ``AccountKeyNotCurrentError`` is raised.
    """
    held_key = record_store.readable_held_key(user_id)
    if held_key is None:
        raise AccountKeyLockedError("Enter the account's master password on this device first")
    mirror = dek_store.read_bundle_mirror(record_store.paths, user_id)
    mirror_wrapped_dek = mirror.get("wrapped_dek") if mirror is not None else None
    is_current = dek_store.is_held_key_current(
        held_key,
        held_wrapped_dek=mirror_wrapped_dek if isinstance(mirror_wrapped_dek, str) else None,
        stored_bundle=stored_bundle,
        default_key=None,
    )
    if not is_current:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise AccountKeyNotCurrentError(
            "The account's master password was set again on another device; enter it on this device"
        )
    return held_key


def _rekey_until_accepted(
    cli: ImbueCloudCli,
    account_email: str,
    # Answers the account's default key, read when a request is built.
    read_default_key: Callable[[], bytes],
    # Builds the rekey for a listing of the account's sealed blobs and that default key, or raises the refusal
    # the listing calls for.
    build_request: Callable[[SealedBlobsCliInfo, bytes], Mapping[str, Any]],
    # The default key the accepted rekey was built with.
) -> bytes:
    """Send a rekey built from the account's sealed blobs, building it again each time it was built for a state the account has left.

    That is a request whose listing the account's sealed blobs have moved
    from, and one that names a key other than the key the rekey would leave
    the account with: the default key of a removal, where a rotation of the
    connector's secret replaced it after it was read. Each new request reads
    the default key and lists the blobs afresh, so a set opens the blobs
    with, and a removal seals them under, the default key the connector
    answers when that request is built.

    After ``REKEY_REBUILD_LIMIT`` rebuilt requests, raises
    ``AccountKeyNotCurrentError`` when the last one was refused for its key,
    and ``SealedBlobsKeptChangingError`` when for its listing. The other
    typed refusals of the rekey are the caller's to word.
    """
    refusals: list[ImbueCloudCliError] = []
    for _attempt_idx in range(REKEY_REBUILD_LIMIT + 1):
        default_key = read_default_key()
        blobs = cli.sync_sealed_blobs(account_email)
        rekey_request = build_request(blobs, default_key)
        try:
            cli.sync_rekey(account_email, rekey_request)
        except (ImbueCloudSealedBlobsChangedCliError, ImbueCloudKeyNotCurrentCliError) as e:
            logger.info(
                "The rekey of {} was built for a state the account has left; building it again: {}", account_email, e
            )
            refusals.append(e)
            continue
        return default_key
    if isinstance(refusals[-1], ImbueCloudKeyNotCurrentCliError):
        raise AccountKeyNotCurrentError(
            "The account's key was replaced while this was being done; nothing was changed. Try again."
        ) from refusals[-1]
    raise SealedBlobsKeptChangingError(
        "The account's records kept changing while its key was being changed; nothing was changed"
    ) from refusals[-1]


def _key_of_master_password_known_here(record_store: WorkspaceRecordStore, user_id: str) -> bytes | None:
    """The key of the master password this device knows the account to have, where it holds it; else None.

    Read from the device's key files and not from what its last check of the
    key found: a run of the app that has made no check yet knows of no
    removal, and holds the key all the same.
    """
    if not dek_store.is_master_password_set_for_account(record_store.paths, user_id):
        return None
    return record_store.readable_held_key(user_id)


def _default_key_for_imbue_cloud_parts(
    record_store: WorkspaceRecordStore, blobs: SealedBlobsCliInfo, default_key: bytes
) -> DefaultKeyForImbueCloudParts:
    """The default key as a set may try it on a listing, with the listed workspaces this device's discovery places elsewhere."""
    discovered_provider_kind_by_workspace_id = {
        record.workspace_id: record_store.discovered_provider_kind(record.workspace_id) for record in blobs.records
    }
    return DefaultKeyForImbueCloudParts(
        key=default_key,
        workspace_ids_discovered_elsewhere=frozenset(
            workspace_id
            for workspace_id, provider_kind in discovered_provider_kind_by_workspace_id.items()
            if provider_kind is not None and not is_imbue_cloud_provider_kind(provider_kind)
        ),
    )


def set_master_password(
    record_store: WorkspaceRecordStore,
    resolver: BackendResolverInterface,
    user_id: str,
    account_email: str,
    new_password: SecretStr,
) -> None:
    """Give an account that has no master password one: a new random key, wrapped under it.

    The parts of the account's Imbue Cloud records, which are what it had
    sealed under its default key, are sealed again under the new key in the
    same request. The default key they are opened with is fetched from the
    connector for each request the set builds: one a rotation of its secret
    replaced would open none of them, and each would be left under the
    default key. Afterwards this device holds the new key, and writes the
    encrypted part of the records the default state excluded.

    A device that still holds the key of a master password the connector no
    longer stores tries that key on every blob, so that setting one again
    keeps what the account had sealed under the one before.
    """
    _check_new_password(new_password)
    cli = _cli_of(record_store)
    if _stored_bundle(cli, account_email) is not None:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise MasterPasswordAlreadySetError("This account already has a master password")
    new_key = generate_dek()
    bundle = dek_store.wrap_dek_to_bundle_json(new_key, new_password, key_epoch=_FIRST_KEY_EPOCH)
    # The connector stores no bundle, so a key held for a master password is one it no longer stores.
    kept_key = _key_of_master_password_known_here(record_store, user_id)
    try:
        _rekey_until_accepted(
            cli,
            account_email,
            lambda: _default_key_fetched_now(record_store, user_id, account_email),
            lambda blobs, default_key_now: build_rekey_request(
                blobs,
                opening_keys=() if kept_key is None else (kept_key,),
                default_key_for_imbue_cloud_parts=_default_key_for_imbue_cloud_parts(
                    record_store, blobs, default_key_now
                ),
                new_key=new_key,
                expected_wrapped_dek=None,
                bundle=bundle,
            ),
        )
    except ImbueCloudKeyBundleChangedCliError as e:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise MasterPasswordAlreadySetError("A master password was set for this account on another device") from e
    except ImbueCloudCliError as e:
        raise MasterPasswordRequestFailedError(f"Could not set the master password: {e}") from e
    record_store.hold_account_key(user_id, new_key, bundle)
    record_store.pull(user_id, account_email)
    record_store.push_all_secrets(user_id, account_email, resolver)


def change_master_password(
    record_store: WorkspaceRecordStore, user_id: str, account_email: str, new_password: SecretStr
) -> None:
    """Wrap the key this device holds under a new password, without asking for the old one.

    The account's other devices that hold the key keep it: the new bundle
    carries the same key check value, so none of them is asked for the new
    password.
    """
    _check_new_password(new_password)
    cli = _cli_of(record_store)
    stored_bundle = _stored_bundle(cli, account_email)
    if stored_bundle is None:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise MasterPasswordNotSetError("This account has no master password to change")
    held_key = _held_key_of_stored_bundle(record_store, user_id, account_email, stored_bundle)
    stored_key_epoch = stored_bundle.get("key_epoch")
    bundle = dek_store.wrap_dek_to_bundle_json(
        held_key,
        new_password,
        key_epoch=stored_key_epoch if isinstance(stored_key_epoch, int) else _FIRST_KEY_EPOCH,
    )
    try:
        cli.sync_bundle_push(account_email, bundle, expected_wrapped_dek=_wrapped_dek_of(stored_bundle))
    except ImbueCloudKeyBundleChangedCliError as e:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise AccountKeyNotCurrentError("The account's master password was changed on another device meanwhile") from e
    except ImbueCloudCliError as e:
        raise MasterPasswordRequestFailedError(f"Could not change the master password: {e}") from e
    record_store.hold_account_key(user_id, held_key, bundle)


def _build_removal_rekey(
    blobs: SealedBlobsCliInfo, held_key: bytes, default_key: bytes, expected_wrapped_dek: str
) -> dict[str, Any]:
    """The rekey that leaves the account with no bundle, sealing its blobs under its default key.

    Raises ``MasterPasswordRemovalBlockedError`` when the listing holds
    anything only a master password may protect, so that nothing is sent.
    """
    workspace_ids, document_keys = find_removal_blockers(blobs, (held_key,))
    if workspace_ids or document_keys:
        raise MasterPasswordRemovalBlockedError(workspace_ids, document_keys)
    return build_rekey_request(
        blobs,
        opening_keys=(held_key,),
        default_key_for_imbue_cloud_parts=None,
        new_key=default_key,
        expected_wrapped_dek=expected_wrapped_dek,
        bundle=None,
    )


def remove_master_password(record_store: WorkspaceRecordStore, user_id: str, account_email: str) -> None:
    """Leave an account with no master password, sealing what it holds under its default key again.

    The default key the blobs are sealed under is fetched from the connector
    for each request the removal builds. One the connector refuses for that
    key, which a rotation of its secret replaced meanwhile, is built again
    under the key fetched again.

    Raises ``MasterPasswordRemovalBlockedError``, naming what stands in the
    way, while the account holds anything only a master password may protect,
    and ``AccountKeyNotCurrentError`` when the default key was still not the
    current one after every rebuilt request.
    """
    cli = _cli_of(record_store)
    stored_bundle = _stored_bundle(cli, account_email)
    if stored_bundle is None:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise MasterPasswordNotSetError("This account has no master password to remove")
    held_key = _held_key_of_stored_bundle(record_store, user_id, account_email, stored_bundle)
    expected_wrapped_dek = _wrapped_dek_of(stored_bundle)
    try:
        default_key = _rekey_until_accepted(
            cli,
            account_email,
            lambda: _default_key_fetched_now(record_store, user_id, account_email),
            lambda blobs, default_key_now: _build_removal_rekey(
                blobs, held_key=held_key, default_key=default_key_now, expected_wrapped_dek=expected_wrapped_dek
            ),
        )
    except ImbueCloudMasterPasswordRequiredCliError as e:
        raise MasterPasswordRemovalBlockedError(e.workspace_ids, e.document_keys) from e
    except ImbueCloudKeyBundleChangedCliError as e:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise AccountKeyNotCurrentError("The account's master password was changed on another device meanwhile") from e
    except ImbueCloudCliError as e:
        raise MasterPasswordRequestFailedError(f"Could not remove the master password: {e}") from e
    record_store.hold_account_key(user_id, default_key, None)
    record_store.pull(user_id, account_email)


def confirm_master_password_removal(record_store: WorkspaceRecordStore, user_id: str, account_email: str) -> None:
    """Follow the connector's answer that the account has no master password, on the word of the account's owner.

    This device then drops the key and the mirror it kept and holds the
    account's default key, under which it seals the keys of the account's
    Imbue Cloud workspaces. Where the connector stores a bundle after all,
    the device follows that bundle instead, and nothing is dropped that the
    bundle's key is.
    """
    cli = _cli_of(record_store)
    if _stored_bundle(cli, account_email) is not None:
        record_store.reconcile_key_bundle(user_id, account_email)
        return
    default_key = _default_key_fetched_now(record_store, user_id, account_email)
    record_store.hold_account_key(user_id, default_key, None)
    record_store.pull(user_id, account_email)


def _store_missing_key_check(
    record_store: WorkspaceRecordStore,
    cli: ImbueCloudCli,
    user_id: str,
    account_email: str,
    stored_bundle: Mapping[str, object],
    unwrapped_key: bytes,
) -> None:
    """Store a bundle that carries no key check value again with the value added, while it is still the stored one.

    Only a client that has just unwrapped a bundle knows that its key is the
    bundle's. A push that fails leaves the unlock as it stands, and the next
    client to unlock adds the value.
    """
    bundle_with_check = dek_store.bundle_with_key_check(stored_bundle, unwrapped_key)
    try:
        cli.sync_bundle_push(account_email, bundle_with_check, expected_wrapped_dek=_wrapped_dek_of(stored_bundle))
    except ImbueCloudCliError as e:
        logger.warning("Could not add the key check value to the bundle of account {}: {}", user_id[:8], e)
        return
    record_store.hold_account_key(user_id, unwrapped_key, bundle_with_check)


def unlock_with_master_password(
    record_store: WorkspaceRecordStore, user_id: str, account_email: str, password: SecretStr
) -> None:
    """Unwrap the bundle the connector stores for the account and keep its key on this device."""
    cli = _cli_of(record_store)
    stored_bundle = _stored_bundle(cli, account_email)
    if stored_bundle is None:
        record_store.reconcile_key_bundle(user_id, account_email)
        raise MasterPasswordNotSetError("This account has no master password")
    try:
        unwrapped_key = dek_store.unwrap_bundle_json(stored_bundle, password)
    except WrongPasswordOrCorruptDataError as e:
        raise WrongMasterPasswordError("That is not the account's master password") from e
    except SecretWrappingError as e:
        raise DamagedKeyBundleError(f"The account's stored key bundle cannot be read: {e}") from e
    record_store.hold_account_key(user_id, unwrapped_key, stored_bundle)
    if dek_store.key_check_of_bundle(stored_bundle) is None:
        _store_missing_key_check(record_store, cli, user_id, account_email, stored_bundle, unwrapped_key)
