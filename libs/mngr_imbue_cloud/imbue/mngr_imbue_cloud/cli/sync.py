"""`mngr imbue_cloud sync ...` subcommands.

Pure transport for the workspace-sync feature: workspace records (plaintext
metadata + an opaque client-encrypted secrets blob), the per-account
password-wrapped key bundle, per-account documents (plaintext metadata +
an opaque client-encrypted payload, e.g. cloud connections), and the account's
data key (its default key, the listing of what is sealed under the key, and
the rekey that replaces it). These verbs exist for the minds desktop client;
the plugin never encrypts, decrypts, or interprets the secret payloads or the
document metadata.
"""

import json
import sys
from pathlib import Path

import click
from loguru import logger
from pydantic import ValidationError

from imbue.imbue_common.pure import pure
from imbue.mngr_imbue_cloud.cli._common import emit_json
from imbue.mngr_imbue_cloud.cli._common import fail_with_json
from imbue.mngr_imbue_cloud.cli._common import handle_imbue_cloud_errors
from imbue.mngr_imbue_cloud.cli._common import make_connector_client
from imbue.mngr_imbue_cloud.cli._common import make_session_store
from imbue.mngr_imbue_cloud.cli._common import resolve_account_or_active
from imbue.mngr_imbue_cloud.connector.auth_helper import get_active_token
from imbue.mngr_imbue_cloud.data_types import SyncRekeyRequest
from imbue.mngr_imbue_cloud.errors import ImbueCloudRecordFormatTooNewError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSyncConflictError
from imbue.mngr_imbue_cloud.wire import describe_problems_without_values
from imbue.mngr_imbue_cloud.wire_types import SyncDefaultKey
from imbue.mngr_imbue_cloud.wire_types import SyncDocumentPush
from imbue.mngr_imbue_cloud.wire_types import SyncKeyBundle
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecordPush


def _read_json_payload(model_name: str, input_file: str | None) -> dict[str, object]:
    """Parse one JSON object from ``--input-file`` (preferred) or stdin.

    minds passes a 0600 temp file so the payload never rides a command line;
    stdin remains for direct human/scripted invocations.
    """
    if input_file is not None:
        try:
            raw = Path(input_file).read_text()
        except OSError as exc:
            fail_with_json(
                f"could not read --input-file for {model_name}: {exc}", error_class="UsageError", exit_code=2
            )
    else:
        raw = sys.stdin.read()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Rejecting non-JSON input for {}: {}", model_name, exc)
        fail_with_json(f"input is not valid JSON for {model_name}: {exc}", error_class="UsageError", exit_code=2)
    if not isinstance(parsed, dict):
        fail_with_json(f"input must be a JSON object for {model_name}", error_class="UsageError", exit_code=2)
    return parsed


@pure
def _key_bundle_payload(bundle: SyncKeyBundle) -> dict[str, object]:
    """A bundle as ``sync bundle pull`` prints it, which is as the connector answers it: no ``key_check`` when it carries none."""
    return bundle.model_dump(mode="json", exclude_none=True)


@pure
def _default_key_payload(answer: SyncDefaultKey) -> dict[str, object]:
    """What ``sync default-key`` prints: the key revealed, since the caller is the client that holds it."""
    return {"default_key": answer.default_key.get_secret_value()}


@click.group(name="sync")
def sync() -> None:
    """Workspace-record, key-bundle, data-key, and account-document sync (transport for the Imbue Studio app)."""


@sync.group(name="records")
def records() -> None:
    """Push / pull workspace records."""


@records.command(name="pull")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def pull_records(account: str | None, connector_url: str | None) -> None:
    """List all of this account's workspace records.

    Emits {records: [...], shared_agent_ids: [...], shared_with_me_matches: ...}.
    ``shared_agent_ids`` names the workspaces (record ``agent_id``) this
    account actively shares; it is empty against a connector too old to report
    it. ``shared_with_me_matches`` is the shared-with-me match set (see
    ``shares shared-with-me-matches``); it is null against a connector too old
    to serve the listing.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(client.list_sync_records_with_shares(token).model_dump(mode="json"))


@records.command(name="push")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option("--input-file", default=None, help="Read the record JSON from this file instead of stdin")
@handle_imbue_cloud_errors
def push_record(account: str | None, connector_url: str | None, input_file: str | None) -> None:
    """Push one workspace record (JSON on stdin or --input-file, CAS on revision). Emits the stored record.

    Only the fields the document gives are sent. The connector keeps its
    stored value for an optional field left out, and clears one given as null.
    A ``sealing_key_check`` member names the key ``encrypted_secrets`` was
    sealed under; it is sent with the push and is no part of the stored record.

    On a revision conflict the JSON error body carries the server's current
    row under ``stored`` so the caller can merge and retry. A push the
    connector refuses because the stored row's format is newer than this
    client's (``ImbueCloudRecordFormatTooNewError``) carries it there too. A
    push whose encrypted part does not fit the account's data key fails with
    the code ``key_not_current`` or ``master_password_required``.
    """
    payload = _read_json_payload("a workspace record", input_file)
    try:
        record = SyncWorkspaceRecordPush.model_validate(payload)
    except ValueError as exc:
        fail_with_json(f"invalid workspace record: {exc}", error_class="UsageError", exit_code=2)
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    try:
        stored = client.put_sync_record(token, record)
    except (ImbueCloudSyncConflictError, ImbueCloudRecordFormatTooNewError) as exc:
        fail_with_json(str(exc), error_class=type(exc).__name__, stored=exc.stored_record)
    emit_json(stored.model_dump(mode="json"))


@records.command(name="delete")
@click.argument("record_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def delete_record(record_id: str, account: str | None, connector_url: str | None) -> None:
    """Remove one workspace record outright (disassociation; idempotent).

    RECORD_ID is the workspace id (``agent-<hex>``, preferred -- the record's
    durable key) or, for compatibility, the workspace's current host id
    (``host-<hex>``).

    Refused (connector 409 ``lease_active``) while the workspace still holds
    its cloud lease: destroy the workspace instead, which releases the lease
    and retires the record.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    if record_id.startswith("agent-"):
        client.delete_sync_record_by_workspace(token, record_id)
    else:
        client.delete_sync_record(token, record_id)
    emit_json({"status": "deleted", "record_id": record_id})


