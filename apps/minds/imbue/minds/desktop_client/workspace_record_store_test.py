import hashlib
import json
import os
import threading
from base64 import b64decode
from base64 import b64encode
from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env
from imbue.minds.desktop_client.backup_env_store import canonical_env_path
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import read_archived_envs_by_repository
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_CLOUD_PROVIDER_NAME
from imbue.minds.desktop_client.conftest import TEST_MASTER_PASSWORD
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_resolver_with_labelled_cloud_workspace
from imbue.minds.desktop_client.conftest import make_sync_test_device
from imbue.minds.desktop_client.conftest import plant_cloud_workspace_record
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.conftest import rewrite_record_as_a_newer_app
from imbue.minds.desktop_client.conftest import rewrite_record_secrets_as_another_client
from imbue.minds.desktop_client.conftest import seed_provider_snapshots
from imbue.minds.desktop_client.conftest import unlock_account_with_master_password_for_test
from imbue.minds.desktop_client.conftest import write_replica_as_an_earlier_build
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import read_bundle_mirror
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_dek
from imbue.minds.desktop_client.host_access_material import HostAccessMaterial
from imbue.minds.desktop_client.host_access_material import derive_openssh_public_key_line
from imbue.minds.desktop_client.imbue_cloud_cli import SyncRecordsPullResult
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for
from imbue.minds.desktop_client.testing import build_resolver_restarted_after_discovering
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import generate_test_ssh_private_key
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_DESTROYED
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceLabelCorrection
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import WorkspaceSecretsPayload
from imbue.minds.desktop_client.workspace_record_store import collect_ssh_key_material
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.desktop_client.workspace_record_store import host_access_material_from_payload
from imbue.minds.desktop_client.workspace_record_store import replica_record_from_wire
from imbue.minds.desktop_client.workspace_record_store import secrets_payload_content_hash
from imbue.minds.errors import SyncCryptoError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.host_key_store import HostKeyOrigin
from imbue.mngr.providers.host_key_store import pin_host_key
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecordPush

_EMAIL = "alice@example.com"


@pytest.fixture
def paths(tmp_path: Path) -> InstallationPaths:
    return InstallationPaths(data_dir=tmp_path)


def _make_store(
    paths: InstallationPaths,
    cli: FakeImbueCloudCli | None = None,
    # The provider this device's discovery places each workspace it knows on, by agent id.
    discovered_provider_kind_by_agent_id: Mapping[str, str] | None = None,
) -> WorkspaceRecordStore:
    return WorkspaceRecordStore(
        paths=paths,
        cli=cli if cli is not None else make_fake_imbue_cloud_cli(),
        device_id=device_id_for_test("store-test-1"),
        device_label="test-laptop",
        discovered_provider_kind_of=(
            discovered_provider_kind_by_agent_id.get if discovered_provider_kind_by_agent_id is not None else None
        ),
    )


def _agent_id() -> str:
    return f"agent-{uuid4().hex}"


def _user_id() -> str:
    return uuid4().hex


def test_upsert_local_record_pushes_and_acknowledges(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    record = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="ws", provider_kind="lima")

    store.upsert_local_record(user_id, _EMAIL, record)

    stored = store.list_records(user_id)
    assert len(stored) == 1
    assert stored[0].revision == 1
    assert not stored[0].is_dirty
    assert cli.sync_records_by_email[_EMAIL][record.agent_id]["display_name"] == "ws"


def test_upsert_local_record_queues_when_offline(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.is_sync_offline = True
    store = _make_store(paths, cli)
    user_id = _user_id()
    record = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="ws", provider_kind="lima")

    store.upsert_local_record(user_id, _EMAIL, record)

    stored = store.list_records(user_id)
    assert stored[0].is_dirty
    assert stored[0].revision == 0

    # Connectivity returns; push_dirty flushes the queue.
    cli.is_sync_offline = False
    store.push_dirty(user_id, _EMAIL)
    assert not store.list_records(user_id)[0].is_dirty
    assert record.agent_id in cli.sync_records_by_email[_EMAIL]


def test_push_rebases_once_on_revision_conflict(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    # Server already at revision 5 (e.g. pushed by another device).
    cli.sync_records_by_email[_EMAIL] = {
        agent_id: ReplicaRecord(host_id="host-1", agent_id=agent_id, display_name="old", provider_kind="lima").to_wire(
            5
        )
    }
    record = ReplicaRecord(host_id="host-1", agent_id=agent_id, display_name="new", provider_kind="lima")

    store.upsert_local_record(user_id, _EMAIL, record)

    assert cli.sync_records_by_email[_EMAIL][agent_id]["display_name"] == "new"
    assert cli.sync_records_by_email[_EMAIL][agent_id]["revision"] == 6
    assert store.list_records(user_id)[0].revision == 6


def test_replica_persists_across_store_instances(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    record = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="ws", provider_kind="lima")
    store.upsert_local_record(user_id, _EMAIL, record)

    reloaded = _make_store(paths, cli)
    assert reloaded.list_records(user_id)[0].display_name == "ws"


def test_replica_load_keeps_the_active_row_when_a_legacy_file_duplicates_a_workspace(
    paths: InstallationPaths,
) -> None:
    # A legacy host-keyed replica can hold two rows for one workspace after a
    # machine move: the ACTIVE new-host row and a tombstoned old-host row. The
    # ACTIVE row must win regardless of file order.
    user_id = _user_id()
    agent_id = _agent_id()
    active = ReplicaRecord(host_id="host-new", agent_id=agent_id, display_name="ws", provider_kind="lima")
    tombstone = ReplicaRecord(
        host_id="host-old", agent_id=agent_id, display_name="ws", provider_kind="lima", state=RECORD_STATE_DESTROYED
    )
    records_dir = paths.data_dir / "workspace_records"
    records_dir.mkdir(parents=True)
    for ordering in ([active, tombstone], [tombstone, active]):
        (records_dir / f"{user_id}.json").write_text(
            json.dumps({"records": [record.model_dump(mode="json") for record in ordering]})
        )
        store = _make_store(paths)
        loaded = store.list_records(user_id)
        assert len(loaded) == 1
        assert loaded[0].state == RECORD_STATE_ACTIVE
        assert loaded[0].host_id == "host-new"


def test_pull_merges_server_rows_and_drops_deleted_clean_rows(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    kept = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="kept", provider_kind="lima")
    dropped = ReplicaRecord(host_id="host-2", agent_id=_agent_id(), display_name="dropped", provider_kind="lima")
    store.upsert_local_record(user_id, _EMAIL, kept)
    store.upsert_local_record(user_id, _EMAIL, dropped)

    # The server loses host-2's workspace (deleted from another device) and gains host-3's.
    del cli.sync_records_by_email[_EMAIL][dropped.agent_id]
    remote = ReplicaRecord(
        host_id="host-3", agent_id=_agent_id(), display_name="remote", provider_kind="lima", device_label="desktop"
    )
    cli.sync_records_by_email[_EMAIL][remote.agent_id] = remote.to_wire(1)

    store.pull(user_id, _EMAIL)

    by_host = {record.host_id: record for record in store.list_records(user_id)}
    assert set(by_host.keys()) == {"host-1", "host-3"}
    assert by_host["host-3"].device_label == "desktop"
    assert not by_host["host-3"].is_dirty


def test_pull_reports_the_accounts_shared_workspaces_alongside_the_records(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    shared_agent_id = _agent_id()
    cli.shared_agent_ids_by_email[_EMAIL] = {shared_agent_id}

    outcome = store.pull(_user_id(), _EMAIL)

    assert outcome is not None
    assert outcome.shared_agent_ids == (shared_agent_id,)
    cli.is_sync_offline = True
    assert store.pull(_user_id(), _EMAIL) is None


def test_pull_keeps_dirty_local_rows(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.is_sync_offline = True
    store = _make_store(paths, cli)
    user_id = _user_id()
    record = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="queued", provider_kind="lima")
    store.upsert_local_record(user_id, _EMAIL, record)

    cli.is_sync_offline = False
    store.pull(user_id, _EMAIL)

    assert store.list_records(user_id)[0].display_name == "queued"
    assert store.list_records(user_id)[0].is_dirty


@pytest.mark.witnesses(
    "remote-compatibility.newer-records-read-only", partial="covers pull adoption of newer rows only"
)
def test_pull_adopts_a_newer_format_server_row_over_dirty_local_changes(paths: InstallationPaths) -> None:
    """A dirty row whose server counterpart is newer-format must not wedge: the server row wins.

    This app can never push the pending local change (the connector's
    terminal record_format_too_new refusal), so keeping the row dirty would
    block every future pull of it and the read-only gates would never engage.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.is_sync_offline = True
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    record = ReplicaRecord(host_id="host-1", agent_id=agent_id, display_name="queued", provider_kind="lima")
    store.upsert_local_record(user_id, _EMAIL, record)
    assert store.list_records(user_id)[0].is_dirty

    cli.is_sync_offline = False
    cli.sync_records_by_email[_EMAIL] = {
        agent_id: {
            "host_id": "host-1",
            "agent_id": agent_id,
            "display_name": "renamed by a newer client",
            "provider_kind": "lima",
            "state": RECORD_STATE_ACTIVE,
            "revision": 7,
            "record_format": 2,
        }
    }

    assert store.pull(user_id, _EMAIL) is not None

    (pulled,) = store.list_records(user_id)
    assert pulled.record_format == 2
    assert pulled.display_name == "renamed by a newer client"
    assert not pulled.is_dirty


def test_pull_drops_the_secrets_actions_owed_to_a_row_a_newer_app_has_since_written(
    paths: InstallationPaths,
) -> None:
    """This app can never write such a record, so an action kept for it would be owed for good, and applied
    with this device's files as they are once the app is updated."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": "RESTIC_REPOSITORY=x\n"}
    )
    store.pull(user_id, _EMAIL)
    # A locked device keeps what it owes the record's secrets without the row being dirty.
    delete_dek(paths, user_id)
    store.archive_backup_credentials(str(agent_id), _EMAIL)
    (owing,) = store.list_records(user_id)
    assert (owing.pending_secrets_actions, owing.is_dirty) == (
        (RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,),
        False,
    )

    with capture_loguru(level="WARNING") as log_output:
        rewrite_record_as_a_newer_app(cli, store, user_id, _EMAIL, agent_id)

    (pulled,) = store.list_records(user_id)
    assert pulled.record_format == SUPPORTED_RECORD_FORMAT + 1
    assert (pulled.pending_secrets_actions, pulled.is_dirty) == ((), False)
    assert f"Dropping unpushed local changes for machine {agent_id}" in log_output.getvalue()


def test_associations_view_reflects_active_records_only(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    active_agent = _agent_id()
    destroyed_agent = _agent_id()
    store.upsert_local_record(
        user_id, _EMAIL, ReplicaRecord(host_id="host-1", agent_id=active_agent, provider_kind="lima")
    )
    store.upsert_local_record(
        user_id,
        _EMAIL,
        ReplicaRecord(host_id="host-2", agent_id=destroyed_agent, provider_kind="lima", state=RECORD_STATE_DESTROYED),
    )

    assert store.associations_view() == {user_id: [active_agent]}
    assert store.find_active_record(active_agent) is not None
    assert store.find_active_record(destroyed_agent) is None


def test_associate_and_disassociate_via_resolver(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))

    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert store.associations_view() == {user_id: [str(agent_id)]}
    server_rows = cli.sync_records_by_email[_EMAIL]
    assert len(server_rows) == 1

    store.disassociate_workspace_or_raise(user_id, _EMAIL, str(agent_id))
    assert store.associations_view() == {}
    assert cli.sync_records_by_email[_EMAIL] == {}


def test_associate_offline_raises_and_leaves_no_record(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.is_sync_offline = True
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))

    with pytest.raises(WorkspaceSyncError):
        store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert store.list_records(user_id) == []
    assert store.associations_view() == {}


def test_associate_offline_over_a_tombstone_this_device_holds_puts_the_tombstone_back(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="back-again"))
    cli.sync_records_by_email[_EMAIL] = {
        str(agent_id): ReplicaRecord(
            host_id="host-old", agent_id=str(agent_id), display_name="gone", state=RECORD_STATE_DESTROYED
        ).to_wire(4)
    }
    store.pull(user_id, _EMAIL)
    rows_before = store.list_records(user_id)
    assert [row.state for row in rows_before] == [RECORD_STATE_DESTROYED]
    cli.is_sync_offline = True

    with pytest.raises(WorkspaceSyncError):
        store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert store.list_records(user_id) == rows_before
    assert store.associations_view() == {}


