import json
from base64 import b64decode
from base64 import b64encode
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import encrypt_secrets
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_MASTER_PASSWORD
from imbue.minds.desktop_client.conftest import make_connection_store_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.conftest import rename_connection_for_test
from imbue.minds.desktop_client.conftest import unlock_account_with_master_password_for_test
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import CONNECTION_STATE_DELETED
from imbue.minds.desktop_client.connections.data_types import ConnectionAvailability
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentialSource
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentials
from imbue.minds.desktop_client.connections.primitives import CONNECTION_DOCUMENT_KIND
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.dek_store import delete_bundle_mirror
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_dek
from imbue.minds.errors import ConnectionNotFoundError
from imbue.minds.errors import ConnectionRemovedElsewhereError
from imbue.minds.errors import ConnectionRequiresMasterPasswordError
from imbue.minds.errors import ConnectionTooNewError
from imbue.minds.errors import ConnectionUpdateInProgressError
from imbue.minds.errors import WorkspaceSyncError

_AWS_CREDENTIALS = ConnectionCredentials(
    aws_access_key_id="AKIA1234EXAMPLE9", aws_secret_access_key=SecretStr("very-secret")
)
_AWS_PLACEMENT = {"default_region": "us-west-2", "default_instance_type": "t3.large"}


def _unlocked_account(store: ConnectionStore) -> tuple[str, str]:
    """A signed-in account with a master password that was entered here: ``(user_id, email)``.

    The fake connector the store talks to holds the account's bundle too, as
    it must to take the account's sealed credentials.
    """
    user_id = str(uuid4())
    email = f"{uuid4().hex}@example.com"
    if isinstance(store.cli, FakeImbueCloudCli):
        protect_account_for_test(store.cli, store.paths, user_id, email)
    else:
        unlock_account_with_master_password_for_test(store.paths, user_id)
    return user_id, email


def _add_aws(store: ConnectionStore, owner: str) -> ConnectionId:
    connection_id = ConnectionId.generate()
    store.add_connection(
        owner, connection_id, ConnectionBackend.AWS, "Work AWS", "AKIA…PLE9", _AWS_PLACEMENT, _AWS_CREDENTIALS
    )
    return connection_id


def test_add_to_account_encrypts_and_round_trips_the_credentials(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)

    connection_id = _add_aws(store, user_id)

    (record,) = store.list_connections(user_id)
    assert record.doc_id == str(connection_id)
    assert record.is_dirty is True
    assert record.payload is None
    assert record.encrypted_payload is not None
    # The replica keeps the payload encrypted at rest: no secret in the file.
    replica_text = (store.paths.data_dir / "connections" / f"{user_id}.json").read_text()
    assert "very-secret" not in replica_text
    decrypted = store.decrypt_credentials(user_id, record)
    assert decrypted is not None
    assert decrypted.aws_secret_access_key is not None
    assert decrypted.aws_secret_access_key.get_secret_value() == "very-secret"
    assert store.availability(user_id, record) is ConnectionAvailability.AVAILABLE
    (view,) = store.list_views(user_id)
    assert view.instance_name == provider_instance_name_for_connection(ConnectionBackend.AWS, connection_id)
    assert view.region == "us-west-2"


def test_add_to_account_requires_an_unlocked_account_with_a_master_password(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    unlocked_no_password = str(uuid4())
    write_dek(store.paths, unlocked_no_password, generate_dek())
    with pytest.raises(ConnectionRequiresMasterPasswordError):
        _add_aws(store, unlocked_no_password)
    with pytest.raises(ConnectionRequiresMasterPasswordError):
        _add_aws(store, str(uuid4()))
    assert store.list_all_connections() == {}


def test_local_profile_keeps_a_plaintext_payload_and_is_never_pushed(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)

    connection_id = _add_aws(store, LOCAL_PROFILE_USER_ID)

    (record,) = store.list_connections(LOCAL_PROFILE_USER_ID)
    assert record.is_dirty is False
    assert record.encrypted_payload is None
    assert record.payload is not None and record.payload["aws_secret_access_key"] == "very-secret"
    assert store.availability(LOCAL_PROFILE_USER_ID, record) is ConnectionAvailability.AVAILABLE
    assert cli.document_push_count == 0
    store.remove_connection(LOCAL_PROFILE_USER_ID, None, str(connection_id))
    assert store.list_connections(LOCAL_PROFILE_USER_ID) == []


def test_push_inserts_at_revision_one_and_pull_keeps_the_acknowledged_row(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)

    acked = store.push_connection(user_id, email, str(connection_id))

    assert acked.revision == 1 and acked.is_dirty is False
    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["metadata"]["alias"] == "Work AWS"
    assert stored["encrypted_payload"] == acked.encrypted_payload
    outcome = store.pull(user_id, email)
    assert outcome.is_reached is True and outcome.is_changed is False
    (record,) = store.list_connections(user_id)
    assert record.revision == 1


def test_push_dirty_leaves_a_never_acknowledged_add_to_the_add_route(tmp_path: Path) -> None:
    """A sync pass during credential validation must not push the row before the add route does."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)

    store.push_dirty(user_id, email)

    assert cli.document_push_count == 0
    (record,) = store.list_connections(user_id)
    assert record.is_dirty is True and record.revision == 0
    acked = store.push_connection(user_id, email, str(connection_id))
    assert acked.revision == 1 and cli.document_push_count == 1


def test_a_reopened_store_drops_the_add_a_dead_process_never_finished_but_keeps_the_rest(tmp_path: Path) -> None:
    """The add route's rollback never runs for a process that died mid-registration; the next start must."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    unfinished_id = _add_aws(store, user_id)
    acked_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(acked_id))
    local_id = _add_aws(store, LOCAL_PROFILE_USER_ID)

    reopened = make_connection_store_for_test(tmp_path, cli)

    assert reopened.discard_unregistered_connections() == 1
    assert [record.doc_id for record in reopened.list_connections(user_id)] == [str(acked_id)]
    assert [record.doc_id for record in reopened.list_connections(LOCAL_PROFILE_USER_ID)] == [str(local_id)]
    assert reopened.find_active_connection(str(unfinished_id)) is None
    assert reopened.discard_unregistered_connections() == 0