@records.command(name="retire")
@click.argument("workspace_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def retire_record(workspace_id: str, account: str | None, connector_url: str | None) -> None:
    """Take one workspace record off the active list without giving up its backups (idempotent).

    A record holding anything to recover is kept as a destroyed tombstone
    (``status: retired``), restorable through the retention window; an
    untouched stub is deleted (``status: deleted``). Refused (connector 409
    ``lease_active``) while the workspace still holds its cloud lease.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    is_kept = client.retire_sync_record_by_workspace(token, workspace_id)
    emit_json({"status": "retired" if is_kept else "deleted", "workspace_id": workspace_id})


@sync.command(name="scrub-secrets")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def scrub_secrets(account: str | None, connector_url: str | None) -> None:
    """Strip every encrypted record secret and document payload of this account (clear-password flow).

    Emits ``{scrubbed: N}``, the number of records scrubbed; document payloads
    are cleared by the same call.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    scrubbed = client.scrub_sync_secrets(token)
    emit_json({"scrubbed": scrubbed})


@sync.command(name="default-key")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def pull_default_key(account: str | None, connector_url: str | None) -> None:
    """Fetch the account's default key: its data key while it has no master password.

    Emits {default_key: <base64 of 32 bytes>}. The connector answers it
    whether or not the account has a key bundle. Fails with the code
    ``default_key_unavailable`` against a connector that cannot derive it.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(_default_key_payload(client.get_default_key(token)))


@sync.command(name="sealed-blobs")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def pull_sealed_blobs(account: str | None, connector_url: str | None) -> None:
    """List every record and every document of the account that holds a sealed blob.

    Emits {records: [{workspace_id, revision, provider_kind,
    encrypted_secrets}], documents: [{kind, doc_id, revision,
    encrypted_payload}]}: destroyed records included, and documents of every
    kind. It is what a ``sync rekey`` request must list.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(client.list_sealed_blobs(token).model_dump(mode="json"))


@sync.command(name="rekey")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option("--input-file", default=None, help="Read the rekey request JSON from this file instead of stdin")
@handle_imbue_cloud_errors
def rekey_data_key(account: str | None, connector_url: str | None, input_file: str | None) -> None:
    """Change the account's data key (request JSON on stdin or --input-file). Emits the rows it replaced.

    The request is {expected_wrapped_dek, bundle, records: [{workspace_id,
    revision, encrypted_secrets}], documents: [{kind, doc_id, revision,
    encrypted_payload}]}, all four members required. ``expected_wrapped_dek``
    is null when the account is expected to have no key bundle, ``bundle`` is
    null to leave it with none, and an entry's blob is null when the stored
    one could not be opened (it is then left as stored). The lists are every
    row ``sync sealed-blobs`` answers, each at the revision it was read at.

    An optional ``sealing_key_check`` member names the key the blobs are
    sealed under. It is sent with the request, and the connector refuses one
    that names a key other than the one the account is left with: the
    bundle's, or the account's default key when ``bundle`` is null.

    The connector replaces the bundle and every listed blob together, or
    changes nothing. Emits {records: [{workspace_id, revision}], documents:
    [{kind, doc_id, revision}]}: the rows whose blob it replaced, at their
    new revisions.

    A refusal is a JSON error with a ``code``: ``bundle_changed`` (the stored
    bundle is not the expected one), ``key_not_current`` (the blobs are
    sealed under a key the account would not be left with), ``blobs_changed``
    (the lists are not the account's sealed blobs at their stored revisions)
    or ``master_password_required`` (the account would be left without a
    bundle while holding what only a master password may protect). The last
    two name the rows concerned under ``records`` and ``documents``.
    """
    payload = _read_json_payload("a rekey request", input_file)
    try:
        request = SyncRekeyRequest.model_validate(payload)
    except ValidationError as exc:
        fail_with_json(
            f"invalid rekey request: {describe_problems_without_values(exc)}", error_class="UsageError", exit_code=2
        )
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(client.rekey_account(token, request).model_dump(mode="json"))


@sync.group(name="bundle")
def bundle() -> None:
    """Push / pull / delete the account's password-wrapped key bundle."""


@bundle.command(name="pull")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def pull_bundle(account: str | None, connector_url: str | None) -> None:
    """Fetch the account's key bundle. Emits {bundle: {...}} or {bundle: null}.

    The bundle's ``key_check`` is left out when the stored bundle carries none.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    fetched = client.get_key_bundle(token)
    emit_json({"bundle": _key_bundle_payload(fetched) if fetched is not None else None})


@bundle.command(name="push")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option("--input-file", default=None, help="Read the bundle JSON from this file instead of stdin")
@click.option(
    "--if-absent",
    "is_create_only",
    is_flag=True,
    default=False,
    help="Store the bundle only when the account has none yet (fails with the code bundle_exists otherwise)",
)
@click.option(
    "--if-wrapped-dek",
    "expected_wrapped_dek",
    default=None,
    help=(
        "Replace the bundle only while the stored one's wrapped_dek is this base64 value "
        "(fails with the code bundle_changed otherwise, and when none is stored)"
    ),
)
@handle_imbue_cloud_errors
def push_bundle(
    account: str | None,
    connector_url: str | None,
    input_file: str | None,
    is_create_only: bool,
    expected_wrapped_dek: str | None,
) -> None:
    """Store the account's key bundle (JSON on stdin or --input-file).

    Replaces the stored bundle outright, unless one of the two conditions is
    given. A bundle pushed without ``key_check`` is stored with none, whatever
    the bundle before it carried.
    """
    if is_create_only and expected_wrapped_dek is not None:
        fail_with_json("--if-absent and --if-wrapped-dek cannot both be given", error_class="UsageError", exit_code=2)
    payload = _read_json_payload("a key bundle", input_file)
    try:
        parsed_bundle = SyncKeyBundle.model_validate(payload)
    except ValueError as exc:
        fail_with_json(f"invalid key bundle: {exc}", error_class="UsageError", exit_code=2)
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    client.put_key_bundle(
        token, parsed_bundle, is_create_only=is_create_only, expected_wrapped_dek=expected_wrapped_dek
    )
    emit_json({"status": "ok"})


@bundle.command(name="delete")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def delete_bundle(account: str | None, connector_url: str | None) -> None:
    """Delete the account's key bundle (idempotent; clear-password flow)."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    client.delete_key_bundle(token)
    emit_json({"status": "deleted"})


@sync.group(name="documents")
def documents() -> None:
    """Push / pull / delete per-account documents (e.g. cloud connections)."""


@documents.command(name="pull")
@click.option("--kind", required=True, help="Document kind to list (e.g. connection)")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def pull_documents(kind: str, account: str | None, connector_url: str | None) -> None:
    """List every document of one kind, tombstones included. Emits {documents: [...]}."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    items = client.list_sync_documents(token, kind)
    emit_json({"documents": [item.model_dump(mode="json") for item in items]})


@documents.command(name="push")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option("--input-file", default=None, help="Read the document JSON from this file instead of stdin")
@handle_imbue_cloud_errors
def push_document(account: str | None, connector_url: str | None, input_file: str | None) -> None:
    """Push one document (JSON on stdin or --input-file; revision 1 inserts, else CAS). Emits the stored document.

    Only the fields present in the input are sent: leave ``encrypted_payload``
    out to keep the stored payload, or send it as null to clear it. A
    ``sealing_key_check`` member names the key the payload was sealed under;
    it is sent with the push and is no part of the stored document.

    On a revision conflict the JSON error body carries the server's current
    row under ``stored`` so the caller can merge and retry. A push the
    connector refuses because the stored row's format is newer than this
    client's (``ImbueCloudRecordFormatTooNewError``) carries it there too. A
    push whose payload does not fit the account's data key fails with the
    code ``key_not_current`` or ``master_password_required``.
    """
    payload = _read_json_payload("an account document", input_file)
    try:
        document = SyncDocumentPush.model_validate(payload)
    except ValueError as exc:
        fail_with_json(f"invalid account document: {exc}", error_class="UsageError", exit_code=2)
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    try:
        stored = client.put_sync_document(token, document)
    except (ImbueCloudSyncConflictError, ImbueCloudRecordFormatTooNewError) as exc:
        fail_with_json(str(exc), error_class=type(exc).__name__, stored=exc.stored_record)
    emit_json(stored.model_dump(mode="json"))


@documents.command(name="delete")
@click.argument("kind")
@click.argument("doc_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def delete_document(kind: str, doc_id: str, account: str | None, connector_url: str | None) -> None:
    """Tombstone one document (idempotent). Emits the stored tombstone."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    stored = client.delete_sync_document(token, kind, doc_id)
    emit_json(stored.model_dump(mode="json"))