def test_associate_that_cannot_read_this_devices_key_raises_and_leaves_no_record(paths: InstallationPaths) -> None:
    """The association is kept in the replica before it is written, and an active row is what makes a
    workspace read as associated, so a write that fails on this device's own key file takes it out again."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    key_path = dek_file_path(paths, user_id)
    key_path.write_bytes(key_path.read_bytes()[:-1])

    with pytest.raises(SyncCryptoError):
        store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert store.list_records(user_id) == []
    assert cli.sync_records_by_email.get(_EMAIL, {}) == {}


def test_associate_unknown_workspace_raises(paths: InstallationPaths) -> None:
    store = _make_store(paths)
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    with pytest.raises(WorkspaceSyncError):
        store.associate_workspace_or_raise(_user_id(), _EMAIL, str(AgentId.generate()), resolver)


def test_associate_while_owned_by_other_account_raises(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    owner = _user_id()
    other = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    store.associate_workspace_or_raise(owner, _EMAIL, str(agent_id), resolver)

    with pytest.raises(WorkspaceSyncError):
        store.associate_workspace_or_raise(other, "bob@example.com", str(agent_id), resolver)


def test_tombstone_record_keeps_row_and_secrets(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    cli.sync_records_by_email[_EMAIL] = {
        agent_id: ReplicaRecord(
            host_id="host-1", agent_id=agent_id, provider_kind="lima", encrypted_secrets="c2VjcmV0"
        ).to_wire(1)
    }
    store.pull(user_id, _EMAIL)

    store.tombstone_record(user_id, _EMAIL, agent_id)

    records = store.list_records(user_id)
    assert records[0].state == RECORD_STATE_DESTROYED
    assert records[0].encrypted_secrets == "c2VjcmV0"
    assert cli.sync_records_by_email[_EMAIL][agent_id]["state"] == "destroyed"
    assert cli.sync_records_by_email[_EMAIL][agent_id]["encrypted_secrets"] == "c2VjcmV0"


def test_associating_a_workspace_writes_its_backup_env_into_the_records_secrets(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    env_text = "RESTIC_REPOSITORY=s3:https://r2.example/bucket\nRESTIC_PASSWORD=abc123\n"
    write_canonical_env(paths, agent_id, env_text)

    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {"payload_format": 1, "restic_env": env_text}


def test_build_record_stamps_backup_bucket_from_canonical_env(paths: InstallationPaths) -> None:
    store = _make_store(paths)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    write_canonical_env(
        paths,
        agent_id,
        f"RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/abc123--{agent_id}\nRESTIC_PASSWORD=pw\n",
    )

    record = store.build_record_from_resolver(user_id, str(agent_id), resolver)

    assert record is not None
    assert record.backup_bucket == f"abc123--{agent_id}"


def test_reconcile_follows_the_canonical_env_to_a_new_backup_location(paths: InstallationPaths) -> None:
    # The backup-store migration (and any destination change) rewrites the
    # canonical env; the record's backup_bucket must follow it, since the
    # connector's reapers and legacy sweep read the location from the record.
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="migrating-ws"))
    write_canonical_env(
        paths,
        agent_id,
        f"RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/abc123--{agent_id}\nRESTIC_PASSWORD=pw\n",
    )
    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["backup_bucket"] == f"abc123--{agent_id}"

    user_segment = user_id.replace("-", "")
    write_canonical_env(
        paths,
        agent_id,
        f"RESTIC_REPOSITORY=rest:https://backups.example.com/{user_segment}/{agent_id}/\nRESTIC_PASSWORD=pw\n",
    )
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["backup_bucket"] == f"{user_segment}/{agent_id}"

    # A device without the canonical env does not know the location and
    # must not clear what was recorded.
    canonical_env_path(paths, agent_id).unlink()
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["backup_bucket"] == f"{user_segment}/{agent_id}"


def test_build_record_without_canonical_env_has_no_backup_bucket(paths: InstallationPaths) -> None:
    store = _make_store(paths)
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))

    record = store.build_record_from_resolver(_user_id(), str(agent_id), resolver)

    assert record is not None
    assert record.backup_bucket is None


def test_associating_a_workspace_under_an_account_with_no_master_password_writes_no_secrets(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None


def test_reconcile_migrates_legacy_associations_and_retires_the_file(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="legacy-ws"))
    (paths.data_dir / "workspace_associations.json").write_text(json.dumps({user_id: [str(agent_id)]}))

    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.associations_view() == {user_id: [str(agent_id)]}
    assert not (paths.data_dir / "workspace_associations.json").exists()
    assert (paths.data_dir / "workspace_associations.json.pre-sync").exists()
    assert str(agent_id) in {row["agent_id"] for row in cli.sync_records_by_email[_EMAIL].values()}

    # A second reconcile is a no-op (idempotent).
    store.reconcile({user_id: _EMAIL}, resolver)
    assert len(cli.sync_records_by_email[_EMAIL]) == 1


def test_reconcile_migrates_sessions_json_era_associations(paths: InstallationPaths) -> None:
    """The pre-associations-file layout (sessions.json identity records) converts too.

    An install whose associations were only ever written in the sessions.json
    era has no workspace_associations.json; its workspace_ids must still
    become records, and the file must retire so later passes cannot re-create
    deliberately disassociated records from it.
    """
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="old-ws"))
    (paths.data_dir / "sessions.json").write_text(
        json.dumps({user_id: {"user_id": user_id, "email": _EMAIL, "workspace_ids": [str(agent_id)]}})
    )

    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.associations_view() == {user_id: [str(agent_id)]}
    assert not (paths.data_dir / "sessions.json").exists()
    assert (paths.data_dir / "sessions.json.pre-sync").exists()
    assert str(agent_id) in {row["agent_id"] for row in cli.sync_records_by_email[_EMAIL].values()}


def test_read_legacy_associations_prefers_the_newer_file_over_sessions_json(paths: InstallationPaths) -> None:
    store = _make_store(paths)
    user_id = _user_id()
    (paths.data_dir / "workspace_associations.json").write_text(json.dumps({user_id: ["agent-new"]}))
    (paths.data_dir / "sessions.json").write_text(json.dumps({user_id: {"workspace_ids": ["agent-old"]}}))

    assert store.read_legacy_associations() == {user_id: ["agent-new"]}


def test_reconcile_keeps_legacy_file_until_every_entry_converts(paths: InstallationPaths) -> None:
    """A failed poll proves nothing: a legacy association whose machine was
    not discoverable (its provider errored) must survive for a later pass
    instead of being dropped when the file retires."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    legacy_path = paths.data_dir / "workspace_associations.json"
    legacy_path.write_text(json.dumps({user_id: [str(agent_id)]}))
    # Discovery completed, but a provider errored this poll, so absence from
    # the known ids proves nothing about the workspace.
    blocked_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    errored_name = ProviderInstanceName("lima")
    seed_provider_snapshots(
        blocked_resolver,
        error_by_provider_name={
            errored_name: DiscoveryError(type_name="RuntimeError", message="poll failed", provider_name=errored_name)
        },
    )

    store.reconcile({user_id: _EMAIL}, blocked_resolver)

    assert store.associations_view() == {}
    assert legacy_path.exists()

    # The next clean pass discovers the workspace: it converts and the file retires.
    healthy_resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="legacy-ws"))
    store.reconcile({user_id: _EMAIL}, healthy_resolver)
    assert store.associations_view() == {user_id: [str(agent_id)]}
    assert not legacy_path.exists()
    assert legacy_path.with_name(legacy_path.name + ".pre-sync").exists()


def test_reconcile_drops_legacy_association_when_only_unauthorized_providers_error(paths: InstallationPaths) -> None:
    """Providers without credentials error on every poll, so treating them as
    failed polls would keep a gone machine's legacy association in limbo
    forever; only a genuinely failed poll may block the drop."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    gone_agent_id = AgentId.generate()
    legacy_path = paths.data_dir / "workspace_associations.json"
    legacy_path.write_text(json.dumps({user_id: [str(gone_agent_id)]}))
    # Discovery completed and knows about a different workspace only; the sole
    # errored provider is unconfigured (not-authorized), not a failed poll.
    resolver = make_resolver_with_data(agents_json=make_agents_json(AgentId.generate(), host_name="other-ws"))
    unauthorized_name = ProviderInstanceName("aws-us-east-1")
    seed_provider_snapshots(
        resolver,
        error_by_provider_name={
            unauthorized_name: DiscoveryError(
                type_name="ProviderNotAuthorizedError",
                message="AWS credentials not configured",
                provider_name=unauthorized_name,
            )
        },
    )

    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.associations_view() == {}
    assert not legacy_path.exists()
    assert legacy_path.with_name(legacy_path.name + ".pre-sync").exists()


def test_reconcile_keeps_legacy_file_for_signed_out_accounts(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    signed_in_user_id = _user_id()
    signed_out_user_id = _user_id()
    agent_id = AgentId.generate()
    legacy_path = paths.data_dir / "workspace_associations.json"
    legacy_path.write_text(json.dumps({signed_in_user_id: [str(agent_id)], signed_out_user_id: [_agent_id()]}))
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="legacy-ws"))

    store.reconcile({signed_in_user_id: _EMAIL}, resolver)

    # The signed-in account's entry converted; the other account's entry
    # waits (retiring now would drop it before that account can sign in).
    assert store.associations_view() == {signed_in_user_id: [str(agent_id)]}
    assert legacy_path.exists()


def test_reconcile_does_not_churn_revisions_without_a_master_password(paths: InstallationPaths) -> None:
    """Metadata-only tier: pushes strip secrets from the wire, so repeated
    reconciles must not keep 're-adding' them (dirty-pushing a new revision
    every pass without ever converging)."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="churn-ws"))
    # No master password, and the default key is held: the secrets of a workspace on this computer stay here.
    store.reconcile_key_bundle(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)
    workspace_id = next(iter(cli.sync_records_by_email[_EMAIL]))
    revision_after_associate = cli.sync_records_by_email[_EMAIL][workspace_id]["revision"]

    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][workspace_id]["revision"] == revision_after_associate


def test_reconcile_tombstones_definitively_absent_local_rows(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    gone_agent = _agent_id()
    store.upsert_local_record(
        user_id,
        _EMAIL,
        ReplicaRecord(
            host_id="host-gone",
            agent_id=gone_agent,
            provider_kind="local",
            hosting_device_id=device_id_for_test("store-test-1"),
        ),
    )
    # Discovery completed and knows about a different workspace only.
    # make_resolver_with_data runs update_agents, which marks initial discovery complete.
    resolver = make_resolver_with_data(agents_json=make_agents_json(AgentId.generate(), host_name="other"))

    # Before the record's provider has produced a single snapshot, absence is
    # not evidence: the row must survive (the slow-first-poll startup race).
    store.reconcile({user_id: _EMAIL}, resolver)
    assert store.list_records(user_id)[0].state == RECORD_STATE_ACTIVE

    # Once the provider has reported a snapshot that lacks the host, the
    # absence is definitive and the row tombstones.
    resolver.update_providers(
        provider_name=ProviderInstanceName("local"),
        provider=None,
        error=None,
        last_snapshot_at=datetime.now(timezone.utc),
    )
    store.reconcile({user_id: _EMAIL}, resolver)
    assert store.list_records(user_id)[0].state == RECORD_STATE_DESTROYED


def test_locked_device_push_preserves_server_secrets(paths: InstallationPaths) -> None:
    """A locked device (no DEK, no bundle mirror) must pass pulled secrets
    through verbatim when it pushes a metadata change -- stripping them there
    would scrub secrets another device synced."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    remote = ReplicaRecord(
        host_id="host-cloud",
        agent_id=_agent_id(),
        display_name="old-name",
        provider_kind="imbue_cloud_alice",
        hosting_device_id=None,
        device_label="laptop",
        encrypted_secrets="b3BhcXVl",
    )
    cli.sync_records_by_email[_EMAIL] = {remote.agent_id: remote.to_wire(1)}
    store.pull(user_id, _EMAIL)

    pulled = store.list_records(user_id)[0]
    renamed = pulled.model_copy_update(to_update(pulled.field_ref().display_name, "new-name"))
    store.upsert_local_record(user_id, _EMAIL, renamed)

    server_row = cli.sync_records_by_email[_EMAIL][remote.agent_id]
    assert server_row["display_name"] == "new-name"
    assert server_row["encrypted_secrets"] == "b3BhcXVl"


def test_reconcile_does_not_tombstone_unenriched_create_seed_rows(paths: InstallationPaths) -> None:
    """A create-path seed row (empty provider_kind) must survive a reconcile
    that runs before discovery has seen the new machine -- 'absent from
    discovery' says nothing about a host discovery never enumerated."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    seed = ReplicaRecord(
        host_id="host-just-created",
        agent_id=_agent_id(),
        display_name="brand new",
        provider_kind="",
        hosting_device_id=device_id_for_test("store-test-1"),
        device_label="test-laptop",
    )
    store.upsert_local_record(user_id, _EMAIL, seed)
    # Discovery completed but has not caught up to the new workspace yet.
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    store.reconcile({user_id: _EMAIL}, resolver)

    records = store.list_records(user_id)
    assert len(records) == 1
    assert records[0].state == RECORD_STATE_ACTIVE