def test_a_removal_refused_for_a_row_that_moved_is_built_again_on_that_row(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    # Another device advanced the row (a metadata edit) while this one holds revision 1.
    server_row = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "alias": "renamed elsewhere"}

    store.remove_connection(user_id, email, str(connection_id))

    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["state"] == CONNECTION_STATE_DELETED
    assert stored["revision"] == 3
    # A removal names no metadata, so the tombstone keeps what the other device wrote.
    assert stored["metadata"]["alias"] == "renamed elsewhere"
    # The tombstone acknowledged by the server drops out of the replica.
    assert store.list_connections(user_id) == []


def test_push_never_rebases_over_a_row_a_newer_app_rewrote(tmp_path: Path) -> None:
    """The connection format lives in metadata, which the server does not enforce, so the client must refuse."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    server_row = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "alias": "rewritten elsewhere", "connection_format": 99}

    store.remove_connection(user_id, email, str(connection_id))

    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["state"] == "active" and stored["revision"] == 2
    store.pull(user_id, email)
    (view,) = store.list_views(user_id)
    assert view.alias == "rewritten elsewhere"
    assert view.availability is ConnectionAvailability.READ_ONLY


def test_a_tombstone_whose_server_row_is_gone_is_dropped_without_reinserting_it(tmp_path: Path) -> None:
    """A conflict naming no stored row means the server has nothing to delete, so the tombstone is done."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    del cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]

    store.remove_connection(user_id, email, str(connection_id))

    assert cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND] == {}
    assert store.list_connections(user_id) == []


