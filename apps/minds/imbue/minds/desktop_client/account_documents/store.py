"""Generic local replica + sync engine for one kind of account document.

The abstract base every account-document client builds on: one replica file
per account under a kind-specific directory, dirty rows that win until pushed,
tombstones that delete the local row once it is clean, and a too-new gate that
keeps this app from rewriting a document a newer app wrote. ``ConnectionStore``
layers the connection-specific machinery (payload encryption, validation
rollback, materialization) on top; ``AccountSettingsStore`` is a second,
thinner client.

A document has several writers: every desktop signed in to the account, and
for some kinds the web client. A push follows the rules a workspace record's
write follows (``workspace_record_changes.py``):

1. A row owes the connector the metadata keys this device changed
   (``dirty_metadata_keys``), not its whole copy.
2. A push the connector refuses because the document moved is built again on
   the document the refusal answered: that document's metadata, with the keys
   the row owes. It is built again a bounded number of times
   (``rebuilt_write.py``), and what was built before a refusal is never sent
   again. A rebuilt push that would change nothing is not sent.
3. The payload is replaced only by a push that means to
   (``_is_payload_included_on_push``), and a removal another device made
   stands over a change made here.

``frontend/document-rewrite-cases.json`` holds the exchanges these rules are
tested against, with the web's writer of the settings document.

Subclasses configure the kind, the replica location, and the record type, and
may tighten the policy hooks (what counts as too new, which dirty rows a sync
pass must leave alone, what happens to a clean row the server no longer
holds). Thread-safe via one internal lock; CLI calls happen outside the lock
so a slow connector round-trip never blocks readers.
"""

import json
import threading
from abc import ABC
from abc import abstractmethod
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from typing import Generic

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.account_documents.data_types import DOCUMENT_STATE_ACTIVE
from imbue.minds.desktop_client.account_documents.data_types import DOCUMENT_STATE_DELETED
from imbue.minds.desktop_client.account_documents.data_types import DocumentPullOutcome
from imbue.minds.desktop_client.account_documents.data_types import RecordT
from imbue.minds.desktop_client.account_documents.data_types import dirty_metadata_keys_with
from imbue.minds.desktop_client.account_documents.data_types import document_record_from_wire
from imbue.minds.desktop_client.account_documents.data_types import metadata_built_on
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyNotCurrentCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudRecordFormatTooNewCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSyncConflictCliError
from imbue.minds.desktop_client.rebuilt_write import MovedCopy
from imbue.minds.desktop_client.rebuilt_write import WriteEnded
from imbue.minds.desktop_client.rebuilt_write import write_rebuilding_on_refusal
from imbue.minds.errors import AccountDocumentConflictError
from imbue.minds.errors import AccountDocumentRemovedElsewhereError
from imbue.minds.errors import AccountDocumentTooNewError
from imbue.minds.errors import StoredCopyKeptMovingError
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_DOCUMENT_FORMAT

# The directory under the data dir holding every kind's replicas, one subdirectory per kind.
ACCOUNT_DOCUMENTS_DIRNAME: Final[str] = "account_documents"