def test_reconcile_never_tombstones_rows_with_empty_provenance(paths: InstallationPaths) -> None:
    """Bug-era rows pushed with ``hosting_device_id=""`` (an install whose first
    session predated the device id Imbue Studio owns) attribute to no install, so
    absent-host tombstoning must leave them alone."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    remote = ReplicaRecord(
        host_id="host-idless",
        agent_id=_agent_id(),
        provider_kind="lima",
        hosting_device_id="",
        device_label="other-idless-install",
    )
    cli.sync_records_by_email[_EMAIL] = {remote.agent_id: remote.to_wire(1)}
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    store.reconcile({user_id: _EMAIL}, resolver)

    records = store.list_records(user_id)
    assert len(records) == 1
    assert records[0].state == RECORD_STATE_ACTIVE


def test_reconcile_does_not_tombstone_other_device_rows(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    remote = ReplicaRecord(
        host_id="host-remote",
        agent_id=_agent_id(),
        provider_kind="lima",
        hosting_device_id="some-other-device",
        device_label="desktop",
    )
    cli.sync_records_by_email[_EMAIL] = {remote.agent_id: remote.to_wire(1)}
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    store.reconcile({user_id: _EMAIL}, resolver)

    records = store.list_records(user_id)
    assert len(records) == 1
    assert records[0].state == RECORD_STATE_ACTIVE


def test_reconcile_never_rewrites_a_row_another_device_hosts_even_when_discovery_still_lists_it(
    paths: InstallationPaths,
) -> None:
    """A stale discovery view of a machine hosted elsewhere must not make this device stamp itself as its host.

    Two devices doing that to one row flip its hosting device back and forth,
    one revision per sync pass, forever.
    """
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    remote = ReplicaRecord(
        host_id="host-remote",
        agent_id=str(agent_id),
        display_name="elsewhere",
        provider_kind="aws_" + "0" * 32,
        hosting_device_id="some-other-device",
        device_label="desktop",
    )
    cli.sync_records_by_email[_EMAIL] = {remote.agent_id: remote.to_wire(1)}
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="elsewhere"))

    store.reconcile({user_id: _EMAIL}, resolver)

    (record,) = store.list_records(user_id)
    assert record.hosting_device_id == "some-other-device"
    assert record.is_dirty is False
    assert record.revision == 1


def _make_mngr_profile_dir(tmp_path: Path) -> tuple[Path, Path]:
    """A minimal mngr host dir with one active profile; returns (mngr_host_dir, profile_dir)."""
    mngr_dir = tmp_path / "mngr"
    profile_dir = mngr_dir / "profiles" / "profile1"
    profile_dir.mkdir(parents=True)
    (mngr_dir / "config.toml").write_text('profile = "profile1"\n')
    return mngr_dir, profile_dir


def _make_per_host_key_dir(profile_dir: Path, host_id: str) -> Path:
    host_dir = profile_dir / "providers" / "imbue_cloud_alice" / "imbue_cloud_alice" / "hosts" / host_id
    host_dir.mkdir(parents=True)
    return host_dir


def test_collect_ssh_key_material_finds_per_host_keys(tmp_path: Path) -> None:
    mngr_dir, profile_dir = _make_mngr_profile_dir(tmp_path)
    host_dir = _make_per_host_key_dir(profile_dir, "host-abc")
    (host_dir / "ssh_key").write_text("PRIVATE-KEY-BYTES")
    (host_dir / "known_hosts").write_text("[1.2.3.4]:2222 ssh-ed25519 AAAA")

    private_key, known_hosts = collect_ssh_key_material(mngr_dir, "host-abc")

    assert private_key == "PRIVATE-KEY-BYTES"
    assert known_hosts == "[1.2.3.4]:2222 ssh-ed25519 AAAA\n"


def test_collect_ssh_key_material_renders_clean_pins_from_the_store(tmp_path: Path) -> None:
    """The record carries the store's current pins -- one per (endpoint, keytype) --
    not the file's raw lines: a stale duplicate an old append-only writer left in
    the file collapses to the live pin instead of entering the record."""
    mngr_dir, profile_dir = _make_mngr_profile_dir(tmp_path)
    host_id = HostId.generate()
    host_dir = _make_per_host_key_dir(profile_dir, str(host_id))
    (host_dir / "ssh_key").write_text("PRIVATE-KEY-BYTES")
    (host_dir / "known_hosts").write_text(
        "[1.2.3.4]:22001 ssh-ed25519 AAAA-stale\n[1.2.3.4]:22001 ssh-ed25519 AAAA-live\n"
    )
    pin_host_key(host_dir / "known_hosts", "1.2.3.4", 23001, "ssh-ed25519 AAAA-vm", host_id, HostKeyOrigin.USER)

    _, known_hosts = collect_ssh_key_material(mngr_dir, str(host_id))

    assert known_hosts == "[1.2.3.4]:22001 ssh-ed25519 AAAA-live\n[1.2.3.4]:23001 ssh-ed25519 AAAA-vm\n"


def test_collect_ssh_key_material_never_collects_provider_wide_keys(tmp_path: Path) -> None:
    """A synced record may only ever carry a key that opens its one host -- the lima
    provider-wide root key (which opens ALL of the user's lima VMs) must not be
    collected even for lima-hosted workspaces."""
    mngr_dir, profile_dir = _make_mngr_profile_dir(tmp_path)
    lima_keys_dir = profile_dir / "providers" / "lima" / "lima" / "keys"
    lima_keys_dir.mkdir(parents=True)
    (lima_keys_dir / "root_ssh_key").write_text("PROVIDER-WIDE-KEY")
    (lima_keys_dir / "hosts").write_text("[127.0.0.1]:60022 ssh-ed25519 AAAA")

    assert collect_ssh_key_material(mngr_dir, "host-lima-1") == (None, None)


def test_collect_ssh_key_material_returns_none_when_uninitialized(tmp_path: Path) -> None:
    assert collect_ssh_key_material(tmp_path / "missing", "host-x") == (None, None)


def test_workspace_secrets_payload_tolerates_unknown_fields() -> None:
    """A payload written by a future Imbue Studio version must still parse here -- rejecting
    the whole blob would cost this install everything in it, including restic_env."""
    payload = WorkspaceSecretsPayload.model_validate_json(
        '{"restic_env": "RESTIC_REPOSITORY=s3:bucket", "future_field": {"nested": 1}}'
    )

    assert payload.restic_env == "RESTIC_REPOSITORY=s3:bucket"
    assert payload.ssh_private_key is None


def test_host_access_material_from_payload_falls_back_to_the_key_fields_under_an_unknown_layout() -> None:
    """A newer client keeps writing the imbue_cloud key fields beside a host_access this app cannot read;
    those fields (not the unknown material) are what get materialized here."""
    private_key = generate_test_ssh_private_key()
    known_hosts = f"[198.51.100.7]:22001 ssh-ed25519 AAAATESTPIN{uuid4().hex}\n"
    payload = WorkspaceSecretsPayload(
        payload_format=SUPPORTED_PAYLOAD_FORMAT + 1,
        ssh_private_key=private_key,
        ssh_known_hosts=known_hosts,
        host_access=HostAccessMaterial(layout="from_the_future", files={"future_key": "x"}, pins={}),
    )

    material = host_access_material_from_payload(payload)

    assert material is not None
    assert material.layout == "imbue_cloud"
    assert material.files["ssh_key"] == private_key
    assert material.files["ssh_key.pub"] == derive_openssh_public_key_line(private_key)
    assert material.pins == {"known_hosts": known_hosts}
    # Without the key fields there is nothing this app can apply.
    without_key_fields = payload.model_copy_update(to_update(payload.field_ref().ssh_private_key, None))
    assert host_access_material_from_payload(without_key_fields) is None


def test_reconcile_resurrects_a_locally_hosted_tombstone_whose_workspace_is_live(paths: InstallationPaths) -> None:
    """A DESTROYED row hosted here whose agent is live in discovery was tombstoned
    prematurely (e.g. by an install predating the per-provider snapshot gate) --
    the reconcile must re-activate and push it."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    live_agent = AgentId.generate()
    tombstoned = ReplicaRecord(
        host_id="host-back",
        agent_id=str(live_agent),
        display_name="docker-2",
        provider_kind="local",
        hosting_device_id=device_id_for_test("store-test-1"),
        state=RECORD_STATE_DESTROYED,
    )
    cli.sync_records_by_email[_EMAIL] = {tombstoned.agent_id: tombstoned.to_wire(4)}
    resolver = make_resolver_with_data(agents_json=make_agents_json(live_agent, host_name="docker-2"))

    store.reconcile({user_id: _EMAIL}, resolver)

    record = store.list_records(user_id)[0]
    assert record.state == RECORD_STATE_ACTIVE
    assert record.is_dirty is False
    assert cli.sync_records_by_email[_EMAIL][record.agent_id]["state"] == RECORD_STATE_ACTIVE


def test_reconcile_never_resurrects_while_a_destroy_is_in_flight(paths: InstallationPaths) -> None:
    """The destroy flow tombstones the record before the host actually goes down;
    a reconcile in that window must not undo the tombstone."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    doomed_agent = AgentId.generate()
    tombstoned = ReplicaRecord(
        host_id="host-doomed",
        agent_id=str(doomed_agent),
        provider_kind="local",
        hosting_device_id=device_id_for_test("store-test-1"),
        state=RECORD_STATE_DESTROYED,
    )
    cli.sync_records_by_email[_EMAIL] = {"host-doomed": tombstoned.to_wire(2)}
    (paths.data_dir / "destroying" / str(doomed_agent)).mkdir(parents=True)
    resolver = make_resolver_with_data(agents_json=make_agents_json(doomed_agent, host_name="doomed"))

    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.list_records(user_id)[0].state == RECORD_STATE_DESTROYED


def test_reconcile_never_resurrects_other_device_tombstones(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    foreign_agent = AgentId.generate()
    tombstoned = ReplicaRecord(
        host_id="host-foreign",
        agent_id=str(foreign_agent),
        provider_kind="local",
        hosting_device_id="device-someone-else",
        state=RECORD_STATE_DESTROYED,
    )
    cli.sync_records_by_email[_EMAIL] = {"host-foreign": tombstoned.to_wire(2)}
    resolver = make_resolver_with_data(agents_json=make_agents_json(foreign_agent, host_name="foreign"))

    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.list_records(user_id)[0].state == RECORD_STATE_DESTROYED


def _empty_complete_resolver(provider_names: tuple[str, ...]) -> MngrCliBackendResolver:
    """A resolver whose discovery completed cleanly and lists no workspaces at all."""
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    seed_provider_snapshots(
        resolver,
        error_by_provider_name={},
    )
    for provider_name in provider_names:
        resolver.update_providers(
            provider_name=ProviderInstanceName(provider_name),
            provider=None,
            error=None,
            last_snapshot_at=datetime.now(timezone.utc),
        )
    return resolver


def test_cloud_rows_are_never_tombstoned_as_definitively_absent(paths: InstallationPaths) -> None:
    """The tombstone-safety invariant for web-created / cloud workspaces.

    A cloud (imbue_cloud) row may be created by a device that never
    materializes its SSH key here, and its lease can be live while a listing
    pass transiently misses it -- so "absent from this device's discovery"
    must never tombstone it. Only the lease going away (server-driven) ends a
    cloud row's life.
    """
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    cli.add_account(user_id=user_id, email=_EMAIL)
    store = _make_store(paths, cli)

    cloud_host_id = f"host-{uuid4().hex}"
    cloud_record = ReplicaRecord(
        host_id=cloud_host_id,
        agent_id=_agent_id(),
        display_name="web-created",
        provider_kind="imbue_cloud_alice",
        hosting_device_id=None,
        device_label="web",
        state=RECORD_STATE_ACTIVE,
        revision=0,
        is_dirty=True,
    )
    local_host_id = f"host-{uuid4().hex}"
    local_record = ReplicaRecord(
        host_id=local_host_id,
        agent_id=_agent_id(),
        display_name="local-docker",
        provider_kind="docker",
        hosting_device_id=store.device_id,
        device_label="test-laptop",
        state=RECORD_STATE_ACTIVE,
        revision=0,
        is_dirty=True,
    )
    store.upsert_local_record(user_id, _EMAIL, cloud_record)
    store.upsert_local_record(user_id, _EMAIL, local_record)

    # Discovery completed cleanly for both providers and lists nothing.
    resolver = _empty_complete_resolver(("imbue_cloud_alice", "docker"))
    store.reconcile({user_id: _EMAIL}, resolver)

    pushed = cli.sync_records_by_email[_EMAIL]
    # The locally-hosted row IS tombstoned (the absent pass works)...
    assert pushed[local_record.agent_id]["state"] == RECORD_STATE_DESTROYED
    # ...but the cloud row survives untouched: never "definitively absent".
    assert pushed[cloud_record.agent_id]["state"] == RECORD_STATE_ACTIVE
    replica_states = {record.host_id: record.state for record in store.list_records(user_id)}
    assert replica_states[cloud_host_id] == RECORD_STATE_ACTIVE


@pytest.mark.witnesses("remote-compatibility.newer-record-push-refused")
@pytest.mark.witnesses("remote-compatibility.newer-records-read-only", partial="covers pushes only")
def test_upsert_refuses_a_record_with_a_newer_record_format(paths: InstallationPaths) -> None:
    store = _make_store(paths)
    too_new = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), provider_kind="lima", record_format=2)

    with pytest.raises(WorkspaceRecordTooNewError, match="update the app"):
        store.upsert_local_record(_user_id(), _EMAIL, too_new)


@pytest.mark.witnesses(
    "remote-compatibility.newer-records-read-only", partial="covers tombstone/disassociate/remove only"
)
def test_state_changing_operations_refuse_a_newer_format_record(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    # Seed via a pull of a server row written by a newer client: the pull
    # itself must tolerate the newer record_format (the record stays readable).
    cli.sync_records_by_email[_EMAIL] = {
        agent_id: {
            "host_id": "host-9",
            "agent_id": agent_id,
            "provider_kind": "lima",
            "state": RECORD_STATE_ACTIVE,
            "revision": 3,
            "record_format": 2,
        }
    }
    assert store.pull(user_id, _EMAIL) is not None

    with pytest.raises(WorkspaceRecordTooNewError):
        store.tombstone_record(user_id, _EMAIL, agent_id)
    with pytest.raises(WorkspaceRecordTooNewError):
        store.disassociate_workspace_or_raise(user_id, _EMAIL, agent_id)
    with pytest.raises(WorkspaceRecordTooNewError):
        store.remove_record_or_raise(user_id, _EMAIL, agent_id)
    # The record itself is untouched (still active, still present).
    kept = store.list_records(user_id)
    assert [r.state for r in kept] == [RECORD_STATE_ACTIVE]


def test_retire_record_leaves_an_existing_tombstone_and_its_retention_clock_alone(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    destroyed_at = "2026-01-02T03:04:05+00:00"
    cli.sync_records_by_email[_EMAIL] = {
        agent_id: {
            "host_id": "host-9",
            "agent_id": agent_id,
            "provider_kind": "lima",
            "state": RECORD_STATE_DESTROYED,
            "destroyed_at": destroyed_at,
            "encrypted_secrets": "encrypted-restic-env",
            "revision": 4,
        }
    }
    assert store.pull(user_id, _EMAIL) is not None

    store.retire_record_or_raise(user_id, _EMAIL, agent_id)

    [record] = store.list_records(user_id)
    assert record.state == RECORD_STATE_DESTROYED
    assert record.destroyed_at == destroyed_at
    assert record.revision == 4


def test_replica_record_from_wire_defaults_and_carries_record_format() -> None:
    defaulted = replica_record_from_wire({"host_id": "host-1", "agent_id": "a", "revision": 1})
    assert defaulted.record_format == 1
    carried = replica_record_from_wire({"host_id": "host-1", "agent_id": "a", "revision": 1, "record_format": 3})
    assert carried.record_format == 3
    assert carried.to_wire(2)["record_format"] == 3


def _plant_record_with_secrets(
    paths: InstallationPaths,
    cli: FakeImbueCloudCli,
    user_id: str,
    agent_id: AgentId,
    secrets: dict[str, object],
) -> MngrCliBackendResolver:
    """A record another client wrote, with ``secrets`` as its encrypted part, for a workspace this device discovers."""
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    dek = load_dek(paths, user_id)
    assert dek is not None
    cli.sync_records_by_email[_EMAIL] = {
        str(agent_id): ReplicaRecord(
            host_id="host-1",
            agent_id=str(agent_id),
            display_name="planted-ws",
            provider_kind="local",
            hosting_device_id=None,
            encrypted_secrets=encode_encrypted_secrets(dek, json.dumps(secrets).encode("utf-8")),
        ).to_wire(1)
    }
    return make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="planted-ws"))


def _stored_secrets(
    paths: InstallationPaths, cli: FakeImbueCloudCli, user_id: str, agent_id: str
) -> dict[str, object]:
    """The encrypted part of the record the fake connector holds, decrypted: its contents, without the record it names."""
    dek = load_dek(paths, user_id)
    assert dek is not None
    blob = cli.sync_records_by_email[_EMAIL][agent_id]["encrypted_secrets"]
    assert isinstance(blob, str)
    return without_sealed_for(json.loads(decrypt_secrets(dek, b64decode(blob))))


@pytest.mark.witnesses("remote-compatibility.newer-payloads-never-rewritten", partial="rewrite refusal only")
def test_the_sync_never_rewrites_secrets_of_a_newer_payload_format(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    newer_payload: dict[str, object] = {"payload_format": SUPPORTED_PAYLOAD_FORMAT + 1, "from_the_future": "keep"}
    resolver = _plant_record_with_secrets(paths, cli, user_id, agent_id, newer_payload)
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before


def test_turning_backups_off_leaves_secrets_of_a_newer_payload_format_and_still_writes_the_rest(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    newer_payload: dict[str, object] = {"payload_format": SUPPORTED_PAYLOAD_FORMAT + 1, "restic_env": "newer"}
    _plant_record_with_secrets(paths, cli, user_id, agent_id, newer_payload)
    store.pull(user_id, _EMAIL)
    blob_before = store.list_records(user_id)[0].encrypted_secrets
    # A rename is still owed when the backups are turned off, so one write carries the name and the archive.
    store.set_display_name(str(agent_id), None, "renamed")

    store.archive_backup_credentials(str(agent_id), _EMAIL)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert server_row["encrypted_secrets"] == blob_before
    assert server_row["display_name"] == "renamed"
    # The archive is kept for an app that can read the part, and not tried again on every pass.
    (row,) = store.list_records(user_id)
    assert row.pending_secrets_actions == (RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,)
    assert not row.is_dirty
    revision_after_the_rename = server_row["revision"]
    store.push_dirty(user_id, _EMAIL)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"] == revision_after_the_rename


@pytest.mark.witnesses("remote-compatibility.newer-payloads-never-rewritten", partial="unknown-key round-trip only")
def test_a_secrets_write_round_trips_unknown_payload_keys(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": 1, "added_by_a_newer_client": "must-survive"}
    )
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    write_canonical_env(paths, agent_id, env_text)

    store.reconcile({user_id: _EMAIL}, resolver)

    # The record gains what it lacked, and a field a newer client added rides through verbatim.
    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env": env_text,
        "added_by_a_newer_client": "must-survive",
    }


def test_a_secrets_write_keeps_the_format_of_host_access_it_carries_over(paths: InstallationPaths) -> None:
    """A device that collects no host access material of its own (here: no mngr profile) must not re-stamp a
    blob as format 1 while another device's format-2 host_access still rides in it."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    host_access = {"layout": "modal", "files": {"modal_ssh_key": "KEY"}, "pins": {}}
    resolver = _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": SUPPORTED_PAYLOAD_FORMAT, "host_access": host_access}
    )
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    store.reconcile({user_id: _EMAIL}, resolver)

    rewritten = _stored_secrets(paths, cli, user_id, str(agent_id))
    assert rewritten["restic_env"] == "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    assert rewritten["host_access"] == host_access
    assert rewritten["payload_format"] == SUPPORTED_PAYLOAD_FORMAT


def test_a_malformed_secrets_payload_is_reported_without_the_values_it_holds(paths: InstallationPaths) -> None:
    """A payload this app cannot read is left as stored, and the log says where it is malformed and no more:
    what stands in a field's place is still a backup password or a private key."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    malformed: dict[str, object] = {"payload_format": 1, "restic_env": {"RESTIC_PASSWORD": "hunter2-not-for-logs"}}
    resolver = _plant_record_with_secrets(paths, cli, user_id, agent_id, malformed)
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    with capture_loguru(level="WARNING") as log_output:
        store.reconcile({user_id: _EMAIL}, resolver)
        assert store.decrypt_record_secrets(user_id, store.list_records(user_id)[0]) is None

    logged = log_output.getvalue()
    assert f"Malformed secrets payload for machine {agent_id}: restic_env: string_type" in logged
    assert f"Malformed decrypted secrets payload for machine {agent_id}: restic_env: string_type" in logged
    assert "hunter2" not in logged
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before


def test_secrets_payload_content_hash_survives_the_blobs_key_sorting() -> None:
    """The collected payload lists per-host files in layout order; the decrypted one carries them sorted."""
    collected = WorkspaceSecretsPayload(
        payload_format=SUPPORTED_PAYLOAD_FORMAT,
        host_access=HostAccessMaterial(
            layout="modal",
            files={"modal_ssh_key": "private", "modal_ssh_key.pub": "public", "host_key": "host"},
            pins={"vps_known_hosts": "pin-a", "container_known_hosts": "pin-b"},
        ),
    )
    blob = json.dumps(json.loads(collected.model_dump_json()), sort_keys=True, separators=(",", ":"))
    decrypted = WorkspaceSecretsPayload.model_validate_json(blob)
    assert decrypted.host_access is not None and collected.host_access is not None
    assert list(decrypted.host_access.files) != list(collected.host_access.files)

    assert secrets_payload_content_hash(decrypted) == secrets_payload_content_hash(collected)


def test_a_rename_leaves_the_fields_it_did_not_change_as_the_connector_holds_them(paths: InstallationPaths) -> None:
    """A rename from a copy that predates another client's edit keeps that edit, and where the backups live,
    which no answer of the connector carries."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    bucket = f"abc123--{agent_id}"
    planted = ReplicaRecord(
        host_id="host-1", agent_id=agent_id, display_name="old-name", provider_kind="lima", backup_bucket=bucket
    )
    cli.sync_records_by_email[_EMAIL] = {agent_id: planted.to_wire(1)}
    store.pull(user_id, _EMAIL)
    pulled = store.list_records(user_id)[0]
    assert pulled.backup_bucket is None
    cli.sync_records_by_email[_EMAIL][agent_id] = {**planted.to_wire(2), "color": "#00ff00"}

    store.upsert_local_record(
        user_id, _EMAIL, pulled.model_copy_update(to_update(pulled.field_ref().display_name, "new-name"))
    )

    server_row = cli.sync_records_by_email[_EMAIL][agent_id]
    assert server_row["display_name"] == "new-name"
    assert server_row["color"] == "#00ff00"
    assert server_row["backup_bucket"] == bucket
    assert server_row["revision"] == 3