def test_pull_merges_server_rows_drops_tombstones_and_keeps_dirty_rows(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    # A row synced by another device, carrying a metadata key this app does not know.
    foreign_id = ConnectionId.generate()
    cli.seed_connection_document(
        email, str(foreign_id), {"backend": "modal", "alias": "elsewhere", "future_key": {"nested": True}}, revision=4
    )
    dirty_id = _add_aws(store, user_id)

    first = store.pull(user_id, email)

    assert first.is_reached is True and first.is_changed is True
    by_doc_id = {record.doc_id: record for record in store.list_connections(user_id)}
    assert by_doc_id[str(dirty_id)].is_dirty is True
    assert by_doc_id[str(foreign_id)].metadata["future_key"] == {"nested": True}
    # The unknown key rides through a rewrite (the tombstone of that row) verbatim.
    wire = by_doc_id[str(foreign_id)].to_wire(CONNECTION_DOCUMENT_KIND, 5, is_payload_included=False)
    assert wire["metadata"] == by_doc_id[str(foreign_id)].metadata
    assert "encrypted_payload" not in wire
    # The server tombstones it: the clean local row goes away.
    cli.tombstone_connection_document(email, str(foreign_id))
    second = store.pull(user_id, email)
    assert second.is_changed is True
    assert [record.doc_id for record in store.list_connections(user_id)] == [str(dirty_id)]


def test_pull_drops_clean_rows_the_server_no_longer_lists_but_keeps_dirty_ones(tmp_path: Path) -> None:
    """A tombstone the server purged is absent from the listing, not deleted in it; an unpushed edit must survive that."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    purged_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(purged_id))
    unpushed_id = _add_aws(store, user_id)
    del cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(purged_id)]

    outcome = store.pull(user_id, email)

    assert outcome.is_reached is True and outcome.is_changed is True
    (remaining,) = store.list_connections(user_id)
    assert remaining.doc_id == str(unpushed_id) and remaining.is_dirty is True


def test_a_scrubbed_payload_leaves_the_connection_without_credentials_but_listed(tmp_path: Path) -> None:
    """Clearing the master password scrubs every payload server-side; the row stays visible and removable."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    scrubbed_id = ConnectionId.generate()
    cli.seed_connection_document(
        email,
        str(scrubbed_id),
        {"backend": "aws", "alias": "scrubbed", "connection_format": 1},
        encrypted_payload=None,
    )
    store.pull(user_id, email)

    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.NO_CREDENTIALS
    (record,) = store.list_connections(user_id)
    assert store.decrypt_credentials(user_id, record) is None
    assert store.credentials_by_connection_id([user_id]) == {}


def test_a_payload_the_connector_answers_on_another_connection_is_not_read(tmp_path: Path) -> None:
    """The connector cannot make a payload under the account's key, but it could move one between documents."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    _add_aws(store, user_id)
    (added,) = store.list_connections(user_id)
    assert store.decrypt_credentials(user_id, added) is not None
    moved_id = ConnectionId.generate()
    cli.seed_connection_document(
        email,
        str(moved_id),
        {"backend": "aws", "alias": "moved", "connection_format": 1},
        encrypted_payload=added.encrypted_payload,
    )
    store.pull(user_id, email)

    moved = next(record for record in store.list_connections(user_id) if record.doc_id == str(moved_id))
    assert store.decrypt_credentials(user_id, moved) is None
    assert set(store.credentials_by_connection_id([user_id])) == {added.doc_id}


def test_a_payload_a_later_release_sealed_with_more_in_the_row_it_names_is_still_read(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    _add_aws(store, user_id)
    (added,) = store.list_connections(user_id)
    dek = load_dek(store.paths, user_id)
    assert dek is not None and added.encrypted_payload is not None
    payload = json.loads(decrypt_secrets(dek, b64decode(added.encrypted_payload)))
    later_id = ConnectionId.generate()
    payload_of_a_later_release = {
        **payload,
        "sealed_for": {**payload["sealed_for"], "doc_id": str(later_id), "rollback_count": 4},
    }
    cli.seed_connection_document(
        email,
        str(later_id),
        {"backend": "aws", "alias": "from a later release", "connection_format": 1},
        encrypted_payload=b64encode(
            encrypt_secrets(dek, json.dumps(payload_of_a_later_release).encode("utf-8"))
        ).decode("ascii"),
    )
    store.pull(user_id, email)

    later = next(record for record in store.list_connections(user_id) if record.doc_id == str(later_id))
    credentials = store.decrypt_credentials(user_id, later)
    assert credentials is not None and credentials.aws_secret_access_key is not None
    assert credentials.aws_secret_access_key.get_secret_value() == "very-secret"
    assert store.availability(user_id, later) is ConnectionAvailability.AVAILABLE


def test_pull_reports_an_unreachable_connector_without_touching_the_replica(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.is_sync_offline = True
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    _add_aws(store, user_id)

    outcome = store.pull(user_id, email)

    assert outcome.is_reached is False and outcome.is_changed is False
    assert len(store.list_connections(user_id)) == 1
    with pytest.raises(WorkspaceSyncError):
        store.push_connection(user_id, email, store.list_connections(user_id)[0].doc_id)


def test_locked_account_lists_its_connections_but_cannot_decrypt_them(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)
    _add_aws(store, user_id)
    delete_dek(store.paths, user_id)

    (view,) = store.list_views(user_id)

    assert view.availability is ConnectionAvailability.LOCKED
    assert view.alias == "Work AWS"
    assert store.credentials_by_connection_id([user_id]) == {}


@pytest.mark.parametrize(
    "metadata",
    [
        {"backend": "aws", "alias": "from the future", "connection_format": 99},
        # A newer app's backend without a format bump (the additive case).
        {"backend": "ovh", "alias": "from the future"},
    ],
    ids=["newer-format", "unknown-backend"],
)
def test_connections_a_newer_app_wrote_are_shown_read_only(tmp_path: Path, metadata: dict[str, object]) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    newer_id = ConnectionId.generate()
    cli.seed_connection_document(email, str(newer_id), metadata)
    store.pull(user_id, email)

    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.READ_ONLY
    assert view.instance_name == f"{metadata['backend']}_{newer_id.get_uuid().hex}"
    assert store.credentials_by_connection_id([user_id]) == {}


def test_an_undecryptable_payload_leaves_the_connection_without_credentials_but_removable(tmp_path: Path) -> None:
    """A blob this device cannot decrypt is not a newer app's work, so the row is NO_CREDENTIALS, not READ_ONLY."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    garbled_id = ConnectionId.generate()
    cli.seed_connection_document(
        email,
        str(garbled_id),
        {"backend": "aws", "alias": "garbled", "connection_format": 1},
        encrypted_payload=b64encode(b"not a sealed payload").decode("ascii"),
    )
    store.pull(user_id, email)

    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.NO_CREDENTIALS
    assert store.credentials_by_connection_id([user_id]) == {}


def test_local_profile_connection_with_a_newer_format_payload_is_read_only(tmp_path: Path) -> None:
    """A local row whose payload a newer app wrote must not be offered as usable: no block is written for it."""
    _add_aws(make_connection_store_for_test(tmp_path), LOCAL_PROFILE_USER_ID)
    replica_path = make_connection_store_for_test(tmp_path)._replica_path(LOCAL_PROFILE_USER_ID)
    replica = json.loads(replica_path.read_text())
    replica["connections"][0]["payload"]["payload_format"] = 99
    replica_path.write_text(json.dumps(replica))
    store = make_connection_store_for_test(tmp_path)

    (view,) = store.list_views(LOCAL_PROFILE_USER_ID)

    assert view.availability is ConnectionAvailability.READ_ONLY
    assert store.credentials_by_connection_id([]) == {}


def test_pull_lets_a_newer_format_server_row_supersede_a_dirty_local_row(tmp_path: Path) -> None:
    """An unpushed change can never land over a row a newer app wrote, so the server copy replaces it."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dirty_id = _add_aws(store, user_id)
    cli.seed_connection_document(
        email, str(dirty_id), {"backend": "aws", "alias": "rewritten elsewhere", "connection_format": 99}, revision=2
    )

    assert store.pull(user_id, email).is_changed is True

    (view,) = store.list_views(user_id)
    assert view.alias == "rewritten elsewhere"
    assert view.availability is ConnectionAvailability.READ_ONLY
    assert store.list_connections(user_id)[0].is_dirty is False


def test_remove_raises_for_an_unknown_connection_and_drops_a_never_pushed_row_without_a_push(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    with pytest.raises(ConnectionNotFoundError):
        store.remove_connection(user_id, email, str(ConnectionId.generate()))
    connection_id = _add_aws(store, user_id)

    store.remove_connection(user_id, email, str(connection_id))

    assert store.list_connections(user_id) == []
    assert cli.document_push_count == 0


def test_remove_after_a_failed_push_tombstones_the_row_the_connector_may_hold(tmp_path: Path) -> None:
    """A push that lost its response leaves the document on the server; the rollback must not let it come back."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    (record,) = store.list_connections(user_id)
    cli.seed_connection_document(email, str(connection_id), record.metadata, record.encrypted_payload)

    store.remove_connection(user_id, email, str(connection_id), is_push_attempted=True)

    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["state"] == CONNECTION_STATE_DELETED and stored["encrypted_payload"] is None
    assert store.list_connections(user_id) == []
    assert store.pull(user_id, email).is_changed is False

    # With the connector unreachable the tombstone waits, dirty, for a later pass; it is no active view meanwhile.
    cli.is_sync_offline = True
    offline_connection_id = _add_aws(store, user_id)
    store.remove_connection(user_id, email, str(offline_connection_id), is_push_attempted=True)
    (tombstone,) = store.list_connections(user_id)
    assert tombstone.state == CONNECTION_STATE_DELETED and tombstone.is_dirty is True
    assert store.list_views(user_id) == []


_ROTATED_AWS_CREDENTIALS = ConnectionCredentials(
    aws_access_key_id="AKIA9999ROTATED1", aws_secret_access_key=SecretStr("rotated-secret")
)


@pytest.mark.parametrize("is_local_profile", [True, False])
def test_update_rewrites_the_credentials_in_place_and_keeps_the_previous_row_until_settled(
    tmp_path: Path, is_local_profile: bool
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    owner = LOCAL_PROFILE_USER_ID if is_local_profile else user_id
    connection_id = _add_aws(store, owner)
    if not is_local_profile:
        store.push_connection(owner, email, str(connection_id))
        # A key a newer app added to the metadata rides through the rewrite.
        stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
        stored["metadata"]["future_key"] = "kept"
        stored["revision"] = 2
        store.pull(owner, email)
    (before,) = store.list_connections(owner)

    previous = store.update_connection(owner, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)

    assert previous == before
    (updated,) = store.list_connections(owner)
    assert updated.validation_rollback == previous
    assert updated.is_dirty is True and updated.revision == previous.revision
    assert updated.metadata["alias"] == "Rotated AWS" and updated.metadata["identifier"] == "AKIA…TED1"
    assert updated.metadata["placement"] == _AWS_PLACEMENT
    if not is_local_profile:
        assert updated.metadata["future_key"] == "kept"
    credentials = store.decrypt_credentials(owner, updated)
    assert credentials is not None and credentials.aws_access_key_id == "AKIA9999ROTATED1"
    view = store.view_for(owner, updated)
    assert view is not None
    assert view.instance_name == provider_instance_name_for_connection(ConnectionBackend.AWS, connection_id)

    store.clear_validation_rollback(owner, str(connection_id))
    (settled,) = store.list_connections(owner)
    assert settled.validation_rollback is None and settled.metadata["alias"] == "Rotated AWS"


def test_update_restores_the_previous_row_on_rollback(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    (before,) = store.list_connections(user_id)

    store.update_connection(user_id, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    store.restore_validation_rollback(user_id, str(connection_id))

    assert store.list_connections(user_id) == [before]


def test_update_refuses_a_tombstone_a_newer_format_row_and_a_locked_account(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    too_new_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(too_new_id))
    cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(too_new_id)]["metadata"]["connection_format"] = 99
    cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(too_new_id)]["revision"] = 2
    store.pull(user_id, email)
    with pytest.raises(ConnectionTooNewError):
        store.update_connection(user_id, str(too_new_id), "x", "y", _ROTATED_AWS_CREDENTIALS)

    removed_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(removed_id))
    cli.is_sync_offline = True
    store.remove_connection(user_id, email, str(removed_id))
    with pytest.raises(ConnectionNotFoundError):
        store.update_connection(user_id, str(removed_id), "x", "y", _ROTATED_AWS_CREDENTIALS)

    locked_id = _add_aws(store, user_id)
    delete_dek(store.paths, user_id)
    with pytest.raises(ConnectionRequiresMasterPasswordError):
        store.update_connection(user_id, str(locked_id), "x", "y", _ROTATED_AWS_CREDENTIALS)


@pytest.mark.parametrize("is_local_profile", [True, False])
def test_a_row_mid_update_refuses_a_removal_and_a_second_update(tmp_path: Path, is_local_profile: bool) -> None:
    """A tombstone must never carry the rollback (the next start would restore the removed connection), and the
    update's settlement must find the row it left."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    owner = LOCAL_PROFILE_USER_ID if is_local_profile else user_id
    connection_id = _add_aws(store, owner)
    if not is_local_profile:
        store.push_connection(owner, email, str(connection_id))
    store.update_connection(owner, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    (mid_update,) = store.list_connections(owner)

    with pytest.raises(ConnectionUpdateInProgressError):
        store.remove_connection(owner, None if is_local_profile else email, str(connection_id))
    with pytest.raises(ConnectionUpdateInProgressError):
        store.update_connection(owner, str(connection_id), "Again", "AKIA…AIN1", _ROTATED_AWS_CREDENTIALS)

    assert store.list_connections(owner) == [mid_update]
    assert cli.document_push_count == (0 if is_local_profile else 1)
    # Settled, the row is an ordinary one again and the removal goes through.
    store.clear_validation_rollback(owner, str(connection_id))
    store.remove_connection(owner, None if is_local_profile else email, str(connection_id))
    assert store.list_active_connections(owner) == []


def test_a_row_mid_update_is_neither_pushed_by_a_sync_pass_nor_overwritten_by_a_pull(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    store.update_connection(user_id, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]["metadata"]["alias"] = "server"

    store.push_dirty(user_id, email)
    assert cli.document_push_count == 1
    outcome = store.pull(user_id, email)

    assert outcome.is_reached is True and outcome.is_changed is False
    (record,) = store.list_connections(user_id)
    assert record.metadata["alias"] == "Rotated AWS" and record.validation_rollback is not None
    # Settled, the row is an ordinary dirty edit the next pass pushes.
    store.clear_validation_rollback(user_id, str(connection_id))
    store.push_dirty(user_id, email)
    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["metadata"]["alias"] == "Rotated AWS" and cli.document_push_count == 2


def test_a_reopened_store_restores_the_previous_row_of_an_update_a_dead_process_never_finished(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    synced_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(synced_id))
    local_id = _add_aws(store, LOCAL_PROFILE_USER_ID)
    previous_rows = {
        owner: store.update_connection(owner, str(doc_id), "Rotated", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
        for owner, doc_id in ((user_id, synced_id), (LOCAL_PROFILE_USER_ID, local_id))
    }

    reopened = make_connection_store_for_test(tmp_path, cli)

    assert reopened.discard_unregistered_connections() == 2
    assert reopened.list_connections(user_id) == [previous_rows[user_id]]
    assert reopened.list_connections(LOCAL_PROFILE_USER_ID) == [previous_rows[LOCAL_PROFILE_USER_ID]]


def test_push_refuses_to_resurrect_a_connection_removed_on_another_device(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    store.update_connection(user_id, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    cli.tombstone_connection_document(email, str(connection_id))

    with pytest.raises(ConnectionRemovedElsewhereError):
        store.push_connection(user_id, email, str(connection_id))

    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["state"] == CONNECTION_STATE_DELETED
    # A sync pass's push of an ordinary edit drops the local copy instead of fighting the removal.
    store.clear_validation_rollback(user_id, str(connection_id))
    store.push_dirty(user_id, email)
    assert store.list_connections(user_id) == []


def test_retain_unpushed_removals_forgets_the_account_but_not_the_local_profile(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)
    _add_aws(store, user_id)
    _add_aws(store, LOCAL_PROFILE_USER_ID)

    store.retain_unpushed_removals(user_id)
    store.retain_unpushed_removals(LOCAL_PROFILE_USER_ID)

    assert not (store.paths.data_dir / "connections" / f"{user_id}.json").exists()
    assert store.list_connections(user_id) == []
    assert len(store.list_connections(LOCAL_PROFILE_USER_ID)) == 1
    # A fresh store instance sees the same on-disk state.
    reloaded = make_connection_store_for_test(tmp_path)
    assert len(reloaded.list_connections(LOCAL_PROFILE_USER_ID)) == 1


def test_a_removal_queued_while_offline_survives_signout_and_lands_on_the_next_reachable_pass(
    tmp_path: Path,
) -> None:
    """The dead-session signout's push necessarily fails, so the tombstone must outlive the replica."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    cli.is_sync_offline = True
    store.remove_connection(user_id, email, str(connection_id))

    store.retain_unpushed_removals(user_id)

    (retained,) = store.list_connections(user_id)
    assert retained.state == CONNECTION_STATE_DELETED and retained.is_dirty is True
    assert retained.encrypted_payload is None
    assert (store.paths.data_dir / "connections" / f"{user_id}.json").exists()
    # Re-signin: the server still holds the active row; the dirty tombstone wins the pull and the push lands it.
    cli.is_sync_offline = False
    assert store.pull(user_id, email).is_changed is False
    assert store.list_connections(user_id) == [retained]
    store.push_dirty(user_id, email)
    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["state"] == CONNECTION_STATE_DELETED and stored["revision"] == 2
    assert store.list_connections(user_id) == []


def test_replica_files_are_owner_only(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)
    _add_aws(store, user_id)
    path = store.paths.data_dir / "connections" / f"{user_id}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["connections"][0]["doc_id"].startswith("conn-")


def _add_aws_profile(store: ConnectionStore, owner: str, profile_name: str) -> ConnectionId:
    connection_id = ConnectionId.generate()
    store.add_connection(
        owner,
        connection_id,
        ConnectionBackend.AWS,
        "Work AWS (profile)",
        f"profile {profile_name}",
        {**_AWS_PLACEMENT, "aws_profile": profile_name},
        None,
        ConnectionCredentialSource.LOCAL_PROFILE,
    )
    return connection_id


def test_a_local_profile_connection_carries_no_payload_and_stays_available_when_the_account_locks(
    tmp_path: Path,
) -> None:
    """Nothing is encrypted for a profile connection, so no DEK is needed to use it; whether the
    login exists on this machine is discovery's verdict, not the replica's."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)

    connection_id = _add_aws_profile(store, user_id, "work")
    store.push_connection(user_id, email, str(connection_id))

    (record,) = store.list_connections(user_id)
    assert record.encrypted_payload is None and record.payload is None
    assert record.metadata["credential_source"] == "local_profile"
    assert record.metadata["placement"]["aws_profile"] == "work"
    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert stored["encrypted_payload"] is None and stored["metadata"]["placement"]["aws_profile"] == "work"
    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.AVAILABLE and view.credential_source == "local_profile"
    assert store.credentials_by_connection_id([user_id]) == {}
    # Locked: a pasted connection would read LOCKED; the profile one is still usable.
    delete_dek(store.paths, user_id)
    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.AVAILABLE


def test_a_connection_written_with_an_unknown_credential_source_is_read_only(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    cli.seed_connection_document(
        email,
        str(ConnectionId.generate()),
        {"backend": "aws", "alias": "future", "connection_format": 1, "credential_source": "vault"},
        encrypted_payload=None,
    )
    store.pull(user_id, email)

    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.READ_ONLY
    # Read-only means an update cannot rewrite the newer app's source either.
    with pytest.raises(ConnectionTooNewError):
        store.update_connection(
            user_id, view.connection_id, alias="mine now", identifier="AKIA…PLE9", credentials=_AWS_CREDENTIALS
        )
    (record,) = store.list_connections(user_id)
    assert record.metadata["credential_source"] == "vault" and record.metadata["alias"] == "future"


def test_add_refuses_a_credential_source_that_disagrees_with_the_payload(tmp_path: Path) -> None:
    store = make_connection_store_for_test(tmp_path)
    with pytest.raises(WorkspaceSyncError, match="carries no credentials payload"):
        store.add_connection(
            LOCAL_PROFILE_USER_ID,
            ConnectionId.generate(),
            ConnectionBackend.AWS,
            "x",
            "x",
            _AWS_PLACEMENT,
            _AWS_CREDENTIALS,
            ConnectionCredentialSource.LOCAL_PROFILE,
        )
    with pytest.raises(WorkspaceSyncError, match="needs its credentials"):
        store.add_connection(
            LOCAL_PROFILE_USER_ID, ConnectionId.generate(), ConnectionBackend.AWS, "x", "x", _AWS_PLACEMENT, None
        )


def test_update_switches_a_pasted_connection_to_a_local_profile_and_back_keeping_its_placement(
    tmp_path: Path,
) -> None:
    store = make_connection_store_for_test(tmp_path)
    user_id, _email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)

    store.update_connection(
        user_id,
        str(connection_id),
        alias="Work AWS",
        identifier="profile work",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        placement={**_AWS_PLACEMENT, "aws_profile": "work"},
    )
    store.clear_validation_rollback(user_id, str(connection_id))

    (record,) = store.list_connections(user_id)
    assert record.encrypted_payload is None
    assert record.metadata["credential_source"] == "local_profile"
    assert record.metadata["placement"] == {**_AWS_PLACEMENT, "aws_profile": "work"}
    (view,) = store.list_views(user_id)
    assert view.availability is ConnectionAvailability.AVAILABLE

    store.update_connection(
        user_id,
        str(connection_id),
        alias="Work AWS",
        identifier="AKIA…PLE9",
        credentials=_AWS_CREDENTIALS,
        credential_source=ConnectionCredentialSource.PASTED,
        placement=_AWS_PLACEMENT,
    )
    store.clear_validation_rollback(user_id, str(connection_id))

    (record,) = store.list_connections(user_id)
    assert record.encrypted_payload is not None and record.metadata["credential_source"] == "pasted"
    assert record.metadata["placement"] == _AWS_PLACEMENT
    assert store.decrypt_credentials(user_id, record) == _AWS_CREDENTIALS


def test_a_pushed_connection_names_the_key_its_credentials_were_sealed_under(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None

    connection_id = _add_aws(store, user_id)

    (record,) = store.list_connections(user_id)
    assert record.sealed_under_key_check == b64encode(compute_key_check(dek)).decode("ascii")
    acked = store.push_connection(user_id, email, str(connection_id))
    stored = cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert "sealing_key_check" not in stored
    # Once the connector holds the payload, the row is the one a pull would bring.
    assert acked.sealed_under_key_check is None


def test_a_push_sealed_under_a_replaced_key_is_refused_stays_owed_and_has_the_device_check_its_key(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    key_checks_asked_for: list[tuple[str, str]] = []
    store.check_account_key = lambda checked_user_id, checked_email: key_checks_asked_for.append(
        (checked_user_id, checked_email)
    )
    connection_id = _add_aws(store, user_id)
    # The master password was set anew on another device, with a new key.
    cli.sync_bundle_by_email[email] = wrap_dek_to_bundle_json(
        generate_dek(), SecretStr(TEST_MASTER_PASSWORD), key_epoch=1
    )

    with pytest.raises(WorkspaceSyncError):
        store.push_connection(user_id, email, str(connection_id))

    assert key_checks_asked_for == [(user_id, email)]
    assert cli.sync_documents_by_email.get(email, {}).get(CONNECTION_DOCUMENT_KIND, {}) == {}
    (record,) = store.list_connections(user_id)
    assert record.is_dirty is True and record.revision == 0


def test_a_push_for_an_account_whose_master_password_was_removed_elsewhere_asks_for_one(tmp_path: Path) -> None:
    """The connector refuses the key the push names, the check that follows finds no bundle, and the dialog is
    answered as it is for an account that never had a master password. The check itself drops nothing: the
    removal is the account's owner's to confirm."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    record_store = make_session_store_for_test(tmp_path, cli, connection_store=store).record_store
    assert record_store is not None
    store.check_account_key = record_store.reconcile_key_bundle
    store.is_master_password_removal_unconfirmed = record_store.is_master_password_removal_unconfirmed
    user_id, email = _unlocked_account(store)
    key_before = load_dek(store.paths, user_id)
    connection_id = _add_aws(store, user_id)
    del cli.sync_bundle_by_email[email]

    with pytest.raises(ConnectionRequiresMasterPasswordError):
        store.push_connection(user_id, email, str(connection_id))

    assert cli.sync_documents_by_email.get(email, {}).get(CONNECTION_DOCUMENT_KIND, {}) == {}
    assert record_store.is_master_password_removal_unconfirmed(user_id)
    assert load_dek(store.paths, user_id) == key_before


def test_a_push_refused_for_its_key_asks_for_a_master_password_where_the_check_left_this_device_with_none(
    tmp_path: Path,
) -> None:
    """The removal was confirmed on this device while the push was on its way, so the check finds no mirror."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    store.check_account_key = lambda checked_user_id, _email: delete_bundle_mirror(store.paths, checked_user_id)
    connection_id = _add_aws(store, user_id)
    del cli.sync_bundle_by_email[email]

    with pytest.raises(ConnectionRequiresMasterPasswordError):
        store.push_connection(user_id, email, str(connection_id))

    assert cli.sync_documents_by_email.get(email, {}).get(CONNECTION_DOCUMENT_KIND, {}) == {}


def test_a_push_the_connector_refuses_for_want_of_a_master_password_asks_for_one(tmp_path: Path) -> None:
    """A connector that cannot derive the default key judges no key, and still takes no credentials without a bundle."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    del cli.sync_bundle_by_email[email]
    cli.is_default_key_unavailable = True

    with pytest.raises(ConnectionRequiresMasterPasswordError):
        store.push_connection(user_id, email, str(connection_id))

    assert cli.sync_documents_by_email.get(email, {}).get(CONNECTION_DOCUMENT_KIND, {}) == {}


def _stored_document(cli: FakeImbueCloudCli, email: str, connection_id: ConnectionId) -> dict[str, Any]:
    return cli.sync_documents_by_email[email][CONNECTION_DOCUMENT_KIND][str(connection_id)]


def _switch_to_a_local_login(store: ConnectionStore, user_id: str, connection_id: ConnectionId) -> None:
    store.update_connection(
        user_id,
        str(connection_id),
        alias="Work AWS",
        identifier="profile work",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        placement={**_AWS_PLACEMENT, "aws_profile": "work"},
    )
    store.clear_validation_rollback(user_id, str(connection_id))


def test_a_new_connections_push_carries_its_payload_and_names_the_key(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None
    connection_id = _add_aws(store, user_id)
    (record,) = store.list_connections(user_id)

    store.push_connection(user_id, email, str(connection_id))

    (push,) = cli.document_pushes
    assert push["encrypted_payload"] == record.encrypted_payload
    assert push["sealing_key_check"] == b64encode(compute_key_check(dek)).decode("ascii")


def test_a_rename_sends_no_payload_and_the_connector_keeps_the_one_it_stores(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    payload_before = _stored_document(cli, email, connection_id)["encrypted_payload"]
    assert payload_before is not None

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed AWS")
    store.push_dirty(user_id, email)

    rename_push = cli.document_pushes[-1]
    assert rename_push["metadata"]["alias"] == "Renamed AWS"
    assert "encrypted_payload" not in rename_push
    assert "sealing_key_check" not in rename_push
    stored = _stored_document(cli, email, connection_id)
    assert (stored["metadata"]["alias"], stored["revision"]) == ("Renamed AWS", 2)
    assert stored["encrypted_payload"] == payload_before
    (record,) = store.list_connections(user_id)
    assert (record.is_dirty, record.revision, record.encrypted_payload) == (False, 2, payload_before)
    assert store.decrypt_credentials(user_id, record) == _AWS_CREDENTIALS


def test_a_credential_updates_push_carries_the_new_payload_and_names_the_key(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    payload_before = _stored_document(cli, email, connection_id)["encrypted_payload"]

    store.update_connection(user_id, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    acked = store.push_connection(user_id, email, str(connection_id))

    update_push = cli.document_pushes[-1]
    assert update_push["encrypted_payload"] is not None and update_push["encrypted_payload"] != payload_before
    assert update_push["sealing_key_check"] == b64encode(compute_key_check(dek)).decode("ascii")
    assert _stored_document(cli, email, connection_id)["encrypted_payload"] == update_push["encrypted_payload"]
    assert store.decrypt_credentials(user_id, acked) == _ROTATED_AWS_CREDENTIALS


def test_a_switch_to_a_local_login_sends_an_explicit_null_so_the_old_secret_is_dropped(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    assert _stored_document(cli, email, connection_id)["encrypted_payload"] is not None

    _switch_to_a_local_login(store, user_id, connection_id)
    store.push_dirty(user_id, email)

    switch_push = cli.document_pushes[-1]
    assert "encrypted_payload" in switch_push and switch_push["encrypted_payload"] is None
    assert "sealing_key_check" not in switch_push
    stored = _stored_document(cli, email, connection_id)
    assert stored["encrypted_payload"] is None
    assert stored["metadata"]["credential_source"] == "local_profile"


def test_a_rename_refused_for_a_row_given_pasted_keys_elsewhere_leaves_those_keys_stored(tmp_path: Path) -> None:
    """Another device made the connection one of pasted keys again, and this device's rename is built again on
    that row: the rename names the alias alone, so the other device's credential source and payload stand."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None
    connection_id = _add_aws_profile(store, user_id, "work")
    store.push_connection(user_id, email, str(connection_id))
    payload_of_the_other_device = b64encode(encrypt_secrets(dek, b'{"payload_format":1}')).decode("ascii")
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "credential_source": "pasted"}
    server_row["encrypted_payload"] = payload_of_the_other_device

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed profile")
    store.push_dirty(user_id, email)

    first_push, rebuilt_push = cli.document_pushes[-2:]
    # The row as this device held it is of a local login, whose push says the connector must hold no secret.
    assert first_push["encrypted_payload"] is None
    assert "encrypted_payload" not in rebuilt_push
    stored = _stored_document(cli, email, connection_id)
    assert stored["revision"] == 3
    assert stored["metadata"]["credential_source"] == "pasted"
    assert stored["metadata"]["alias"] == "Renamed profile"
    assert stored["encrypted_payload"] == payload_of_the_other_device
    (record,) = store.list_connections(user_id)
    assert (record.revision, record.is_dirty, record.encrypted_payload) == (3, False, payload_of_the_other_device)


def test_a_rename_refused_for_a_row_made_a_local_login_elsewhere_stores_no_secret(tmp_path: Path) -> None:
    """Another device switched the connection to a local login, which cleared the stored secret. This device's
    rename names the alias alone, so the push built again on that row must not carry the secret this device
    still holds."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    payload_of_this_device = _stored_document(cli, email, connection_id)["encrypted_payload"]
    assert payload_of_this_device is not None
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "credential_source": "local_profile"}
    server_row["encrypted_payload"] = None

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed AWS")
    store.push_dirty(user_id, email)

    first_push, rebuilt_push = cli.document_pushes[-2:]
    assert "encrypted_payload" not in first_push
    assert rebuilt_push["encrypted_payload"] is None
    stored = _stored_document(cli, email, connection_id)
    assert stored["revision"] == 3
    assert stored["metadata"]["credential_source"] == "local_profile"
    assert stored["metadata"]["alias"] == "Renamed AWS"
    assert stored["encrypted_payload"] is None
    (record,) = store.list_connections(user_id)
    assert (record.revision, record.is_dirty, record.encrypted_payload) == (3, False, None)


def test_a_switch_to_a_local_login_refused_for_a_row_that_moved_still_clears_the_stored_secret(
    tmp_path: Path,
) -> None:
    """An update names the credential source, so one built again on a row another device renamed keeps its own
    source, and with it the explicit null that leaves the connector holding no secret."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "created_on_device_label": "another laptop"}

    store.update_connection(
        user_id,
        str(connection_id),
        alias="Work AWS",
        identifier="profile work",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        placement={**_AWS_PLACEMENT, "aws_profile": "work"},
    )
    store.clear_validation_rollback(user_id, str(connection_id))
    store.push_dirty(user_id, email)

    stored = _stored_document(cli, email, connection_id)
    assert stored["revision"] == 3
    assert stored["metadata"]["credential_source"] == "local_profile"
    assert stored["metadata"]["placement"]["aws_profile"] == "work"
    assert stored["metadata"]["created_on_device_label"] == "another laptop"
    assert stored["encrypted_payload"] is None


def test_a_tombstones_push_sends_an_explicit_null(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))

    store.remove_connection(user_id, email, str(connection_id))

    tombstone_push = cli.document_pushes[-1]
    assert tombstone_push["state"] == CONNECTION_STATE_DELETED
    assert "encrypted_payload" in tombstone_push and tombstone_push["encrypted_payload"] is None
    assert _stored_document(cli, email, connection_id)["encrypted_payload"] is None


def test_a_rename_built_again_after_a_refusal_keeps_what_the_other_device_wrote(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    # Another device replaced the credentials, and gave the connection another identifier, since this device
    # last read the row.
    payload_of_the_other_device = b64encode(
        encrypt_secrets(dek, json.dumps(_ROTATED_AWS_CREDENTIALS.to_plaintext_dict()).encode("utf-8"))
    ).decode("ascii")
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "identifier": "AKIA…TED1"}
    server_row["encrypted_payload"] = payload_of_the_other_device

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed AWS")
    store.push_dirty(user_id, email)

    first_push, rebuilt_push = cli.document_pushes[-2:]
    assert (first_push["revision"], rebuilt_push["revision"]) == (2, 3)
    assert "encrypted_payload" not in first_push and "encrypted_payload" not in rebuilt_push
    stored = _stored_document(cli, email, connection_id)
    # The alias is this device's. The identifier and the payload are the ones the other device stored.
    assert (stored["metadata"]["alias"], stored["metadata"]["identifier"]) == ("Renamed AWS", "AKIA…TED1")
    assert stored["encrypted_payload"] == payload_of_the_other_device
    # This device's row holds the payload the connector answered, as a pull would bring it.
    (record,) = store.list_connections(user_id)
    assert (record.revision, record.is_dirty) == (3, False)
    assert store.decrypt_credentials(user_id, record) == _ROTATED_AWS_CREDENTIALS
    assert store.pull(user_id, email).is_changed is False


def test_a_credential_update_rebased_after_a_conflict_wins_the_payload_and_names_its_key(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    dek = load_dek(store.paths, user_id)
    assert dek is not None
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = 2
    server_row["metadata"] = {**server_row["metadata"], "alias": "renamed elsewhere"}

    store.update_connection(user_id, str(connection_id), "Rotated AWS", "AKIA…TED1", _ROTATED_AWS_CREDENTIALS)
    acked = store.push_connection(user_id, email, str(connection_id))

    rebased_push = cli.document_pushes[-1]
    assert rebased_push["revision"] == 3
    assert rebased_push["sealing_key_check"] == b64encode(compute_key_check(dek)).decode("ascii")
    stored = _stored_document(cli, email, connection_id)
    assert stored["encrypted_payload"] == rebased_push["encrypted_payload"] == acked.encrypted_payload
    assert stored["metadata"]["alias"] == "Rotated AWS"


def test_a_rename_from_a_device_that_holds_a_lost_key_does_not_put_back_a_payload_sealed_under_it(
    tmp_path: Path,
) -> None:
    """Support reset the account's master password and the user set a new one on another device, where the
    connection's credentials were entered again. This device has yet to check its key, and still holds the
    payload that was sealed under the lost one."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    lost_key = load_dek(store.paths, user_id)
    assert lost_key is not None
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    payload_under_the_lost_key = _stored_document(cli, email, connection_id)["encrypted_payload"]
    cli.reset_master_password_as_support(email)
    new_key = generate_dek()
    cli.sync_bundle_by_email[email] = wrap_dek_to_bundle_json(new_key, SecretStr("a new master password"), key_epoch=1)
    payload_under_the_new_key = b64encode(
        encrypt_secrets(new_key, json.dumps(_ROTATED_AWS_CREDENTIALS.to_plaintext_dict()).encode("utf-8"))
    ).decode("ascii")
    server_row = _stored_document(cli, email, connection_id)
    server_row["revision"] = int(str(server_row["revision"])) + 1
    server_row["encrypted_payload"] = payload_under_the_new_key

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed AWS")
    store.push_dirty(user_id, email)

    stored = _stored_document(cli, email, connection_id)
    assert stored["metadata"]["alias"] == "Renamed AWS"
    assert stored["encrypted_payload"] == payload_under_the_new_key
    assert all(push.get("encrypted_payload") != payload_under_the_lost_key for push in cli.document_pushes[1:])
    # The row this device keeps is the one the connector holds, which its lost key does not open.
    (record,) = store.list_connections(user_id)
    assert record.encrypted_payload == payload_under_the_new_key
    assert store.decrypt_credentials(user_id, record) is None


def test_a_push_that_leaves_the_payload_out_is_not_refused_for_an_account_with_no_master_password(
    tmp_path: Path,
) -> None:
    """The connector refuses a payload from an account that has no key bundle. A released desktop can leave
    such an account holding one all the same, and a rename of that connection stores none."""
    cli = make_fake_imbue_cloud_cli()
    store = make_connection_store_for_test(tmp_path, cli)
    user_id, email = _unlocked_account(store)
    connection_id = _add_aws(store, user_id)
    store.push_connection(user_id, email, str(connection_id))
    payload_before = _stored_document(cli, email, connection_id)["encrypted_payload"]
    del cli.sync_bundle_by_email[email]

    rename_connection_for_test(store, user_id, str(connection_id), "Renamed AWS")
    store.push_dirty(user_id, email)

    stored = _stored_document(cli, email, connection_id)
    assert (stored["metadata"]["alias"], stored["revision"]) == ("Renamed AWS", 2)
    assert stored["encrypted_payload"] == payload_before
    assert store.list_connections(user_id)[0].is_dirty is False


def _forget_the_note_of_the_sealing_key(store: ConnectionStore, user_id: str) -> None:
    """Leave the account's replica as a build from before a row noted the key its payload was sealed under wrote it."""
    replica_path = store._replica_path(user_id)
    replica = json.loads(replica_path.read_text())
    for entry in replica["connections"]:
        del entry["sealed_under_key_check"]
    replica_path.write_text(json.dumps(replica))


def test_a_never_acknowledged_row_of_an_earlier_build_carries_its_payload_and_names_the_key_that_opens_it(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    user_id, email = _unlocked_account(make_connection_store_for_test(tmp_path, cli))
    connection_id = _add_aws(make_connection_store_for_test(tmp_path, cli), user_id)
    _forget_the_note_of_the_sealing_key(make_connection_store_for_test(tmp_path, cli), user_id)
    store = make_connection_store_for_test(tmp_path, cli)
    (record,) = store.list_connections(user_id)
    assert (record.sealed_under_key_check, record.revision) == (None, 0)
    dek = load_dek(store.paths, user_id)
    assert dek is not None

    store.push_connection(user_id, email, str(connection_id))

    (push,) = cli.document_pushes
    assert push["encrypted_payload"] == record.encrypted_payload
    assert push["sealing_key_check"] == b64encode(compute_key_check(dek)).decode("ascii")


def test_a_never_acknowledged_row_whose_payload_the_held_key_does_not_open_names_no_key(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    user_id, email = _unlocked_account(make_connection_store_for_test(tmp_path, cli))
    connection_id = _add_aws(make_connection_store_for_test(tmp_path, cli), user_id)
    _forget_the_note_of_the_sealing_key(make_connection_store_for_test(tmp_path, cli), user_id)
    store = make_connection_store_for_test(tmp_path, cli)
    # The device has come to hold another key since the row was sealed.
    write_dek(store.paths, user_id, generate_dek())
    (record,) = store.list_connections(user_id)

    store.push_connection(user_id, email, str(connection_id))

    (push,) = cli.document_pushes
    assert push["encrypted_payload"] == record.encrypted_payload
    assert "sealing_key_check" not in push