class AccountDocumentStore(MutableModel, ABC, Generic[RecordT]):
    """Owns one document kind's per-account replica files and every push/pull of its documents."""

    cli: ImbueCloudCli | None = Field(default=None, frozen=True, description="Transport; None disables pushes/pulls")
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _records_by_user_id: dict[str, dict[str, RecordT]] = PrivateAttr(default_factory=dict)
    _is_loaded: bool = PrivateAttr(default=False)

    # Kind configuration
    @abstractmethod
    def _document_kind(self) -> str:
        """The account-document kind this store's documents are stored under."""

    @abstractmethod
    def _replica_dir(self) -> Path:
        """The directory holding one ``<user_id>.json`` replica file per account."""

    @abstractmethod
    def _file_entries_key(self) -> str:
        """The key the replica file's record list is stored under."""

    @abstractmethod
    def _record_type(self) -> type[RecordT]:
        """The replica row type, parsed from file entries and wire documents."""

    @abstractmethod
    def _too_new_error(self) -> AccountDocumentTooNewError:
        """The kind's error for a write refused because a newer app wrote the document."""

    @abstractmethod
    def _removed_elsewhere_error(self) -> AccountDocumentRemovedElsewhereError:
        """The kind's error for a push that would resurrect a tombstone another device wrote."""

    # Policy hooks
    def _is_record_too_new(self, record: RecordT) -> bool:
        """Whether this app must treat the document as read-only (written by a newer app version)."""
        return record.document_format > SUPPORTED_DOCUMENT_FORMAT

    def _is_dirty_push_deferred(self, record: RecordT) -> bool:
        """Whether a sync pass must leave this dirty row for its own route to push."""
        return False

    def _is_pull_update_blocked(self, local: RecordT) -> bool:
        """Whether a pull must leave this row exactly as it is (a route is mid-change on it)."""
        return False

    def _on_pull_left_unmatched(self, record: RecordT) -> RecordT | None:
        """What becomes of a clean local row the reached server holds no document for; None deletes it."""
        return None

    def _is_payload_included_on_push(self, record: RecordT) -> bool:
        """Whether a push of this row carries the payload member.

        The connector keeps the payload it stores when a push leaves the
        member out, replaces it with the one a push carries, and clears it
        on an explicit null.
        """
        return True

    def _sealing_key_check_of(self, user_id: str, record: RecordT) -> str | None:
        """The check value (base64) of the key the record's payload is sealed under; None when it is not known."""
        return None

    def _on_key_not_current(self, user_id: str, account_email: str) -> None:
        """Called when the connector refuses a push for naming a key that is not the account's."""

    def _row_once_acknowledged(self, acked: RecordT) -> RecordT:
        """The row to keep for a record the connector acknowledged: without what only an unpushed row needs."""
        return acked

    # Replica persistence
    def _replica_path(self, user_id: str) -> Path:
        return self._replica_dir() / f"{user_id}.json"

    def _load_unlocked(self) -> None:
        if self._is_loaded:
            return
        self._records_by_user_id = {}
        replica_dir = self._replica_dir()
        entries_key = self._file_entries_key()
        if replica_dir.is_dir():
            for path in sorted(replica_dir.glob("*.json")):
                user_id = path.stem
                try:
                    raw = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError) as e:
                    logger.warning("Ignoring unreadable {} replica {}: {}", self._document_kind(), path, e)
                    continue
                entries = raw.get(entries_key, []) if isinstance(raw, dict) else None
                if not isinstance(entries, list):
                    logger.warning(
                        "Ignoring {} replica {} without a {} list", self._document_kind(), path, entries_key
                    )
                    continue
                by_doc_id: dict[str, RecordT] = {}
                for entry in entries:
                    if not isinstance(entry, dict):
                        logger.warning(
                            "Skipping a {} replica entry in {} that is not an object: {!r}",
                            self._document_kind(),
                            path,
                            entry,
                        )
                        continue
                    try:
                        record = self._record_type().model_validate(entry)
                    except ValueError as e:
                        logger.warning("Skipping malformed {} record in {}: {}", self._document_kind(), path, e)
                        continue
                    by_doc_id[record.doc_id] = record
                self._records_by_user_id[user_id] = by_doc_id
        self._is_loaded = True

    def _save_unlocked(self, user_id: str) -> None:
        path = self._replica_path(user_id)
        by_doc_id = self._records_by_user_id.get(user_id, {})
        payload = {self._file_entries_key(): [record.model_dump(mode="json") for record in by_doc_id.values()]}
        atomic_write(path, json.dumps(payload, indent=2))

    def _set_record_unlocked(self, user_id: str, record: RecordT) -> None:
        self._load_unlocked()
        self._records_by_user_id.setdefault(user_id, {})[record.doc_id] = record
        self._save_unlocked(user_id)

    def _change_metadata_unlocked(self, user_id: str, doc_id: str, value_by_key: Mapping[str, object]) -> None:
        """Set the named metadata keys (creating the document when absent), make it active, and owe them a push.

        Every other key keeps the value the row holds. Raises the kind's
        too-new error for a document a newer app wrote, which this app must
        not rewrite.
        """
        self._load_unlocked()
        existing = self._records_by_user_id.get(user_id, {}).get(doc_id)
        if existing is not None and self._is_record_too_new(existing):
            raise self._too_new_error()
        if existing is not None:
            record = existing.model_copy_update(
                to_update(existing.field_ref().metadata, {**existing.metadata, **value_by_key}),
                to_update(existing.field_ref().state, DOCUMENT_STATE_ACTIVE),
                to_update(existing.field_ref().is_dirty, True),
                to_update(
                    existing.field_ref().dirty_metadata_keys, dirty_metadata_keys_with(existing, tuple(value_by_key))
                ),
            )
        else:
            record = self._record_type()(
                doc_id=doc_id, metadata=dict(value_by_key), is_dirty=True, dirty_metadata_keys=tuple(value_by_key)
            )
        self._set_record_unlocked(user_id, record)

    def _drop_record_unlocked(self, user_id: str, doc_id: str) -> None:
        self._load_unlocked()
        by_doc_id = self._records_by_user_id.get(user_id, {})
        if doc_id in by_doc_id:
            del by_doc_id[doc_id]
            self._save_unlocked(user_id)

    # Read API
    def list_records(self, user_id: str) -> list[RecordT]:
        with self._lock:
            self._load_unlocked()
            return list(self._records_by_user_id.get(user_id, {}).values())

    def get_record(self, user_id: str, doc_id: str) -> RecordT | None:
        with self._lock:
            self._load_unlocked()
            return self._records_by_user_id.get(user_id, {}).get(doc_id)

    def list_user_ids(self) -> list[str]:
        """Every account a replica holds records for, signed in here or not."""
        with self._lock:
            self._load_unlocked()
            return sorted(self._records_by_user_id)

    # Push / pull
    def _wire_for_push(self, user_id: str, record: RecordT, push_revision: int) -> dict[str, object]:
        """The row as a push sends it, naming the key a payload it carries is sealed under."""
        wire = record.to_wire(
            self._document_kind(), push_revision, is_payload_included=self._is_payload_included_on_push(record)
        )
        if wire.get("encrypted_payload") is None:
            return wire
        sealing_key_check = self._sealing_key_check_of(user_id, record)
        if sealing_key_check is not None:
            wire["sealing_key_check"] = sealing_key_check
        return wire

    def _send_document(
        self, cli: ImbueCloudCli, user_id: str, account_email: str, wire: Mapping[str, object]
    ) -> dict[str, object]:
        """Send one push.

        A refusal for the key the push names has the device check its key
        before the refusal is raised, and one for a stored row a newer app
        wrote is raised as this kind's own too-new error.
        """
        try:
            return cli.sync_document_push(account_email, wire)
        except ImbueCloudKeyNotCurrentCliError:
            self._on_key_not_current(user_id, account_email)
            raise
        except ImbueCloudRecordFormatTooNewCliError as e:
            raise self._too_new_error() from e

    def _row_built_on(self, record: RecordT, stored_record: RecordT) -> RecordT:
        """A dirty row as it is written over a document the connector answered: that document's metadata and
        revision, with the keys the row owes.

        The payload is the row's own only where the row carries it on a push.
        A row that leaves it out holds the answered document's payload, as a
        pull would bring it: its own copy goes with metadata the built row no
        longer has, and must not be sent where the answered metadata would
        have the built row carry one.
        """
        built = record.model_copy_update(
            to_update(record.field_ref().metadata, metadata_built_on(record, stored_record.metadata)),
            to_update(record.field_ref().revision, stored_record.revision),
        )
        if self._is_payload_included_on_push(record):
            return built
        return built.model_copy_update(to_update(built.field_ref().encrypted_payload, stored_record.encrypted_payload))

    def _is_write_needed_over(self, built: RecordT, stored_record: RecordT) -> bool:
        """Whether a row built on a document the connector answered would change that document."""
        return (
            built.metadata != stored_record.metadata
            or built.state != stored_record.state
            or self._is_payload_included_on_push(built)
        )

    def _attempt_push(
        self, cli: ImbueCloudCli, user_id: str, account_email: str, row: RecordT
    ) -> WriteEnded[RecordT | None] | MovedCopy[RecordT]:
        """Send one push of ``row``.

        Ends with the row the connector acknowledged, or with None for a
        removal with nothing left to remove. A push refused because the
        document moved answers the row built on the document the refusal
        carried, or ends with that row where it would change nothing.
        """
        try:
            stored = self._send_document(
                cli, user_id, account_email, self._wire_for_push(user_id, row, row.revision + 1)
            )
        except ImbueCloudSyncConflictCliError as conflict:
            if conflict.stored_record is None:
                if row.state == DOCUMENT_STATE_DELETED:
                    # The server holds no row (e.g. retention purged another device's
                    # tombstone), so the delete is already complete there.
                    logger.debug(
                        "{} document {} is already gone on the server; dropping its tombstone",
                        self._document_kind(),
                        row.doc_id,
                    )
                    return WriteEnded(result=None)
                raise
            stored_record = document_record_from_wire(self._record_type(), conflict.stored_record)
            if self._is_record_too_new(stored_record):
                raise self._too_new_error() from conflict
            if stored_record.state == DOCUMENT_STATE_DELETED:
                if row.state == DOCUMENT_STATE_DELETED:
                    # Both sides removed it: the delete is complete, whichever device landed it.
                    return WriteEnded(result=None)
                raise self._removed_elsewhere_error() from conflict
            built = self._row_built_on(row, stored_record)
            if self._is_write_needed_over(built, stored_record):
                return MovedCopy(stored=built)
            return WriteEnded(
                result=built.model_copy_update(
                    to_update(built.field_ref().encrypted_payload, stored_record.encrypted_payload)
                )
            )
        is_stored_payload_kept = not self._is_payload_included_on_push(row) and "encrypted_payload" in stored
        answered_payload = stored.get("encrypted_payload")
        return WriteEnded(
            result=row.model_copy_update(
                to_update(row.field_ref().revision, int(str(stored.get("revision", row.revision + 1)))),
                to_update(
                    row.field_ref().encrypted_payload,
                    (str(answered_payload) if answered_payload is not None else None)
                    if is_stored_payload_kept
                    else row.encrypted_payload,
                ),
            )
        )

    def _push_document(self, user_id: str, account_email: str, record: RecordT) -> RecordT:
        """Push one dirty row, building the push again each time the connector refuses it because the document moved.

        The first push sends the row as it stands. One the connector refuses
        is built on the document the refusal answered: that document's
        metadata, with the keys this device changed, and this device's payload
        only where the row meant to replace the stored one. A push that leaves
        the payload out changes none, and the row then keeps the payload the
        connector answered, as a pull would bring it.

        Raises ``AccountDocumentConflictError`` when the document is still
        moving after ``REWRITE_LIMIT`` rebuilt pushes, the kind's too-new error
        for a document a newer app wrote, and its removed-elsewhere error for
        a change to a document another device removed.
        """
        cli = self.cli
        if cli is None:
            raise WorkspaceSyncError(f"{self._document_kind()} sync is not configured (no imbue_cloud CLI)")
        if self._is_record_too_new(record):
            raise self._too_new_error()
        try:
            written = write_rebuilding_on_refusal(
                record,
                lambda row, _refusal_count: self._attempt_push(cli, user_id, account_email, row),
            )
        except StoredCopyKeptMovingError as e:
            raise AccountDocumentConflictError(
                f"The {self._document_kind()} document {record.doc_id} kept changing while it was written; "
                "the change is still owed"
            ) from e
        if written is None:
            with self._lock:
                self._drop_record_unlocked(user_id, record.doc_id)
            return record.model_copy_update(to_update(record.field_ref().is_dirty, False))
        acked = self._row_once_acknowledged(
            written.model_copy_update(
                to_update(written.field_ref().is_dirty, False),
                to_update(written.field_ref().dirty_metadata_keys, None),
            )
        )
        with self._lock:
            self._load_unlocked()
            current = self._records_by_user_id.get(user_id, {}).get(record.doc_id)
            if current != record:
                # The row changed (or was dropped) while the push was on the
                # wire: the newer row stands, still dirty, and its next push
                # is refused for the acked revision and built again on it.
                return acked
            if acked.state == DOCUMENT_STATE_DELETED:
                self._drop_record_unlocked(user_id, acked.doc_id)
            else:
                self._set_record_unlocked(user_id, acked)
        return acked

    def push_dirty(self, user_id: str, account_email: str) -> None:
        """Push the dirty rows a sync pass may flush: edits and tombstones no route is mid-change on."""
        for record in self.list_records(user_id):
            if not record.is_dirty or self._is_dirty_push_deferred(record):
                continue
            try:
                self._push_document(user_id, account_email, record)
            except AccountDocumentRemovedElsewhereError as e:
                # The server's tombstone wins over the local edit; without dropping the
                # row, the dirty copy would win every pull and fail every push.
                logger.warning(
                    "Dropping the local change to {} document {}: {}", self._document_kind(), record.doc_id, e
                )
                with self._lock:
                    self._drop_record_unlocked(user_id, record.doc_id)
            except (ImbueCloudCliError, WorkspaceSyncError) as e:
                logger.warning("Deferred dirty {} push for {}: {}", self._document_kind(), record.doc_id, e)

    def pull(self, user_id: str, account_email: str) -> DocumentPullOutcome:
        """Merge the server's documents of this kind into the replica (dirty rows win until pushed)."""
        if self.cli is None:
            return DocumentPullOutcome(is_reached=False, is_changed=False)
        try:
            wire_documents = self.cli.sync_documents_pull(account_email, self._document_kind())
        except ImbueCloudCliError as e:
            logger.warning("Could not pull the {} documents of {}: {}", self._document_kind(), account_email, e)
            return DocumentPullOutcome(is_reached=False, is_changed=False)
        with self._lock:
            self._load_unlocked()
            by_doc_id = self._records_by_user_id.setdefault(user_id, {})
            before = dict(by_doc_id)
            server_doc_ids: set[str] = set()
            for wire in wire_documents:
                server_record = document_record_from_wire(self._record_type(), wire)
                server_doc_ids.add(server_record.doc_id)
                local = by_doc_id.get(server_record.doc_id)
                if local is not None and self._is_pull_update_blocked(local):
                    # Mid-change: the route settles the row before any sync touches it.
                    continue
                if local is not None and local.is_dirty:
                    if not self._is_record_too_new(server_record):
                        continue
                    # This app could never push over a row a newer app wrote, so the server copy wins.
                    logger.warning(
                        "Dropping the unpushed local change to {} document {}: a newer app version rewrote it",
                        self._document_kind(),
                        server_record.doc_id,
                    )
                if server_record.state == DOCUMENT_STATE_DELETED:
                    by_doc_id.pop(server_record.doc_id, None)
                    continue
                by_doc_id[server_record.doc_id] = server_record
            for doc_id in list(by_doc_id):
                if doc_id not in server_doc_ids and not by_doc_id[doc_id].is_dirty:
                    replacement = self._on_pull_left_unmatched(by_doc_id[doc_id])
                    if replacement is None:
                        del by_doc_id[doc_id]
                    else:
                        by_doc_id[doc_id] = replacement
            is_changed = by_doc_id != before
            if is_changed:
                self._save_unlocked(user_id)
        return DocumentPullOutcome(is_reached=True, is_changed=is_changed)