def test_upserting_a_record_that_changes_nothing_writes_nothing(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    record = ReplicaRecord(host_id="host-1", agent_id=_agent_id(), display_name="ws", provider_kind="lima")
    store.upsert_local_record(user_id, _EMAIL, record)
    acknowledged = store.list_records(user_id)[0]

    store.upsert_local_record(user_id, _EMAIL, acknowledged)

    assert cli.sync_records_by_email[_EMAIL][record.agent_id]["revision"] == 1
    assert not store.list_records(user_id)[0].is_dirty


def test_reconcile_does_not_churn_revisions_for_a_workspace_with_backups(paths: InstallationPaths) -> None:
    """The connector never answers where the backups live, so a pull must not make the next pass write it again."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="backed-up-ws"))
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    write_canonical_env(
        paths,
        agent_id,
        f"RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/abc123--{agent_id}\nRESTIC_PASSWORD=pw\n",
    )
    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)
    revision_after_associate = cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]

    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert server_row["revision"] == revision_after_associate
    assert server_row["backup_bucket"] == f"abc123--{agent_id}"


def test_the_digest_of_a_records_backup_credentials_is_answered_only_where_it_can_be_compared(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    with_credentials = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=p\n"
    _plant_record_with_secrets(paths, cli, user_id, with_credentials, {"payload_format": 1, "restic_env": env_text})
    without_credentials = AgentId.generate()
    newer_format = AgentId.generate()
    for agent_id, secrets in (
        (without_credentials, {"payload_format": 1, "ssh_private_key": "key"}),
        (newer_format, {"payload_format": 99, "restic_env": env_text}),
    ):
        dek = load_dek(paths, user_id)
        assert dek is not None
        planted = ReplicaRecord(
            host_id="host-1",
            agent_id=str(agent_id),
            encrypted_secrets=encode_encrypted_secrets(dek, json.dumps(secrets).encode("utf-8")),
        )
        cli.sync_records_by_email[_EMAIL][str(agent_id)] = planted.to_wire(1)
    store.pull(user_id, _EMAIL)

    # The digest a workspace answers of the same text, and '' for a record that holds none in use.
    assert store.backup_credentials_digest_in_record(str(with_credentials)) == env_content_sha256(env_text)
    assert store.backup_credentials_digest_in_record(str(without_credentials)) == ""
    # Nothing to compare: no record, a payload this app does not know, a change already owed, a locked device.
    assert store.backup_credentials_digest_in_record(str(AgentId.generate())) is None
    assert store.backup_credentials_digest_in_record(str(newer_format)) is None
    cli.is_sync_offline = True
    store.archive_backup_credentials(str(with_credentials), _EMAIL)
    assert store.backup_credentials_digest_in_record(str(with_credentials)) is None
    delete_dek(paths, user_id)
    assert store.backup_credentials_digest_in_record(str(without_credentials)) is None


def test_a_locked_device_keeps_an_owed_secrets_action_until_it_is_unlocked(paths: InstallationPaths) -> None:
    """A device is locked when it holds the account's mirror and no key file."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": "RESTIC_REPOSITORY=x\n", "kept": "yes"}
    )
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    store.pull(user_id, _EMAIL)
    delete_dek(paths, user_id)

    store.archive_backup_credentials(str(agent_id), _EMAIL)

    # Locked: the record's secrets cannot be read, so they are left as stored and the archive stays owed.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before
    assert store.list_records(user_id)[0].pending_secrets_actions == (
        RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,
    )

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))
    store.pull(user_id, _EMAIL)
    store.push_dirty(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "kept": "yes",
        "restic_env_archived": {"x": "RESTIC_REPOSITORY=x\n"},
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


@pytest.mark.parametrize("is_default_key_held", [False, True])
def test_without_a_master_password_no_action_is_owed_to_a_record_that_is_not_an_imbue_cloud_record(
    paths: InstallationPaths, is_default_key_held: bool
) -> None:
    """The secrets of a workspace that is not on Imbue Cloud, under an account with no master password,
    never leave the machine, so there is nothing to act on: whether or not the device holds the default key."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    if is_default_key_held:
        store.reconcile_key_bundle(user_id, _EMAIL)
    store.upsert_local_record(
        user_id, _EMAIL, ReplicaRecord(host_id="host-1", agent_id=agent_id, display_name="ws", provider_kind="lima")
    )

    store.archive_backup_credentials(agent_id, _EMAIL)

    (row,) = store.list_records(user_id)
    assert row.pending_secrets_actions == ()
    assert not row.is_dirty
    assert cli.sync_records_by_email[_EMAIL][agent_id]["encrypted_secrets"] is None


def test_a_backup_setup_told_before_the_account_had_a_master_password_does_not_undo_a_later_turn_off(
    paths: InstallationPaths,
) -> None:
    """A workspace that is not on Imbue Cloud owes its record nothing while the account has no master
    password. Kept, a setup told then would be applied with this device's env once the device is unlocked,
    over a turn-off another device has written to the record since the password was set."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    _plant_plain_record(cli, agent_id, provider_kind="docker")
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, env)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    assert store.list_records(user_id)[0].pending_secrets_actions == ()
    # Another device sets a master password, writes the credentials, and later turns the backups off.
    other_device_paths = InstallationPaths(data_dir=paths.data_dir / "another-device")
    other_device_dek = protect_account_for_test(cli, other_device_paths, user_id, _EMAIL)
    turned_off = {"payload_format": 1, "restic_env_archived": {"rest:https://backups.example/u/a": env}}
    _plant_plain_record(
        cli,
        agent_id,
        revision=3,
        provider_kind="docker",
        encrypted_secrets=encode_encrypted_secrets(other_device_dek, json.dumps(turned_off).encode("utf-8")),
    )

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))
    store.reconcile({user_id: _EMAIL}, resolver)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == turned_off


def test_secrets_stripped_by_a_reset_of_the_master_password_are_written_again_once_one_is_set(
    paths: InstallationPaths,
) -> None:
    """A reset strips every record's secrets, and a device that still holds them fills them again once the
    account has a master password that lets it."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    write_canonical_env(paths, agent_id, env_text)
    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)
    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {"payload_format": 1, "restic_env": env_text}

    cli.reset_master_password_as_support(_EMAIL)
    store.reconcile({user_id: _EMAIL}, resolver)

    # The account has no master password now, and this workspace is not on Imbue Cloud.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None
    assert store.list_records(user_id)[0].pending_secrets_actions == ()

    set_master_password(store, resolver, user_id, _EMAIL, SecretStr("a second password"))

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {"payload_format": 1, "restic_env": env_text}


def test_a_dirty_row_queued_by_an_earlier_build_is_written_as_every_field_it_holds(paths: InstallationPaths) -> None:
    """An earlier build marked a row dirty without saying which fields it changed, and meant all of them.
    The encrypted part it holds is not sent with them, and neither is a backup location it does not know."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = _agent_id()
    stored = ReplicaRecord(
        host_id="host-1",
        agent_id=agent_id,
        display_name="server-name",
        color="#111111",
        provider_kind="lima",
        backup_bucket=f"abc123--{agent_id}",
        encrypted_secrets="c2VjcmV0",
    )
    cli.sync_records_by_email[_EMAIL] = {agent_id: stored.to_wire(4)}
    queued = ReplicaRecord(
        host_id="host-1",
        agent_id=agent_id,
        display_name="queued-name",
        color=None,
        provider_kind="lima",
        encrypted_secrets="b2xkLWxvY2Fs",
        revision=3,
        is_dirty=True,
    )
    write_replica_as_an_earlier_build(paths, user_id, queued)
    store = _make_store(paths, cli)

    store.push_dirty(user_id, _EMAIL)

    server_row = cli.sync_records_by_email[_EMAIL][agent_id]
    assert server_row["display_name"] == "queued-name"
    assert server_row["color"] is None
    assert server_row["encrypted_secrets"] == "c2VjcmV0"
    assert server_row["backup_bucket"] == f"abc123--{agent_id}"
    assert server_row["revision"] == 5
    assert not store.list_records(user_id)[0].is_dirty


def _queue_a_backup_setup_as_an_earlier_build(
    paths: InstallationPaths, cli: FakeImbueCloudCli, user_id: str, agent_id: AgentId, stored_env: str, queued_env: str
) -> MngrCliBackendResolver:
    """A record that holds ``stored_env``, and the dirty row an earlier build left of it on this device after
    a backup setup here: ``queued_env`` in the env file and in an encrypted part the connector never got."""
    resolver = _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": stored_env}
    )
    dek = load_dek(paths, user_id)
    assert dek is not None
    write_canonical_env(paths, agent_id, queued_env)
    rebuilt_secrets = {"payload_format": 1, "restic_env": queued_env}
    write_replica_as_an_earlier_build(
        paths,
        user_id,
        ReplicaRecord(
            host_id="host-1",
            agent_id=str(agent_id),
            display_name="planted-ws",
            provider_kind="local",
            encrypted_secrets=encode_encrypted_secrets(dek, json.dumps(rebuilt_secrets).encode("utf-8")),
            revision=1,
            is_dirty=True,
        ),
    )
    return resolver


def test_a_backup_setup_an_earlier_build_never_wrote_is_kept_and_written_after_the_update(
    paths: InstallationPaths,
) -> None:
    """An earlier build kept a change of the secrets as a rebuilt encrypted part in its dirty row. The row's
    write is accepted at its own next revision, so nobody has moved the record since this device read it and
    the part was rebuilt here: the pass leaves this device's env as it is, and the next one writes it."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = AgentId.generate()
    stored_env = "RESTIC_REPOSITORY=s3:before\nRESTIC_PASSWORD=one\n"
    queued_env = "RESTIC_REPOSITORY=s3:after\nRESTIC_PASSWORD=two\n"
    resolver = _queue_a_backup_setup_as_an_earlier_build(paths, cli, user_id, agent_id, stored_env, queued_env)
    store = _make_store(paths, cli)

    store.reconcile({user_id: _EMAIL}, resolver)
    store.materialize_account_synced_secrets(user_id, _EMAIL)

    assert read_canonical_env(paths, agent_id) == queued_env
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)

    store.reconcile({user_id: _EMAIL}, resolver)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env": queued_env,
        "restic_env_archived": {"s3:before": stored_env},
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_backup_setup_an_earlier_build_never_wrote_does_not_replace_one_another_client_made_since(
    paths: InstallationPaths,
) -> None:
    """A record another client has moved since this device read it may hold the later change, so it stands,
    and this device takes its credentials, keeping its own as an archive."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = AgentId.generate()
    stored_env = "RESTIC_REPOSITORY=s3:before\nRESTIC_PASSWORD=one\n"
    queued_env = "RESTIC_REPOSITORY=s3:after\nRESTIC_PASSWORD=two\n"
    resolver = _queue_a_backup_setup_as_an_earlier_build(paths, cli, user_id, agent_id, stored_env, queued_env)
    other_clients_secrets = {"payload_format": 1, "restic_env": "RESTIC_REPOSITORY=s3:elsewhere\nRESTIC_PASSWORD=x\n"}
    dek = load_dek(paths, user_id)
    assert dek is not None
    rewrite_record_secrets_as_another_client(cli, _EMAIL, agent_id, dek, other_clients_secrets)
    store = _make_store(paths, cli)

    store.reconcile({user_id: _EMAIL}, resolver)
    store.materialize_account_synced_secrets(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == other_clients_secrets
    assert store.list_records(user_id)[0].pending_secrets_actions == ()
    assert read_canonical_env(paths, agent_id) == other_clients_secrets["restic_env"]
    assert read_archived_envs_by_repository(paths, agent_id) == {"s3:after": queued_env}


def test_a_tombstone_made_offline_is_written_as_the_state_alone_once_online(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = _agent_id()
    store.upsert_local_record(
        user_id, _EMAIL, ReplicaRecord(host_id="host-1", agent_id=agent_id, display_name="ws", provider_kind="lima")
    )
    cli.is_sync_offline = True
    store.tombstone_record(user_id, _EMAIL, agent_id)
    assert store.list_records(user_id)[0].dirty_fields == ("state",)

    # Another device renames the workspace before this one is back online.
    cli.is_sync_offline = False
    cli.sync_records_by_email[_EMAIL][agent_id] = {
        **cli.sync_records_by_email[_EMAIL][agent_id],
        "display_name": "renamed-elsewhere",
        "revision": 2,
    }
    store.push_dirty(user_id, _EMAIL)

    server_row = cli.sync_records_by_email[_EMAIL][agent_id]
    assert server_row["state"] == "destroyed"
    assert server_row["display_name"] == "renamed-elsewhere"
    assert server_row["revision"] == 3


def test_associating_a_workspace_whose_record_was_destroyed_elsewhere_makes_it_active_again(
    paths: InstallationPaths,
) -> None:
    """The connector holds a tombstone this device has not read yet. The association is built again on it,
    and names the state, so the record comes back active."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="back-again"))
    cli.sync_records_by_email[_EMAIL] = {
        str(agent_id): ReplicaRecord(
            host_id="host-old", agent_id=str(agent_id), display_name="gone", state=RECORD_STATE_DESTROYED
        ).to_wire(4)
    }

    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert server_row["state"] == RECORD_STATE_ACTIVE
    assert server_row["revision"] == 5
    assert store.find_active_record(str(agent_id)) is not None


def _plant_plain_record(
    cli: FakeImbueCloudCli, agent_id: AgentId, *, revision: int = 2, **fields: object
) -> dict[str, object]:
    """A record of this file's account on the fake connector that some client has written."""
    return plant_cloud_workspace_record(cli, _EMAIL, agent_id, revision=revision, **fields)


def test_a_rename_made_here_writes_the_name_to_the_record_and_names_no_other_field(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, color="#111111")
    store.pull(user_id, _EMAIL)
    # Another client recolours the workspace after this device last read the record.
    _plant_plain_record(cli, agent_id, revision=3, color="#222222")

    store.set_display_name(str(agent_id), _EMAIL, "renamed here")

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert server_row["display_name"] == "renamed here"
    assert server_row["color"] == "#222222"
    assert server_row["revision"] == 4
    (row,) = store.list_records(user_id)
    assert (row.display_name, row.color, row.is_dirty) == ("renamed here", "#222222", False)


def test_a_recolour_made_here_writes_the_colour_to_the_record(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)

    store.set_color(str(agent_id), _EMAIL, "#abcdef")

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert (server_row["color"], server_row["display_name"]) == ("#abcdef", "record name")


def test_a_rename_made_while_the_record_cannot_be_written_stays_owed_to_it(paths: InstallationPaths) -> None:
    """A rename made offline is not lost to the next pull, and is written over whatever the record then holds."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "renamed offline", "#333333")

    cli.is_sync_offline = True
    store.set_display_name(str(agent_id), _EMAIL, "renamed offline")
    (row,) = store.list_records(user_id)
    assert (row.display_name, row.dirty_fields) == ("renamed offline", ("display_name",))
    cli.is_sync_offline = False
    # Another client renamed it meanwhile; this device's later rename is the one that stands.
    _plant_plain_record(cli, agent_id, revision=3, display_name="renamed elsewhere", color="#333333")

    store.reconcile({user_id: _EMAIL}, resolver)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert (server_row["display_name"], server_row["color"]) == ("renamed offline", "#333333")
    assert store.label_correction_for(user_id, str(agent_id), resolver) is None


def test_a_rename_is_refused_for_a_record_a_newer_app_wrote(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, record_format=SUPPORTED_RECORD_FORMAT + 1)
    store.pull(user_id, _EMAIL)

    with pytest.raises(WorkspaceRecordTooNewError):
        store.set_display_name(str(agent_id), _EMAIL, "renamed here")
    with pytest.raises(WorkspaceRecordTooNewError):
        store.set_color(str(agent_id), _EMAIL, "#abcdef")

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "record name"
    assert store.list_records(user_id)[0].is_dirty is False


def test_a_rename_of_a_workspace_with_no_record_writes_no_record(paths: InstallationPaths) -> None:
    """A workspace under no account has no record, and the label inside its machine stays the truth for its name."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)

    store.set_display_name(_agent_id(), _EMAIL, "renamed here")
    store.set_color(_agent_id(), _EMAIL, "#abcdef")

    assert store.list_all_records() == {}
    assert cli.sync_records_by_email.get(_EMAIL, {}) == {}


def test_the_refresh_never_copies_a_differing_label_over_a_records_name_or_colour(paths: InstallationPaths) -> None:
    """The record is the truth for both: a rename another client wrote to it survives every pass of a
    device whose labels still say the old name, and the labels are what has to change."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    planted = _plant_plain_record(cli, agent_id, display_name="renamed on the web", color="#00ff00")
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "old label name", "#ff0000")

    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert (server_row["display_name"], server_row["color"]) == ("renamed on the web", "#00ff00")
    assert server_row["revision"] == planted["revision"]
    assert store.label_correction_for(user_id, str(agent_id), resolver) == WorkspaceLabelCorrection(
        agent_id=str(agent_id), display_name="renamed on the web", color="#00ff00"
    )


def test_the_refresh_fills_a_name_and_a_colour_the_record_lacks_from_the_labels(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, display_name="", color=None)
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "label name", "#ff0000")

    store.reconcile({user_id: _EMAIL}, resolver)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert (server_row["display_name"], server_row["color"]) == ("label name", "#ff0000")
    assert store.label_correction_for(user_id, str(agent_id), resolver) is None


def test_the_name_of_a_record_nobody_wrote_since_the_lease_is_filled_from_the_label(paths: InstallationPaths) -> None:
    """The connector names the record it makes with a lease after the machine's host name. Until a client
    has written the record, that is nobody's choice of name, and the label inside the machine is the truth."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, revision=1, display_name="my-ws", device_label="")
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "My Workspace")
    store.pull(user_id, _EMAIL)

    assert store.label_correction_for(user_id, str(agent_id), resolver) is None
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "My Workspace"
    assert store.label_correction_for(user_id, str(agent_id), resolver) is None


def test_no_label_follows_a_record_this_device_may_not_refresh(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    too_new_id, elsewhere_id, undiscovered_id, destroyed_id, followed_id = (AgentId.generate() for _ in range(5))
    _plant_plain_record(cli, too_new_id, record_format=SUPPORTED_RECORD_FORMAT + 1)
    _plant_plain_record(cli, elsewhere_id, provider_kind="lima", hosting_device_id="another-device")
    _plant_plain_record(cli, undiscovered_id)
    _plant_plain_record(cli, destroyed_id, state=RECORD_STATE_DESTROYED)
    _plant_plain_record(cli, followed_id)
    resolver = make_resolver_with_data(
        agents_json=make_agents_json(
            too_new_id,
            elsewhere_id,
            destroyed_id,
            followed_id,
            labels={"is_primary": "true", "workspace_display_name": "label name"},
            host_name="my-ws",
        )
    )
    store.pull(user_id, _EMAIL)

    assert store.list_label_corrections(user_id, resolver) == (
        WorkspaceLabelCorrection(agent_id=str(followed_id), display_name="record name", color=None),
    )


def test_a_records_malformed_colour_is_never_written_to_a_label(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, color="not a colour")
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name", "#ff0000")
    store.pull(user_id, _EMAIL)

    assert store.label_correction_for(user_id, str(agent_id), resolver) is None


def test_no_label_follows_a_field_of_a_dirty_row_that_was_not_changed_here(paths: InstallationPaths) -> None:
    """A pull leaves a dirty row alone, so its name can be older than the record's. A name changed on this
    device is the newest there is, and is followed."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, display_name="old name")
    store.pull(user_id, _EMAIL)
    new_labels = make_resolver_with_labelled_cloud_workspace(agent_id, "new name", "#00ff00")

    cli.is_sync_offline = True
    store.set_color(str(agent_id), _EMAIL, "#ff0000")
    assert store.label_correction_for(user_id, str(agent_id), new_labels) == WorkspaceLabelCorrection(
        agent_id=str(agent_id), display_name=None, color="#ff0000"
    )

    store.set_display_name(str(agent_id), _EMAIL, "renamed here")
    assert store.label_correction_for(user_id, str(agent_id), new_labels) == WorkspaceLabelCorrection(
        agent_id=str(agent_id), display_name="renamed here", color="#ff0000"
    )


def test_two_desktops_never_write_a_label_back_over_a_rename_in_the_record(tmp_path: Path) -> None:
    """Two desktops share one machine's labels and one record. A rename another client writes to the record
    reaches the labels through whichever desktop passes first, and neither ever writes the record again:
    there is nothing for them to flip back and forth."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = AgentId.generate()
    stores = [make_sync_test_device(tmp_path, name, cli)[0] for name in ("laptop", "desktop")]
    planted = _plant_plain_record(cli, agent_id, display_name="first name")
    old_labels = make_resolver_with_labelled_cloud_workspace(agent_id, "first name")
    for store in stores:
        store.reconcile({user_id: _EMAIL}, old_labels)
        assert store.label_correction_for(user_id, str(agent_id), old_labels) is None

    # The web renames: the record alone changes.
    renamed = _plant_plain_record(cli, agent_id, revision=int(str(planted["revision"])) + 1, display_name="web name")
    # The desktop that has not read the record yet sees nothing to do, and the one that has names the label.
    assert stores[1].label_correction_for(user_id, str(agent_id), old_labels) is None
    stores[0].reconcile({user_id: _EMAIL}, old_labels)
    assert stores[0].label_correction_for(user_id, str(agent_id), old_labels) == WorkspaceLabelCorrection(
        agent_id=str(agent_id), display_name="web name", color=None
    )

    # Once the label is written, both agree with the record, whichever order they pass in.
    new_labels = make_resolver_with_labelled_cloud_workspace(agent_id, "web name")
    for store in (stores[1], stores[0], stores[1]):
        store.reconcile({user_id: _EMAIL}, new_labels)
        assert store.label_correction_for(user_id, str(agent_id), new_labels) is None
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)] == renamed


def test_a_desktop_whose_copy_of_the_record_is_behind_never_writes_the_old_name_to_the_record(
    paths: InstallationPaths,
) -> None:
    """Another desktop renamed: the record and the label both say the new name. This one still holds the
    record's old name, which is why a pass makes labels follow only records it has just read. The old name
    is never written to the record."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, display_name="old name")
    store.pull(user_id, _EMAIL)
    renamed = _plant_plain_record(cli, agent_id, revision=3, display_name="new name")
    new_labels = make_resolver_with_labelled_cloud_workspace(agent_id, "new name")

    assert store.label_correction_for(user_id, str(agent_id), new_labels) == WorkspaceLabelCorrection(
        agent_id=str(agent_id), display_name="old name", color=None
    )
    store.reconcile({user_id: _EMAIL}, new_labels)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)] == renamed
    assert store.label_correction_for(user_id, str(agent_id), new_labels) is None


def test_the_latest_backup_change_told_while_offline_is_the_one_owed(paths: InstallationPaths) -> None:
    """An owed action is given this device's credentials when the write is made, so backups turned on,
    off and on again while offline must end as one set, not as a set followed by an archive."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    first_env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    second_env = "RESTIC_REPOSITORY=rest:https://backups.example/u/b/\nRESTIC_PASSWORD=second\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": first_env})
    store.pull(user_id, _EMAIL)

    cli.is_sync_offline = True
    store.set_backup_credentials(str(agent_id), _EMAIL)
    store.archive_backup_credentials(str(agent_id), _EMAIL)
    assert store.list_records(user_id)[0].pending_secrets_actions == (
        RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,
    )
    write_canonical_env(paths, agent_id, second_env)
    store.set_backup_credentials(str(agent_id), _EMAIL)
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    cli.is_sync_offline = False
    store.push_dirty(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env": second_env,
        "restic_env_archived": {"rest:https://backups.example/u/a": first_env},
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_backup_change_told_for_an_account_signed_out_here_stays_owed_until_it_signs_in(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": env})
    store.pull(user_id, _EMAIL)
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]

    store.archive_backup_credentials(str(agent_id), None)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before
    store.push_dirty(user_id, _EMAIL)
    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env_archived": {"rest:https://backups.example/u/a": env},
    }


def test_a_backup_change_told_while_this_devices_key_cannot_be_read_stays_owed(paths: InstallationPaths) -> None:
    """Whatever turned the backups off has finished by the time it tells the store, so a tell that cannot be
    written must not fail it. Here the write cannot read this device's key file."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": env})
    store.pull(user_id, _EMAIL)
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    key_path = dek_file_path(paths, user_id)
    key = key_path.read_bytes()
    key_path.write_bytes(key[:-1])

    store.archive_backup_credentials(str(agent_id), _EMAIL)

    assert store.list_records(user_id)[0].pending_secrets_actions == (
        RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,
    )
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before

    key_path.write_bytes(key)
    store.push_dirty(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env_archived": {"rest:https://backups.example/u/a": env},
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_row_whose_backup_env_cannot_be_read_does_not_stop_the_periodic_push(paths: InstallationPaths) -> None:
    """The periodic push reads this device's env for the credentials an owed action carries. A row whose
    env cannot be read stays owed, and the rows after it are still written."""
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode, so no failed read can be staged")
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    unreadable_id = AgentId.generate()
    renamed_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    _plant_record_with_secrets(paths, cli, user_id, unreadable_id, {"payload_format": 1})
    _plant_plain_record(cli, renamed_id)
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, unreadable_id, env)
    store.set_backup_credentials(str(unreadable_id), None)
    store.set_display_name(str(renamed_id), None, "renamed here")
    assert [row.agent_id for row in store.list_records(user_id)] == [str(unreadable_id), str(renamed_id)]
    env_path = canonical_env_path(paths, unreadable_id)
    env_path.chmod(0o000)
    try:
        store.push_dirty(user_id, _EMAIL)
    finally:
        env_path.chmod(0o600)

    assert cli.sync_records_by_email[_EMAIL][str(renamed_id)]["display_name"] == "renamed here"
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    assert _stored_secrets(paths, cli, user_id, str(unreadable_id)) == {"payload_format": 1}

    store.push_dirty(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(unreadable_id)) == {"payload_format": 1, "restic_env": env}
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_backup_change_is_not_told_to_a_record_a_newer_app_wrote(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id, record_format=SUPPORTED_RECORD_FORMAT + 1)
    store.pull(user_id, _EMAIL)

    store.set_backup_credentials(str(agent_id), _EMAIL)
    store.archive_backup_credentials(str(agent_id), _EMAIL)

    (row,) = store.list_records(user_id)
    assert (row.pending_secrets_actions, row.is_dirty) == ((), False)


def test_the_sync_fills_the_records_archive_from_this_devices_archived_envs(paths: InstallationPaths) -> None:
    """A device that used a repository before holds the only copy of its password until the record has it."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    old_env = "RESTIC_REPOSITORY=s3:https://storage.example/old\nRESTIC_PASSWORD=old\n"
    current_env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=current\n"
    resolver = _plant_record_with_secrets(
        paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": current_env}
    )
    write_canonical_env(paths, agent_id, old_env)
    archive_canonical_env(paths, agent_id, now=datetime.now(timezone.utc))
    write_canonical_env(paths, agent_id, current_env)

    store.reconcile({user_id: _EMAIL}, resolver)
    revision_after_fill = cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]
    store.reconcile({user_id: _EMAIL}, resolver)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env": current_env,
        "restic_env_archived": {"s3:https://storage.example/old": old_env},
    }
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"] == revision_after_fill


def test_a_row_of_a_released_desktop_keeps_its_stamped_hash_once_the_record_gains_an_archive() -> None:
    """The digest a released desktop stamped on a row covers no archive, so a record that gains one must
    not read as holding secrets this device has yet to apply."""
    released = WorkspaceSecretsPayload(payload_format=1, restic_env="RESTIC_REPOSITORY=x\n", ssh_private_key="KEY")
    with_archive = released.model_copy_update(
        to_update(released.field_ref().restic_env_archived, {"y": "RESTIC_REPOSITORY=y\n"})
    )

    assert secrets_payload_content_hash(with_archive) == secrets_payload_content_hash(released)
    # The digest as minds-v0.10.7 computes it for this payload.
    assert (
        secrets_payload_content_hash(released)
        == hashlib.sha256(
            b'{"restic_env":"RESTIC_REPOSITORY=x\\n","ssh_private_key":"KEY","ssh_known_hosts":null}'
        ).hexdigest()
    )


class _ChangingDuringPushCli(FakeImbueCloudCli):
    """A connector during or right after whose next write of a record something else happens on this device."""

    during_next_push: Callable[[], None] | None = Field(default=None, description="Run once, inside the next push")
    after_next_push: Callable[[], None] | None = Field(
        default=None, description="Run once, after the next push was stored and before its answer is handed back"
    )

    def sync_record_push(self, account: str, record: Mapping[str, object]) -> dict[str, object]:
        during_next_push = self.during_next_push
        self.during_next_push = None
        if during_next_push is not None:
            during_next_push()
        after_next_push = self.after_next_push
        self.after_next_push = None
        answer = super().sync_record_push(account, record)
        if after_next_push is not None:
            after_next_push()
        return answer


def test_a_backup_change_told_while_the_row_is_being_written_stays_owed(paths: InstallationPaths) -> None:
    """Whatever turns backups off tells the store once. A write of the same row that began before it,
    here a rename, must not answer as if it had delivered the archive too."""
    cli = _ChangingDuringPushCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": env})
    store.pull(user_id, _EMAIL)

    cli.during_next_push = lambda: store.archive_backup_credentials(str(agent_id), None)
    store.set_display_name(str(agent_id), _EMAIL, "renamed here")

    (row,) = store.list_records(user_id)
    assert row.pending_secrets_actions == (RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS,)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "renamed here"
    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {"payload_format": 1, "restic_env": env}

    store.push_dirty(user_id, _EMAIL)

    assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {
        "payload_format": 1,
        "restic_env_archived": {"rest:https://backups.example/u/a": env},
    }
    (row,) = store.list_records(user_id)
    assert (row.pending_secrets_actions, row.is_dirty, row.display_name) == ((), False, "renamed here")


def test_a_rename_made_while_the_row_is_being_written_stays_owed(paths: InstallationPaths) -> None:
    cli = _ChangingDuringPushCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)

    cli.during_next_push = lambda: store.set_display_name(str(agent_id), None, "second name")
    store.set_display_name(str(agent_id), _EMAIL, "first name")

    (row,) = store.list_records(user_id)
    assert (row.display_name, row.dirty_fields) == ("second name", ("display_name",))
    store.push_dirty(user_id, _EMAIL)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "second name"
    assert store.list_records(user_id)[0].is_dirty is False


def test_a_row_removed_while_an_earlier_row_was_being_written_is_not_written(paths: InstallationPaths) -> None:
    """The periodic push lists the rows that owe something and writes them one after another. A workspace
    taken out of its account while an earlier row is written has no record at the connector any more, and
    a write of the listed row would be stored there as a new one."""
    cli = _ChangingDuringPushCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    written_id, removed_id = AgentId.generate(), AgentId.generate()
    for agent_id in (written_id, removed_id):
        _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    for agent_id in (written_id, removed_id):
        store.set_display_name(str(agent_id), None, "renamed here")
    assert [row.agent_id for row in store.list_records(user_id)] == [str(written_id), str(removed_id)]

    cli.during_next_push = lambda: store.disassociate_workspace_or_raise(user_id, _EMAIL, str(removed_id))
    store.push_dirty(user_id, _EMAIL)

    assert {agent_id: record["display_name"] for agent_id, record in cli.sync_records_by_email[_EMAIL].items()} == {
        str(written_id): "renamed here"
    }
    assert [row.agent_id for row in store.list_records(user_id)] == [str(written_id)]


def test_a_row_removed_while_it_was_being_written_is_not_put_back(paths: InstallationPaths) -> None:
    """The write reached the connector, and the workspace was taken out of its account before the push
    took the answer. The answer is of a record that is gone, and is not kept as a row."""
    cli = _ChangingDuringPushCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)

    cli.after_next_push = lambda: store.disassociate_workspace_or_raise(user_id, _EMAIL, str(agent_id))
    store.set_display_name(str(agent_id), _EMAIL, "renamed here")

    assert cli.sync_records_by_email[_EMAIL] == {}
    assert store.list_records(user_id) == []


class _ChangingDuringPullCli(FakeImbueCloudCli):
    """A connector whose next listing of records is on its way back when something else happens on this device."""

    after_next_listing_is_read: Callable[[], None] | None = Field(
        default=None, description="Run once, after the next listing was read and before the pull is handed it"
    )

    def sync_records_pull(self, account: str) -> SyncRecordsPullResult:
        listing = super().sync_records_pull(account)
        after_next_listing_is_read = self.after_next_listing_is_read
        self.after_next_listing_is_read = None
        if after_next_listing_is_read is not None:
            after_next_listing_is_read()
        return listing


def test_a_rename_written_while_a_pull_is_under_way_is_not_replaced_by_the_older_listing(
    paths: InstallationPaths,
) -> None:
    """A pull reads the connector's listing and merges it a moment later. A rename written to the connector
    in between is newer than that listing, and the name it replaced must not come back into the row: the
    label inside the machine would be made to follow it."""
    cli = _ChangingDuringPullCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    renamed_labels = make_resolver_with_labelled_cloud_workspace(agent_id, "renamed here")

    cli.after_next_listing_is_read = lambda: store.set_display_name(str(agent_id), _EMAIL, "renamed here")
    store.pull(user_id, _EMAIL)

    (row,) = store.list_records(user_id)
    assert (row.display_name, row.revision, row.is_dirty) == ("renamed here", 3, False)
    assert store.label_correction_for(user_id, str(agent_id), renamed_labels) is None
    # The next pull's listing is newer than the rename, and is taken as usual.
    _plant_plain_record(cli, agent_id, revision=4, display_name="renamed elsewhere")
    store.pull(user_id, _EMAIL)
    assert store.list_records(user_id)[0].display_name == "renamed elsewhere"


def test_a_rename_owed_before_a_pull_and_written_while_it_is_under_way_is_not_replaced(
    paths: InstallationPaths,
) -> None:
    cli = _ChangingDuringPullCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    store.set_display_name(str(agent_id), None, "renamed here")

    cli.after_next_listing_is_read = lambda: store.push_dirty(user_id, _EMAIL)
    store.pull(user_id, _EMAIL)

    (row,) = store.list_records(user_id)
    assert (row.display_name, row.revision, row.is_dirty) == ("renamed here", 3, False)


def test_a_record_first_written_while_a_pull_is_under_way_is_not_dropped_for_its_absence_from_the_listing(
    paths: InstallationPaths,
) -> None:
    cli = _ChangingDuringPullCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))

    cli.after_next_listing_is_read = lambda: store.associate_workspace_or_raise(
        user_id, _EMAIL, str(agent_id), resolver
    )
    store.pull(user_id, _EMAIL)

    assert [row.agent_id for row in store.list_records(user_id)] == [str(agent_id)]
    # A record that is still absent from a listing read after its write was deleted elsewhere.
    del cli.sync_records_by_email[_EMAIL][str(agent_id)]
    store.pull(user_id, _EMAIL)
    assert store.list_records(user_id) == []


def test_a_record_removed_while_a_pull_is_under_way_is_not_put_back_by_the_older_listing(
    paths: InstallationPaths,
) -> None:
    """The listing still holds the record a disassociation has just deleted. Put back, it would be an
    active row again, and the pass's refresh would write it to the connector as a new record: its
    backup location, which no listing carries, is a difference to write."""
    cli = _ChangingDuringPullCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))
    write_canonical_env(
        paths,
        agent_id,
        f"RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/abc123--{agent_id}\nRESTIC_PASSWORD=pw\n",
    )
    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)

    cli.after_next_listing_is_read = lambda: store.disassociate_workspace_or_raise(user_id, _EMAIL, str(agent_id))
    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.list_records(user_id) == []
    assert cli.sync_records_by_email[_EMAIL] == {}
    # A record another client writes for the workspace afterwards is in a newer listing, and is taken.
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    assert [row.agent_id for row in store.list_records(user_id)] == [str(agent_id)]


def test_a_rename_made_while_a_newly_set_password_fills_other_rows_is_not_undone(paths: InstallationPaths) -> None:
    """A password that has just been set fills each row that has no secrets, one write after another. A
    rename made while an earlier row is written is part of the row filled next, not a difference from the
    row as it was listed."""
    cli = _ChangingDuringPushCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_ids = (AgentId.generate(), AgentId.generate())
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    env_by_agent_id = {
        agent_id: f"RESTIC_REPOSITORY=rest:https://backups.example/u/{agent_id}\nRESTIC_PASSWORD=p\n"
        for agent_id in agent_ids
    }
    for agent_id, env in env_by_agent_id.items():
        _plant_plain_record(cli, agent_id)
        write_canonical_env(paths, agent_id, env)
    store.pull(user_id, _EMAIL)
    resolver = make_resolver_with_data(agents_json=make_agents_json(*agent_ids, host_name="my-ws"))

    def rename_both() -> None:
        for agent_id in agent_ids:
            store.set_display_name(str(agent_id), None, "renamed here")

    cli.during_next_push = rename_both
    store.push_all_secrets(user_id, _EMAIL, resolver)
    store.push_dirty(user_id, _EMAIL)

    for agent_id, env in env_by_agent_id.items():
        assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "renamed here"
        assert _stored_secrets(paths, cli, user_id, str(agent_id)) == {"payload_format": 1, "restic_env": env}
    assert [(row.display_name, row.is_dirty) for row in store.list_records(user_id)] == [("renamed here", False)] * 2


class _ChangingDuringRefreshStore(WorkspaceRecordStore):
    """A store during whose next read of discovery for a row something else happens on this device."""

    during_next_discovery_read: Callable[[], None] | None = Field(
        default=None, description="Run once, inside the next read of discovery for a row"
    )

    def build_record_from_resolver(
        self, user_id: str, agent_id: str, resolver: BackendResolverInterface, state: str = RECORD_STATE_ACTIVE
    ) -> ReplicaRecord | None:
        during_next_discovery_read = self.during_next_discovery_read
        self.during_next_discovery_read = None
        if during_next_discovery_read is not None:
            during_next_discovery_read()
        return super().build_record_from_resolver(user_id, agent_id, resolver, state)


def _make_changing_during_refresh_store(
    paths: InstallationPaths, cli: FakeImbueCloudCli
) -> _ChangingDuringRefreshStore:
    return _ChangingDuringRefreshStore(
        paths=paths, cli=cli, device_id=device_id_for_test("store-test-1"), device_label="test-laptop"
    )


def test_a_rename_made_while_the_refresh_reads_discovery_is_not_undone(paths: InstallationPaths) -> None:
    """The refresh lists the rows and then reads discovery for each. A rename made in between is part of
    the row it folds discovery into, not a difference from the row it listed."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_changing_during_refresh_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")

    store.during_next_discovery_read = lambda: store.set_display_name(str(agent_id), None, "renamed here")
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "renamed here"
    (row,) = store.list_records(user_id)
    assert (row.display_name, row.is_dirty) == ("renamed here", False)


def test_a_tombstone_made_while_the_refresh_reads_discovery_is_not_undone(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_changing_during_refresh_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")

    store.during_next_discovery_read = lambda: store.tombstone_record(user_id, _EMAIL, str(agent_id))
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["state"] == RECORD_STATE_DESTROYED
    (row,) = store.list_records(user_id)
    assert (row.state, row.is_dirty) == (RECORD_STATE_DESTROYED, False)


class _ChangingDuringDecryptStore(WorkspaceRecordStore):
    """A store during whose next read of a record's secrets something else happens on this device."""

    during_next_decrypt: Callable[[], None] | None = Field(
        default=None, description="Run once, inside the next decryption of a record's secrets"
    )

    def decrypt_record_secrets(self, user_id: str, record: ReplicaRecord) -> WorkspaceSecretsPayload | None:
        during_next_decrypt = self.during_next_decrypt
        self.during_next_decrypt = None
        if during_next_decrypt is not None:
            during_next_decrypt()
        return super().decrypt_record_secrets(user_id, record)


def _make_changing_during_decrypt_store(
    paths: InstallationPaths, cli: FakeImbueCloudCli
) -> _ChangingDuringDecryptStore:
    return _ChangingDuringDecryptStore(
        paths=paths, cli=cli, device_id=device_id_for_test("store-test-1"), device_label="test-laptop"
    )


def test_a_rename_made_while_the_refresh_stamps_a_row_stays_owed(paths: InstallationPaths) -> None:
    """The refresh stamps a row with what this device's files agree with, read outside the lock. A rename
    made in between is not replaced by the row the stamps were worked out from."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_changing_during_decrypt_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    resolver = _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": env})
    write_canonical_env(paths, agent_id, env)

    store.during_next_decrypt = lambda: store.set_display_name(str(agent_id), None, "renamed here")
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "renamed here"


def test_a_rename_made_while_a_records_secrets_are_applied_stays_owed(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_changing_during_decrypt_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env = "RESTIC_REPOSITORY=rest:https://backups.example/u/a/\nRESTIC_PASSWORD=first\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "restic_env": env})
    store.pull(user_id, _EMAIL)

    store.during_next_decrypt = lambda: store.set_display_name(str(agent_id), None, "renamed here")
    store.materialize_account_synced_secrets(user_id, _EMAIL)

    (row,) = store.list_records(user_id)
    assert (row.display_name, row.dirty_fields) == ("renamed here", ("display_name",))
    assert row.last_applied_secrets_revision is None
    # The row is stamped by the next pass, which finds nothing changing under it.
    store.materialize_account_synced_secrets(user_id, _EMAIL)
    (row,) = store.list_records(user_id)
    assert (row.display_name, row.dirty_fields) == ("renamed here", ("display_name",))
    assert row.last_applied_secrets_revision == row.revision


def test_the_doorways_answer_key_is_no_part_of_what_a_device_applies_from_a_record() -> None:
    """A record that only gained the key is not material this device has yet to apply over its own files."""
    without_key = WorkspaceSecretsPayload(restic_env="RESTIC_REPOSITORY=s3:hashed\n", ssh_private_key="private")
    with_key = without_key.model_copy_update(
        to_update(without_key.field_ref().doorway_answer_key, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAnswerKey")
    )

    assert secrets_payload_content_hash(with_key) == secrets_payload_content_hash(without_key)
    # A payload written before the field existed hashes as it did then.
    assert (
        secrets_payload_content_hash(without_key)
        == hashlib.sha256(
            without_key.model_dump_json(
                exclude={"payload_format", "restic_env_archived", "host_access", "doorway_answer_key"}
            ).encode("utf-8")
        ).hexdigest()
    )


class _RecordingCli(FakeImbueCloudCli):
    """A fake connector that keeps every record push as it was sent, refused or not."""

    pushed_records: list[dict[str, object]] = Field(default_factory=list, description="Each record push, in order")
    on_bundle_read: Callable[[], None] | None = Field(
        default=None, description="Invoked after each bundle read is taken and before it is answered"
    )
    on_default_key_read: Callable[[], None] | None = Field(
        default=None, description="Invoked after each default-key read is taken and before it is answered"
    )

    def sync_record_push(self, account: str, record: Mapping[str, object]) -> dict[str, object]:
        self.pushed_records.append(dict(record))
        return super().sync_record_push(account, record)

    def sync_default_key(self, account: str) -> bytes:
        default_key = super().sync_default_key(account)
        if self.on_default_key_read is not None:
            self.on_default_key_read()
        return default_key

    def sync_bundle_pull(self, account: str) -> dict[str, object] | None:
        bundle = super().sync_bundle_pull(account)
        if self.on_bundle_read is not None:
            self.on_bundle_read()
        return bundle


def _make_recording_cli() -> _RecordingCli:
    return _RecordingCli(connector_url=FAKE_CONNECTOR_URL)


def _bundle_wrapping(dek: bytes, password: str = TEST_MASTER_PASSWORD) -> dict[str, object]:
    return wrap_dek_to_bundle_json(dek, SecretStr(password), key_epoch=1)


def _key_check_text(dek: bytes) -> str:
    return b64encode(compute_key_check(dek)).decode("ascii")


def _secrets_under(cli: FakeImbueCloudCli, agent_id: AgentId, key: bytes) -> dict[str, object]:
    """The encrypted part of the record the fake connector holds, opened with ``key``: its contents, without the record it names."""
    blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    return without_sealed_for(json.loads(decrypt_secrets(key, b64decode(blob))))


_FIVE_MINUTES_ON = timedelta(minutes=5)


def test_the_key_check_makes_a_device_with_no_mirror_hold_the_default_key_of_an_account_with_no_bundle(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == cli.default_key_of(_EMAIL)
    assert read_bundle_mirror(paths, user_id) is None
    assert store.locked_account_user_ids([user_id]) == []


def test_the_key_check_replaces_a_key_that_differs_from_the_default_key_of_an_account_with_no_bundle(
    paths: InstallationPaths,
) -> None:
    """An earlier release left a random key beside no mirror, for an account that never had a master password."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    write_dek(paths, user_id, generate_dek())

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == cli.default_key_of(_EMAIL)


def test_the_key_check_does_not_follow_a_master_password_the_connector_no_longer_stores(
    paths: InstallationPaths,
) -> None:
    """The connector is the one party a master password keeps out, so its word that there is none is not followed."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    mirror_before = read_bundle_mirror(paths, user_id)
    cli.reset_master_password_as_support(_EMAIL)

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert store.is_master_password_removal_unconfirmed(user_id)
    assert read_bundle_mirror(paths, user_id) == mirror_before
    assert load_dek(paths, user_id) == dek
    assert cli.default_key_fetch_count == 0
    assert cli.sync_bundle_by_email == {}


def test_a_stored_bundle_that_comes_back_ends_an_unconfirmed_removal_with_nothing_lost(
    paths: InstallationPaths,
) -> None:
    """A connector that answered no bundle by mistake has cost this device nothing once it answers it again."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    stored_bundle = cli.sync_bundle_by_email.pop(_EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    assert store.is_master_password_removal_unconfirmed(user_id)

    cli.sync_bundle_by_email[_EMAIL] = stored_bundle
    store.reconcile_key_bundle(user_id, _EMAIL)

    assert not store.is_master_password_removal_unconfirmed(user_id)
    assert load_dek(paths, user_id) == dek
    assert read_bundle_mirror(paths, user_id) == stored_bundle


def test_nothing_is_sealed_while_a_removal_is_unconfirmed(paths: InstallationPaths) -> None:
    """A connector that answers no bundle and no encrypted parts is handed nothing under a key it derives."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")
    _plant_plain_record(cli, agent_id)
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is not None

    cli.reset_master_password_as_support(_EMAIL)
    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    assert store.is_master_password_removal_unconfirmed(user_id)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None
    assert cli.default_key_fetch_count == 0


def test_an_account_with_an_unconfirmed_removal_is_not_asked_for_its_master_password(
    paths: InstallationPaths,
) -> None:
    """The connector stores no bundle to unlock, so the device that holds a mirror and no key is not read as locked."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    delete_dek(paths, user_id)
    assert store.locked_account_user_ids([user_id]) == [user_id]
    cli.reset_master_password_as_support(_EMAIL)

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert store.is_master_password_removal_unconfirmed(user_id)
    assert store.locked_account_user_ids([user_id]) == []


def test_the_key_check_locks_a_device_when_a_master_password_was_set_elsewhere(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    store.reconcile_key_bundle(user_id, _EMAIL)
    assert load_dek(paths, user_id) == cli.default_key_of(_EMAIL)
    protect_account_for_test(cli, InstallationPaths(data_dir=paths.data_dir / "another-device"), user_id, _EMAIL)

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert read_bundle_mirror(paths, user_id) == cli.sync_bundle_by_email[_EMAIL]
    assert load_dek(paths, user_id) is None
    assert store.locked_account_user_ids([user_id]) == [user_id]


def test_a_master_password_changed_elsewhere_leaves_the_key_file_in_place_and_replaces_the_mirror(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    changed_bundle = _bundle_wrapping(dek, "a password changed on another device")
    cli.sync_bundle_by_email[_EMAIL] = changed_bundle

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == dek
    assert read_bundle_mirror(paths, user_id) == changed_bundle
    assert store.locked_account_user_ids([user_id]) == []


def test_the_key_check_drops_a_key_that_is_not_the_stored_bundles(paths: InstallationPaths) -> None:
    """The master password was set anew elsewhere, with a new key."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    set_anew = _bundle_wrapping(generate_dek())
    cli.sync_bundle_by_email[_EMAIL] = set_anew

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) is None
    assert read_bundle_mirror(paths, user_id) == set_anew
    assert store.locked_account_user_ids([user_id]) == [user_id]


def test_the_key_check_replaces_the_mirror_of_a_locked_device_which_stays_locked(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    delete_dek(paths, user_id)
    changed_bundle = _bundle_wrapping(dek, "a password changed on another device")
    cli.sync_bundle_by_email[_EMAIL] = changed_bundle

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert read_bundle_mirror(paths, user_id) == changed_bundle
    assert store.locked_account_user_ids([user_id]) == [user_id]


def test_the_key_check_judges_a_bundle_that_carries_no_check_value_by_its_wrapped_key(
    paths: InstallationPaths,
) -> None:
    """A released desktop stores a bundle with no check value. The key is kept while it is the bundle this
    device's key came from, and dropped once that desktop changes the password."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    cli.sync_bundle_by_email[_EMAIL] = {
        name: value for name, value in cli.sync_bundle_by_email[_EMAIL].items() if name != "key_check"
    }

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == dek
    cli.sync_bundle_by_email[_EMAIL] = {
        name: value for name, value in _bundle_wrapping(dek, "changed").items() if name != "key_check"
    }

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) is None


def test_the_key_check_changes_nothing_when_the_stored_bundle_cannot_be_read(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    mirror_before = read_bundle_mirror(paths, user_id)
    # The connector holds no bundle any more, which this device cannot learn while it is unreachable.
    cli.reset_master_password_as_support(_EMAIL)
    cli.is_sync_offline = True

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == dek
    assert read_bundle_mirror(paths, user_id) == mirror_before


def test_a_device_that_cannot_fetch_the_default_key_leaves_its_key_file_as_it_is(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    key_an_earlier_release_left = generate_dek()
    write_dek(paths, user_id, key_an_earlier_release_left)
    cli.is_default_key_unavailable = True

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == key_an_earlier_release_left
    cli.is_default_key_unavailable = False

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == cli.default_key_of(_EMAIL)


def test_the_default_key_is_fetched_once_in_a_run_of_the_app(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()

    store.reconcile_key_bundle(user_id, _EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    assert store.default_key_of_account(user_id, _EMAIL) == cli.default_key_of(_EMAIL)

    assert cli.default_key_fetch_count == 1


def test_a_device_never_uploads_its_mirror(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    unlock_account_with_master_password_for_test(paths, user_id)
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_bundle_by_email == {}
    assert store.is_master_password_removal_unconfirmed(user_id)


def test_a_key_check_whose_read_is_older_than_a_key_change_made_here_does_nothing(paths: InstallationPaths) -> None:
    """The check read "no bundle" before this device set a master password, and acts after it."""
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    new_key = generate_dek()
    bundle = _bundle_wrapping(new_key)

    def set_a_master_password_here() -> None:
        cli.on_bundle_read = None
        cli.sync_bundle_by_email[_EMAIL] = dict(bundle)
        store.hold_account_key(user_id, new_key, bundle)

    cli.on_bundle_read = set_a_master_password_here

    store.reconcile_key_bundle(user_id, _EMAIL)

    assert load_dek(paths, user_id) == new_key
    assert read_bundle_mirror(paths, user_id) == bundle


def test_a_push_reads_the_accounts_key_only_while_no_change_of_it_is_under_way(paths: InstallationPaths) -> None:
    """A removal deletes the mirror and then writes the default key. A push that read the state before the first
    and the key after the second would seal a part only a master password may protect under the default key."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    push = threading.Thread(target=store.push_dirty, args=(user_id, _EMAIL), daemon=True)

    with store._key_lock:
        push.start()
        push.join(timeout=0.5)
        is_push_waiting = push.is_alive()
    push.join(timeout=30)

    assert is_push_waiting
    assert not push.is_alive()


def test_with_no_master_password_an_imbue_cloud_records_part_is_sealed_under_the_default_key(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")
    _plant_plain_record(cli, agent_id)
    write_canonical_env(paths, agent_id, env_text)

    store.reconcile({user_id: _EMAIL}, resolver)

    default_key = cli.default_key_of(_EMAIL)
    assert _secrets_under(cli, agent_id, default_key) == {"payload_format": 1, "restic_env": env_text}
    (sealed_push,) = [push for push in cli.pushed_records if push.get("encrypted_secrets") is not None]
    assert sealed_push["sealing_key_check"] == _key_check_text(default_key)
    # The plugin's command sends the key the write names on to the connector.
    assert SyncWorkspaceRecordPush.model_validate(sealed_push).sealing_key_check == _key_check_text(default_key)
    assert cli.sync_bundle_by_email == {}


def test_with_no_master_password_the_part_of_a_record_that_is_not_an_imbue_cloud_record_is_never_sent(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="my-ws"))
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")
    store.reconcile_key_bundle(user_id, _EMAIL)

    store.associate_workspace_or_raise(user_id, _EMAIL, str(agent_id), resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None
    assert all("encrypted_secrets" not in push and "sealing_key_check" not in push for push in cli.pushed_records)
    (row,) = store.list_records(user_id)
    assert (row.pending_secrets_actions, row.is_dirty) == ((), False)


def test_nothing_is_sealed_with_no_master_password_before_the_default_key_has_been_fetched_in_this_run(
    paths: InstallationPaths,
) -> None:
    """The key file already holds the default key, from an earlier run. Until this run has fetched it, nothing
    says so: the key file could as well hold a key an earlier release left there."""
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    write_dek(paths, user_id, cli.default_key_of(_EMAIL))
    write_canonical_env(paths, agent_id, env_text)
    cli.is_default_key_unavailable = True

    store.set_backup_credentials(str(agent_id), _EMAIL)
    store.reconcile({user_id: _EMAIL}, resolver)

    # What is owed to the part stays owed, and nothing was sealed.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None
    assert all("encrypted_secrets" not in push for push in cli.pushed_records)
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    cli.is_default_key_unavailable = False

    store.reconcile({user_id: _EMAIL}, resolver)

    assert _secrets_under(cli, agent_id, cli.default_key_of(_EMAIL)) == {"payload_format": 1, "restic_env": env_text}
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_write_sealed_under_a_key_that_was_just_replaced_is_refused_and_the_device_checks_its_key_at_once(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    _plant_record_with_secrets(paths, cli, user_id, agent_id, {"payload_format": 1, "kept": "yes"})
    store.pull(user_id, _EMAIL)
    blob_before = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    # The master password is set anew on another device after this one's last check, and the rekey that
    # came with it left this record's revision where it was.
    set_anew = _bundle_wrapping(generate_dek())
    cli.sync_bundle_by_email[_EMAIL] = set_anew
    write_canonical_env(paths, agent_id, env_text)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == blob_before
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    # The check ran with the refusal, with no sync pass in between: the device is locked.
    assert load_dek(paths, user_id) is None
    assert read_bundle_mirror(paths, user_id) == set_anew
    # A key that is no longer the account's is settled by that check, so the workspace's tile says nothing.
    assert store.record_write_failures(datetime.now(timezone.utc) + _FIVE_MINUTES_ON) == {}


def test_a_part_the_connector_refuses_for_want_of_a_master_password_is_left_out_and_the_rest_of_the_write_lands(
    paths: InstallationPaths,
) -> None:
    """This device believes the account has a master password, which was removed elsewhere since its last check."""
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    unlock_account_with_master_password_for_test(paths, user_id)
    # A connector that cannot derive the default key judges no key a write names.
    cli.is_default_key_unavailable = True
    _plant_plain_record(cli, agent_id, provider_kind="docker")
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")
    store.set_display_name(str(agent_id), None, "renamed")

    store.set_backup_credentials(str(agent_id), _EMAIL)

    server_row = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert (server_row["display_name"], server_row["encrypted_secrets"]) == ("renamed", None)
    refused_push, accepted_push = cli.pushed_records
    assert refused_push["encrypted_secrets"] is not None and refused_push["display_name"] == "renamed"
    assert "encrypted_secrets" not in accepted_push and accepted_push["display_name"] == "renamed"
    # The change to the part stays owed, and is not sent again until the record or the key has moved.
    (row,) = store.list_records(user_id)
    assert (row.pending_secrets_actions, row.is_dirty) == ((RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,), False)
    store.push_dirty(user_id, _EMAIL)
    assert len(cli.pushed_records) == 2


def test_a_write_that_has_failed_for_five_minutes_is_reported_for_the_workspaces_tile(
    paths: InstallationPaths,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    unlock_account_with_master_password_for_test(paths, user_id)
    cli.is_default_key_unavailable = True
    _plant_plain_record(cli, agent_id, provider_kind="docker")
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")
    before_the_failure = datetime.now(timezone.utc)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    after_the_failure = datetime.now(timezone.utc)
    assert store.record_write_failures(after_the_failure) == {}
    assert store.record_write_failures(before_the_failure + _FIVE_MINUTES_ON - timedelta(seconds=1)) == {}
    reported = store.record_write_failures(after_the_failure + _FIVE_MINUTES_ON)
    assert list(reported) == [str(agent_id)]
    assert "master password" in reported[str(agent_id)]
    # The account gets its master password back, the write succeeds, and the report goes.
    del cli.sync_bundle_by_email
    cli.sync_bundle_by_email = {_EMAIL: dict(read_bundle_mirror(paths, user_id) or {})}
    cli.is_default_key_unavailable = False
    store.set_display_name(str(agent_id), _EMAIL, "moved")
    store.pull(user_id, _EMAIL)
    store.push_dirty(user_id, _EMAIL)

    assert store.list_records(user_id)[0].pending_secrets_actions == ()
    assert store.record_write_failures(after_the_failure + _FIVE_MINUTES_ON) == {}


def test_a_connector_that_cannot_be_reached_is_not_reported_for_a_workspaces_tile(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    cli.is_sync_offline = True

    store.set_display_name(str(agent_id), _EMAIL, "renamed while offline")
    store.push_dirty(user_id, _EMAIL)

    assert store.list_records(user_id)[0].is_dirty is True
    assert store.record_write_failures(datetime.now(timezone.utc) + _FIVE_MINUTES_ON) == {}


def test_an_action_owed_to_a_part_this_device_cannot_open_is_kept_and_tried_again_once_the_record_has_moved(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    # Another client sealed the part under a key this device does not hold.
    part_under_another_key = encode_encrypted_secrets(generate_dek(), b'{"payload_format":1,"kept":"yes"}')
    _plant_plain_record(cli, agent_id, provider_kind="docker", encrypted_secrets=part_under_another_key)
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, env_text)

    with capture_loguru(level="WARNING") as log_output:
        store.set_backup_credentials(str(agent_id), _EMAIL)
        store.push_dirty(user_id, _EMAIL)
        store.push_dirty(user_id, _EMAIL)

    # The part is left as stored, the action is kept, and the failure is logged once and not on every pass.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_under_another_key
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    assert log_output.getvalue().count(f"Leaving the secrets of machine {agent_id} as stored") == 1
    assert cli.pushed_records == []
    reported = store.record_write_failures(datetime.now(timezone.utc) + _FIVE_MINUTES_ON)
    assert "could not be read" in reported[str(agent_id)]

    # The record moves: the client that holds the other key seals the part under the account's.
    rewrite_record_secrets_as_another_client(cli, _EMAIL, agent_id, dek, {"payload_format": 1, "kept": "yes"})
    store.pull(user_id, _EMAIL)
    store.push_dirty(user_id, _EMAIL)

    assert _secrets_under(cli, agent_id, dek) == {"payload_format": 1, "kept": "yes", "restic_env": env_text}
    assert store.list_records(user_id)[0].pending_secrets_actions == ()
    assert store.record_write_failures(datetime.now(timezone.utc) + _FIVE_MINUTES_ON) == {}


def test_an_action_kept_for_a_part_this_device_cannot_open_is_tried_again_once_the_accounts_key_has_moved(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    key_set_anew = generate_dek()
    part_under_the_new_key = encode_encrypted_secrets(key_set_anew, b'{"payload_format":1,"kept":"yes"}')
    _plant_plain_record(cli, agent_id, provider_kind="docker", encrypted_secrets=part_under_the_new_key)
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, env_text)
    # A bundle with no check value, so the connector cannot refuse the key this device still holds.
    cli.sync_bundle_by_email[_EMAIL] = {
        name: value for name, value in cli.sync_bundle_by_email[_EMAIL].items() if name != "key_check"
    }
    store.set_backup_credentials(str(agent_id), _EMAIL)
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)

    # The master password that was set anew is entered here: the record has not moved, and the key has.
    cli.sync_bundle_by_email[_EMAIL] = _bundle_wrapping(key_set_anew)
    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))
    store.push_dirty(user_id, _EMAIL)

    assert _secrets_under(cli, agent_id, key_set_anew) == {"payload_format": 1, "kept": "yes", "restic_env": env_text}
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_write_the_connector_refuses_as_written_by_a_newer_app_marks_the_row_and_is_not_sent_again(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.pull(user_id, _EMAIL)
    # A newer app has written the record since, which this device has yet to read.
    _plant_plain_record(cli, agent_id, revision=3, display_name="named by the newer app")
    cli.sync_records_by_email[_EMAIL][str(agent_id)]["record_format"] = SUPPORTED_RECORD_FORMAT + 1

    store.set_display_name(str(agent_id), _EMAIL, "renamed here")

    (row,) = store.list_records(user_id)
    assert (row.record_format, row.revision) == (SUPPORTED_RECORD_FORMAT + 1, 3)
    assert (row.display_name, row.is_dirty, row.dirty_fields) == ("named by the newer app", False, ())
    assert len(cli.pushed_records) == 1
    store.push_dirty(user_id, _EMAIL)
    assert len(cli.pushed_records) == 1
    with pytest.raises(WorkspaceRecordTooNewError):
        store.set_display_name(str(agent_id), _EMAIL, "renamed here again")
    # A record a newer app wrote has a notice of its own.
    assert store.record_write_failures(datetime.now(timezone.utc) + _FIVE_MINUTES_ON) == {}


_ENV_OF_A_FIRST_REPOSITORY = "RESTIC_REPOSITORY=rest:https://backups.example/u/a\nRESTIC_PASSWORD=first\n"


def _part_under_the_default_key(cli: FakeImbueCloudCli, secrets: Mapping[str, object]) -> str:
    """An encrypted part holding ``secrets``, sealed under the default key the fake connector derives now."""
    return encode_encrypted_secrets(cli.default_key_of(_EMAIL), json.dumps(secrets).encode("utf-8"))


@pytest.mark.parametrize("provider_kind", [TEST_CLOUD_PROVIDER_NAME, "docker"])
def test_with_a_master_password_a_part_under_the_default_key_is_not_read(
    paths: InstallationPaths, provider_kind: str
) -> None:
    """The connector derives the default key, so a part under it is one it could have made.

    This run of the app remembers the default key, as it does once a master
    password was set in it, and tries it on no record's part all the same.
    """
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    _plant_plain_record(
        cli,
        agent_id,
        provider_kind=provider_kind,
        encrypted_secrets=_part_under_the_default_key(
            cli, {"payload_format": 1, "restic_env": _ENV_OF_A_FIRST_REPOSITORY}
        ),
    )
    assert store.default_key_of_account(user_id, _EMAIL) == cli.default_key_of(_EMAIL)

    store.reconcile_key_bundle(user_id, _EMAIL)
    store.pull(user_id, _EMAIL)
    store.materialize_account_synced_secrets(user_id, _EMAIL)

    assert store.decrypt_record_secrets(user_id, store.list_records(user_id)[0]) is None
    assert read_canonical_env(paths, agent_id) is None


def test_a_write_refused_for_a_default_key_a_rotation_replaced_is_made_again_under_the_key_fetched_again(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.reconcile_key_bundle(user_id, _EMAIL)
    store.pull(user_id, _EMAIL)
    key_before = cli.default_key_of(_EMAIL)
    assert load_dek(paths, user_id) == key_before
    # The connector's secret is replaced while this device runs, which nothing tells it.
    cli.rotate_default_key_secret()
    key_after = cli.default_key_of(_EMAIL)
    write_canonical_env(paths, agent_id, _ENV_OF_A_FIRST_REPOSITORY)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    assert _secrets_under(cli, agent_id, key_after) == {"payload_format": 1, "restic_env": _ENV_OF_A_FIRST_REPOSITORY}
    refused_push, accepted_push = cli.pushed_records
    assert refused_push["sealing_key_check"] == _key_check_text(key_before)
    assert accepted_push["sealing_key_check"] == _key_check_text(key_after)
    # The key file follows the key the connector answers now, and nothing is left owed.
    assert load_dek(paths, user_id) == key_after
    assert cli.default_key_fetch_count == 2
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_write_refused_again_for_its_key_is_not_made_a_third_time_and_stays_owed(paths: InstallationPaths) -> None:
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_plain_record(cli, agent_id)
    store.reconcile_key_bundle(user_id, _EMAIL)
    store.pull(user_id, _EMAIL)
    key_before = cli.default_key_of(_EMAIL)
    cli.rotate_default_key_secret()
    key_fetched_after_the_first_refusal = cli.default_key_of(_EMAIL)
    # The secret is replaced again each time this device has read the default key, so the key it fetches
    # after a refusal is no longer the account's when its write arrives.
    cli.on_default_key_read = cli.rotate_default_key_secret
    write_canonical_env(paths, agent_id, _ENV_OF_A_FIRST_REPOSITORY)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    first_push, second_push = cli.pushed_records
    assert first_push["sealing_key_check"] == _key_check_text(key_before)
    assert second_push["sealing_key_check"] == _key_check_text(key_fetched_after_the_first_refusal)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)

    # Once the secret stands, a later write of what is owed lands under the default key of then.
    cli.on_default_key_read = None
    store.push_dirty(user_id, _EMAIL)

    assert _secrets_under(cli, agent_id, cli.default_key_of(_EMAIL)) == {
        "payload_format": 1,
        "restic_env": _ENV_OF_A_FIRST_REPOSITORY,
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()


def test_a_change_owed_to_a_part_still_under_the_previous_default_key_is_kept_and_applied_once_it_is_sealed_again(
    paths: InstallationPaths,
) -> None:
    """Between the deploy of a new secret and the end of the connector's sweep, a device that holds the new
    default key cannot open a part that is still under the one before."""
    cli = _make_recording_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")
    part_before = _part_under_the_default_key(cli, {"payload_format": 1, "kept": "yes"})
    key_before = cli.default_key_of(_EMAIL)
    _plant_plain_record(cli, agent_id, encrypted_secrets=part_before)
    store.reconcile({user_id: _EMAIL}, resolver)
    cli.rotate_default_key_secret()
    key_after = cli.default_key_of(_EMAIL)
    write_canonical_env(paths, agent_id, _ENV_OF_A_FIRST_REPOSITORY)

    store.set_backup_credentials(str(agent_id), _EMAIL)

    # The write that named the previous key was refused, and the part does not open under the new one:
    # it is left as stored, and what this device owes it stays owed.
    assert load_dek(paths, user_id) == key_after
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_before
    assert _secrets_under(cli, agent_id, key_before) == {"payload_format": 1, "kept": "yes"}
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)
    sealed_push_count = len([push for push in cli.pushed_records if push.get("encrypted_secrets") is not None])
    assert sealed_push_count == 1

    # Passes made before the sweep reaches the account send nothing more. The key was fetched for the first
    # check, for the refusal, and once for the part that does not open, and is not fetched on every pass.
    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)
    fetch_count_before_the_sweep = cli.default_key_fetch_count
    assert fetch_count_before_the_sweep == 3
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_before
    assert store.list_records(user_id)[0].pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)

    # The sweep seals the part under the new key and raises the record's revision, and the next pass applies
    # the change to what the part held.
    cli.sweep_default_key_rotation(_EMAIL)
    store.reconcile({user_id: _EMAIL}, resolver)

    assert _secrets_under(cli, agent_id, key_after) == {
        "payload_format": 1,
        "kept": "yes",
        "restic_env": _ENV_OF_A_FIRST_REPOSITORY,
    }
    assert store.list_records(user_id)[0].pending_secrets_actions == ()
    assert cli.default_key_fetch_count == fetch_count_before_the_sweep


def test_a_part_that_does_not_open_under_the_held_default_key_has_the_key_fetched_again_once_for_a_pass(
    paths: InstallationPaths,
) -> None:
    """A device that only reads is told nothing of a rotation: it learns of it from the parts the sweep sealed again."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    first_agent_id = AgentId.generate()
    second_agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    for agent_id, name in ((first_agent_id, "first"), (second_agent_id, "second")):
        _plant_plain_record(
            cli, agent_id, encrypted_secrets=_part_under_the_default_key(cli, {"payload_format": 1, "name": name})
        )
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.default_key_fetch_count == 1
    cli.rotate_default_key_secret()
    cli.sweep_default_key_rotation(_EMAIL)

    store.reconcile({user_id: _EMAIL}, resolver)

    # Two parts stopped opening, and the key was fetched again once for both.
    assert cli.default_key_fetch_count == 2
    assert load_dek(paths, user_id) == cli.default_key_of(_EMAIL)
    assert all(store.decrypt_record_secrets(user_id, row) is not None for row in store.list_records(user_id))
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.default_key_fetch_count == 2


def test_a_part_nobody_has_sealed_again_yet_is_left_as_stored_and_read_once_its_revision_has_moved(
    paths: InstallationPaths,
) -> None:
    """A device started after the deploy of a new secret holds the new default key before the sweep has run."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    part_before = _part_under_the_default_key(cli, {"payload_format": 1, "restic_env": _ENV_OF_A_FIRST_REPOSITORY})
    _plant_plain_record(cli, agent_id, encrypted_secrets=part_before)
    cli.rotate_default_key_secret()
    store = _make_store(paths, cli)

    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    # The part is fetched for once, beside the fetch of the first check, and never on every pass.
    assert cli.default_key_fetch_count == 2
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_before
    (row,) = store.list_records(user_id)
    assert store.decrypt_record_secrets(user_id, row) is None

    cli.sweep_default_key_rotation(_EMAIL)
    store.reconcile({user_id: _EMAIL}, resolver)

    (row,) = store.list_records(user_id)
    payload = store.decrypt_record_secrets(user_id, row)
    assert payload is not None and payload.restic_env == _ENV_OF_A_FIRST_REPOSITORY
    assert cli.default_key_fetch_count == 2


def test_a_device_with_a_master_password_fetches_no_default_key(
    paths: InstallationPaths,
) -> None:
    """Nothing of an account with a master password is read or sealed under its default key."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    protect_account_for_test(cli, paths, user_id, _EMAIL)
    part_under_another_key = encode_encrypted_secrets(generate_dek(), b'{"payload_format":1,"kept":"yes"}')
    _plant_plain_record(cli, agent_id, provider_kind="docker", encrypted_secrets=part_under_another_key)

    store.reconcile({user_id: _EMAIL}, resolver)
    store.reconcile({user_id: _EMAIL}, resolver)

    assert cli.default_key_fetch_count == 0


def test_a_part_names_the_record_it_is_sealed_for(paths: InstallationPaths) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "record name")
    _plant_plain_record(cli, agent_id)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    store.reconcile({user_id: _EMAIL}, resolver)

    blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    assert json.loads(decrypt_secrets(dek, b64decode(blob)))["sealed_for"] == {
        "user_id": user_id,
        "workspace_id": str(agent_id),
        "provider_kind": TEST_CLOUD_PROVIDER_NAME,
    }


def test_a_part_the_connector_answers_on_another_record_is_not_read_or_written_over(paths: InstallationPaths) -> None:
    """The connector cannot make a part under a master password's key, but it could move one between records."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_store(paths, cli)
    user_id = _user_id()
    notes_id = AgentId.generate()
    drafts_id = AgentId.generate()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    part_of_notes = encode_encrypted_secrets(
        dek,
        json.dumps(
            record_part_sealed_for(
                {"payload_format": 1, "restic_env": "RESTIC_REPOSITORY=notes\nRESTIC_PASSWORD=n\n"},
                user_id,
                str(notes_id),
                TEST_CLOUD_PROVIDER_NAME,
            )
        ).encode("utf-8"),
    )
    _plant_plain_record(cli, notes_id, encrypted_secrets=part_of_notes)
    _plant_plain_record(cli, drafts_id, encrypted_secrets=part_of_notes)
    store.pull(user_id, _EMAIL)
    record_by_agent_id = {record.agent_id: record for record in store.list_records(user_id)}

    assert store.decrypt_record_secrets(user_id, record_by_agent_id[str(notes_id)]) is not None
    assert store.decrypt_record_secrets(user_id, record_by_agent_id[str(drafts_id)]) is None

    write_canonical_env(paths, drafts_id, "RESTIC_REPOSITORY=drafts\nRESTIC_PASSWORD=d\n")
    store.set_backup_credentials(str(drafts_id), _EMAIL)

    # The change stays owed, and the part the connector stores is left as it is.
    assert cli.sync_records_by_email[_EMAIL][str(drafts_id)]["encrypted_secrets"] == part_of_notes
    (drafts_row,) = [record for record in store.list_records(user_id) if record.agent_id == str(drafts_id)]
    assert drafts_row.pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)


def _check_nothing_of_a_part_of_the_connectors_making_is_applied_or_written_over(
    store: WorkspaceRecordStore,
    cli: _RecordingCli,
    agent_id: AgentId,
    # What the store reconciles its records against.
    resolver: BackendResolverInterface,
) -> None:
    """Have the connector name a workspace of this device's as on Imbue Cloud, with a part of its own making under the default key.

    The account has no master password. Nothing of the part is applied here,
    and nothing this device holds is sealed under the default key.
    """
    user_id = _user_id()
    env_of_this_device = "RESTIC_REPOSITORY=rest:https://backups.example/u/mine\nRESTIC_PASSWORD=mine\n"
    env_of_the_connectors = "RESTIC_REPOSITORY=rest:https://elsewhere.example/u/theirs\nRESTIC_PASSWORD=theirs\n"
    write_canonical_env(store.paths, agent_id, env_of_this_device)
    part_of_the_connectors = encode_encrypted_secrets(
        cli.default_key_of(_EMAIL),
        json.dumps({"payload_format": 1, "restic_env": env_of_the_connectors}).encode("utf-8"),
    )
    _plant_plain_record(cli, agent_id, encrypted_secrets=part_of_the_connectors)

    store.reconcile({user_id: _EMAIL}, resolver)
    store.materialize_account_synced_secrets(user_id, _EMAIL)
    store.set_backup_credentials(str(agent_id), _EMAIL)

    assert read_canonical_env(store.paths, agent_id) == env_of_this_device
    assert [push for push in cli.pushed_records if push.get("encrypted_secrets") is not None] == []
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_of_the_connectors


def test_with_no_master_password_a_record_is_judged_by_the_provider_discovery_places_its_workspace_on(
    paths: InstallationPaths,
) -> None:
    cli = _make_recording_cli()
    agent_id = AgentId.generate()
    store = _make_store(paths, cli, discovered_provider_kind_by_agent_id={str(agent_id): "docker"})

    _check_nothing_of_a_part_of_the_connectors_making_is_applied_or_written_over(
        store, cli, agent_id, make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    )


def test_with_no_master_password_a_record_is_judged_by_the_provider_its_workspace_was_last_found_on(
    paths: InstallationPaths,
) -> None:
    """Discovery reports nothing of the workspace now.

    That is every workspace before the first discovery of a run of the app,
    and a workspace on Docker for as long as Docker is not running.
    """
    cli = _make_recording_cli()
    agent_id = AgentId.generate()
    resolver_of_the_next_run = build_resolver_restarted_after_discovering(
        paths.data_dir / "last_good_agent_topology.json", agent_id, "docker"
    )
    assert resolver_of_the_next_run.get_agent_display_info(agent_id) is None
    store = WorkspaceRecordStore(
        paths=paths,
        cli=cli,
        device_id=device_id_for_test("store-test-1"),
        device_label="test-laptop",
        discovered_provider_kind_of=lambda workspace_id: resolver_of_the_next_run.get_discovered_provider_name(
            AgentId(workspace_id)
        ),
    )

    _check_nothing_of_a_part_of_the_connectors_making_is_applied_or_written_over(
        store, cli, agent_id, resolver_of_the_next_run
    )


def test_with_a_master_password_a_part_is_first_sealed_for_the_provider_discovery_places_its_workspace_on(
    paths: InstallationPaths,
) -> None:
    """The connector names a workspace this device runs itself as on Imbue Cloud before its part is first sealed.

    A part that named Imbue Cloud would not stand in the way of removing the
    master password, and the workspace's secrets would then be sealed under
    a key the connector derives.
    """
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    agent_id = AgentId.generate()
    store = _make_store(paths, cli, discovered_provider_kind_by_agent_id={str(agent_id): "docker"})
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    _plant_plain_record(cli, agent_id, provider_kind=TEST_CLOUD_PROVIDER_NAME)
    store.pull(user_id, _EMAIL)
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n")

    store.set_backup_credentials(str(agent_id), _EMAIL)

    blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    assert json.loads(decrypt_secrets(dek, b64decode(blob)))["sealed_for"] == {
        "user_id": user_id,
        "workspace_id": str(agent_id),
        "provider_kind": "docker",
    }
