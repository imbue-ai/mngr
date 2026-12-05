"""End-to-end workspace-sync flows across two simulated devices.

Two Imbue Studio data dirs share one (fake, in-memory) connector backend: device A
provisions and pushes; device B pulls, sees the remote workspace, unlocks
with the master password, decrypts the synced secrets, and materializes the
backup env. This is the whole cross-device story minus live HTTP -- the wire
halves are covered by the connector endpoint tests and the plugin client
tests.
"""

import json
import os
from base64 import b64decode
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env
from imbue.minds.desktop_client.backup_env_store import canonical_env_path
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_MASTER_PASSWORD
from imbue.minds.desktop_client.conftest import add_modal_connection_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_profiled_device_for_test
from imbue.minds.desktop_client.conftest import make_profiled_device_with_connections_for_test
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.conftest import rewrite_record_secrets_as_another_client
from imbue.minds.desktop_client.conftest import write_replica_as_an_earlier_build
from imbue.minds.desktop_client.connections.data_types import ConnectionAvailability
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import is_account_unlocked
from imbue.minds.desktop_client.dek_store import is_master_password_set_for_account
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import read_bundle_mirror
from imbue.minds.desktop_client.host_access_material import host_access_paths
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.master_password import change_master_password
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import generate_test_ssh_private_key
from imbue.minds.desktop_client.testing import generate_test_ssh_public_key_line
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.errors import MasterPasswordRequestFailedError
from imbue.minds.errors import WrongMasterPasswordError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.host_key_store import HostKeyOrigin
from imbue.mngr.providers.host_key_store import host_key_store_path
from imbue.mngr.providers.host_key_store import load_current_host_key_pins
from imbue.mngr.providers.host_key_store import load_host_key_record
from imbue.mngr.providers.host_key_store import parse_known_hosts_address
from imbue.mngr.providers.host_key_store import pin_host_key

_USER_ID = "11111111-2222-3333-4444-555555555555"
_EMAIL = "sync-user@example.com"
_PASSWORD = TEST_MASTER_PASSWORD


def _make_device(
    base: Path, name: str, cli: FakeImbueCloudCli
) -> tuple[InstallationPaths, WorkspaceRecordStore, MultiAccountSessionStore]:
    paths = InstallationPaths(data_dir=base / name)
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    record_store = WorkspaceRecordStore(
        paths=paths,
        cli=cli,
        device_id=device_id_for_test(name),
        device_label=name,
    )
    session_store = MultiAccountSessionStore(data_dir=paths.data_dir, cli=cli, record_store=record_store)
    return paths, record_store, session_store


def _resolver_with_workspace(agent_id: AgentId, host_id: HostId, name: str) -> MngrCliBackendResolver:
    agents = [{"id": str(agent_id), "labels": {"is_primary": "true"}, "host": {"id": str(host_id), "name": name}}]
    return make_resolver_with_data(agents_json=json.dumps({"agents": agents}))


def test_two_device_sync_round_trip_with_unlock_and_env_materialization(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # -- Device A: set a master password, provision a backed-up workspace, sync it.
    paths_a, store_a, session_a = _make_device(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    env_text = "RESTIC_REPOSITORY=s3:https://r2.example/bucket\nRESTIC_PASSWORD=ws-random-pass\n"
    write_canonical_env(paths_a, agent_id, env_text)
    resolver_a = _resolver_with_workspace(agent_id, host_id, "my-workspace")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver_a)

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["encrypted_secrets"] is not None
    # The secrets on the wire are ciphertext, never the plaintext env.
    assert "ws-random-pass" not in str(pushed["encrypted_secrets"])

    # -- Device B: fresh install, same account. Pull sees the workspace as remote.
    paths_b, store_b, session_b = _make_device(tmp_path, "desktop", cli)
    resolver_b = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    scheduler_b = WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=resolver_b)
    scheduler_b.run_one_pass()

    records_b = store_b.list_records(_USER_ID)
    assert len(records_b) == 1
    assert records_b[0].display_name == "my-workspace"
    assert records_b[0].device_label == "laptop"
    assert records_b[0].hosting_device_id == device_id_for_test("laptop")

    # Metadata is readable without any password; secrets are not (locked).
    assert not is_account_unlocked(paths_b, _USER_ID)
    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    assert store_b.decrypt_record_secrets(_USER_ID, records_b[0]) is None
    assert store_b.materialize_env_from_record(str(agent_id)) is False

    # A wrong password does not unlock; the right one installs the DEK.
    with pytest.raises(WrongMasterPasswordError):
        unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr("wrong"))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert is_account_unlocked(paths_b, _USER_ID)
    assert store_b.locked_account_user_ids([_USER_ID]) == []

    # Unlocked: the synced secrets decrypt and the backup env materializes.
    payload = store_b.decrypt_record_secrets(_USER_ID, records_b[0])
    assert payload is not None
    assert payload.restic_env == env_text
    assert store_b.materialize_env_from_record(str(agent_id)) is True
    assert read_canonical_env(paths_b, agent_id) == env_text


def test_empty_password_account_syncs_metadata_but_never_secrets(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, _store_a, session_a = _make_device(tmp_path, "laptop", cli)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
    resolver = _resolver_with_workspace(agent_id, host_id, "metadata-only")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver)

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["display_name"] == "metadata-only"
    # No master password -> the metadata-only tier: nothing secret on the wire.
    assert pushed["encrypted_secrets"] is None
    assert _EMAIL not in cli.sync_bundle_by_email


def test_setting_a_password_later_pushes_the_pending_secrets(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a = _make_device(tmp_path, "laptop", cli)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
    resolver = _resolver_with_workspace(agent_id, host_id, "upgraded")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None

    # Setting a master password writes the parts the account's default state excluded.
    set_master_password(store_a, resolver, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is not None
    assert is_master_password_set_for_account(paths_a, _USER_ID) and is_account_unlocked(paths_a, _USER_ID)


def test_password_change_does_not_degrade_other_device_secrets(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # Device A hosts a backed-up workspace with a password set and syncs it.
    paths_a, _store_a, session_a = _make_device(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
    resolver_a = _resolver_with_workspace(agent_id, host_id, "hosted-on-laptop")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver_a)
    original_blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert original_blob is not None

    # Device B pulls, unlocks, and materializes the env, so partial secret
    # material (the env, but not the laptop's SSH key) now exists on B.
    paths_b, store_b, session_b = _make_device(tmp_path, "desktop", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=empty_resolver).run_one_pass()
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_env_from_record(str(agent_id)) is True

    # A password change on B is rewrap-only: push_all_secrets must not rebuild
    # the laptop-hosted record from B's partial material and overwrite the
    # laptop's full blob -- even when B's discovery can see the workspace.
    change_master_password(store_b, _USER_ID, _EMAIL, SecretStr("a different passphrase"))
    resolver_b = _resolver_with_workspace(agent_id, host_id, "hosted-on-laptop")
    store_b.push_all_secrets(_USER_ID, _EMAIL, resolver_b)

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == original_blob


def test_scheduler_pass_converts_legacy_state_and_tombstones_absent_rows(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths, store, session = _make_device(tmp_path, "laptop", cli)

    # Legacy install state: an associations file naming a live workspace and
    # a saved plaintext master password with its hash.
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    (paths.data_dir / "workspace_associations.json").write_text(json.dumps({_USER_ID: [str(agent_id)]}))
    (paths.data_dir / "backup_password").write_text("legacy-pass\n")
    resolver = _resolver_with_workspace(agent_id, host_id, "legacy-ws")
    scheduler = WorkspaceSyncScheduler(record_store=store, session_store=session, resolver=resolver)

    scheduler.run_one_pass()

    # The association migrated into a pushed record and the legacy file retired.
    assert store.associations_view() == {_USER_ID: [str(agent_id)]}
    assert not (paths.data_dir / "workspace_associations.json").exists()
    assert str(agent_id) in cli.sync_records_by_email[_EMAIL]
    # The legacy password files are retired and carry no password over: the
    # account starts with no master password, holding its default key.
    assert not (paths.data_dir / "backup_password").exists()
    assert (paths.data_dir / "backup_password.pre-sync").exists()
    assert _EMAIL not in cli.sync_bundle_by_email
    assert read_bundle_mirror(paths, _USER_ID) is None
    assert load_dek(paths, _USER_ID) == cli.default_key_of(_EMAIL)

    # The workspace disappears locally (definitively absent) -> tombstoned.
    # Absence only counts once the record's provider has produced a snapshot
    # (a provider that never reported proves nothing), so seed one.
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    empty_resolver.update_providers(
        provider_name=ProviderInstanceName("local"),
        provider=None,
        error=None,
        last_snapshot_at=datetime.now(timezone.utc),
    )
    scheduler_after = WorkspaceSyncScheduler(record_store=store, session_store=session, resolver=empty_resolver)
    scheduler_after.run_one_pass()
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["state"] == "destroyed"


# SSH material materialization (cloud rows accessible from any install)


def _cloud_host_key_dir(profile_dir: Path, host_id: HostId) -> Path:
    instance_name = imbue_cloud_provider_name_for_user(_USER_ID)
    return profile_dir / "providers" / "imbue_cloud" / instance_name / "hosts" / str(host_id)


def _pin_at_line_endpoint(
    known_hosts_path: Path, known_hosts_line: str, public_key: str, host_id: HostId, origin: HostKeyOrigin
) -> None:
    """Pin ``public_key`` at the endpoint named by a known_hosts line's leading field."""
    endpoint = parse_known_hosts_address(known_hosts_line.split()[0])
    assert endpoint is not None
    pin_host_key(known_hosts_path, endpoint[0], endpoint[1], public_key, host_id=host_id, origin=origin)


def _resolver_with_workspace_on(
    provider_kind: str, agent_id: AgentId, host_id: HostId, name: str
) -> MngrCliBackendResolver:
    agents = [
        {
            "id": str(agent_id),
            "labels": {"is_primary": "true"},
            "host": {"id": str(host_id), "name": name},
            "provider": provider_kind,
        }
    ]
    return make_resolver_with_data(agents_json=json.dumps({"agents": agents}))


def _cloud_resolver_with_workspace(agent_id: AgentId, host_id: HostId, name: str) -> MngrCliBackendResolver:
    return _resolver_with_workspace_on(imbue_cloud_provider_name_for_user(_USER_ID), agent_id, host_id, name)


def _provision_cloud_workspace(
    paths: InstallationPaths, session: MultiAccountSessionStore, profile_dir: Path, cli: FakeImbueCloudCli
) -> tuple[AgentId, HostId, str, str]:
    """Lease a cloud machine on the given device: per-host key on disk, record pushed with full secrets."""
    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    private_key = generate_test_ssh_private_key()
    known_hosts_line = f"[198.51.100.7]:22001 ssh-ed25519 AAAATESTPIN{uuid4().hex}"
    key_dir = _cloud_host_key_dir(profile_dir, host_id)
    key_dir.mkdir(parents=True)
    (key_dir / "ssh_key").write_text(private_key)
    (key_dir / "known_hosts").write_text(known_hosts_line + "\n")

    resolver = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    session.associate_workspace(_USER_ID, str(agent_id), resolver)
    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["encrypted_secrets"] is not None
    assert pushed["hosting_device_id"] is None
    return agent_id, host_id, private_key, known_hosts_line


def _provision_cloud_workspace_on_device_a(tmp_path: Path, cli: FakeImbueCloudCli) -> tuple[AgentId, HostId, str, str]:
    """Device A leases a cloud machine: per-host key on disk, record pushed with full secrets."""
    paths_a, _, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    return _provision_cloud_workspace(paths_a, session_a, profile_a, cli)


def test_unlock_materializes_cloud_row_ssh_material_on_a_fresh_install(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, private_key, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    # Device B: fresh install, pulls the record, unlocks, materializes.
    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    # Still locked: materialization is a no-op.
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    key_path = key_dir_b / "ssh_key"
    assert key_path.read_text() == private_key
    assert (key_path.stat().st_mode & 0o777) == 0o600
    # The derived public half exists (mngr regenerates the pair when it is missing).
    public_text = (key_dir_b / "ssh_key.pub").read_text()
    assert public_text.startswith("ssh-ed25519 ")
    assert known_hosts_line in (key_dir_b / "known_hosts").read_text()
    # Idempotent: unchanged material reports nothing written.
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False


def test_materializer_applies_advanced_synced_material_to_a_host_this_install_leased(tmp_path: Path) -> None:
    """A lease held here grants no standing authority once the record advanced past this device.

    Another install can legitimately adopt the host (rotating its sshd keys and
    per-host client key) and push the rotated material; the leasing install
    must converge on it or the host becomes permanently unreachable from here.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, synced_key, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    # B holds its own lease for this host (lease.json + its own keypair), but
    # the record carries different, never-applied-here material.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    key_dir_b.mkdir(parents=True)
    (key_dir_b / "ssh_key").write_text(generate_test_ssh_private_key())
    (key_dir_b / "lease.json").write_text("{}")

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    assert (key_dir_b / "ssh_key").read_text() == synced_key
    assert known_hosts_line in (key_dir_b / "known_hosts").read_text()


def test_materializer_keeps_leaseholder_material_the_record_has_not_advanced_past(tmp_path: Path) -> None:
    """The leasing install's local rotation, not yet pushed, is never clobbered by the older record.

    The revision + content-hash gate is what protects it: the record's payload
    is the one this device contributed, so re-applying is not due -- and the
    rotated pin is user-origin, so the bootstrap-drift hatch stays closed too.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_b, store_b, session_b, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    _, host_id, _, known_hosts_line = _provision_cloud_workspace(paths_b, session_b, profile_b, cli)

    # B is the leaseholder and contributed the record's current material; it
    # then rotates its key material locally, ahead of any push.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    (key_dir_b / "lease.json").write_text("{}")
    rotated_key = generate_test_ssh_private_key()
    (key_dir_b / "ssh_key").write_text(rotated_key)
    (key_dir_b / "ssh_key.pub").write_text("ssh-ed25519 AAAAROTATEDPUB rotated\n")
    rotated_pin = f"ssh-ed25519 AAAAROTATEDPIN{uuid4().hex}"
    _pin_at_line_endpoint(
        key_dir_b / "known_hosts", known_hosts_line, rotated_pin, host_id=host_id, origin=HostKeyOrigin.USER
    )

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False
    assert (key_dir_b / "ssh_key").read_text() == rotated_key
    pins = load_current_host_key_pins(key_dir_b / "known_hosts")
    assert [pin.public_key for pin in pins] == [rotated_pin]


def test_materializer_reapplies_record_pins_over_stale_bootstrap_pins_despite_a_stamped_revision(
    tmp_path: Path,
) -> None:
    """Regression: a leased-here host whose apply was skipped by an older client converges anyway.

    Older clients stamped ``last_applied_secrets_revision`` while skipping the
    SSH half for leased-here hosts, leaving only stale bootstrap (bake-time)
    pins behind -- so the revision gate alone would never reopen. The
    bootstrap-drift hatch must detect that the record's pins were never
    absorbed and re-apply them.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, synced_key, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    paths_b, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    # B leased the host long ago: lease.json, an old keypair, and a stale
    # BOOTSTRAP pin (the connector's bake-time key) at the record's endpoint.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    key_dir_b.mkdir(parents=True)
    (key_dir_b / "ssh_key").write_text(generate_test_ssh_private_key())
    (key_dir_b / "ssh_key.pub").write_text("ssh-ed25519 AAAAOLDPUB old\n")
    (key_dir_b / "lease.json").write_text("{}")
    _pin_at_line_endpoint(
        key_dir_b / "known_hosts",
        known_hosts_line,
        f"ssh-ed25519 AAAABAKETIME{uuid4().hex}",
        host_id=host_id,
        origin=HostKeyOrigin.BOOTSTRAP,
    )

    # Simulate the older client's stamp: revision marked applied with a
    # non-matching parity hash, persisted in the on-disk replica.
    replica_path = paths_b.data_dir / "workspace_records" / f"{_USER_ID}.json"
    replica = json.loads(replica_path.read_text())
    for row in replica["records"]:
        if row["agent_id"] == str(agent_id):
            row["last_applied_secrets_revision"] = row["revision"]
            row["secrets_content_hash"] = "0" * 64
    replica_path.write_text(json.dumps(replica))
    store_fresh = WorkspaceRecordStore(
        paths=paths_b,
        mngr_host_dir=profile_b.parent.parent,
        cli=cli,
        device_id=device_id_for_test("desktop"),
        device_label="desktop",
    )

    assert store_fresh.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    assert (key_dir_b / "ssh_key").read_text() == synced_key
    pins = load_current_host_key_pins(key_dir_b / "known_hosts")
    assert [pin.public_key for pin in pins] == [" ".join(known_hosts_line.split()[1:])]
    assert pins[0].origin is HostKeyOrigin.USER


def test_materializer_replaces_a_placeholder_keypair(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, synced_key, _ = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    # The provider generated a placeholder pair when it discovered the lease
    # without a local key; no lease.json exists, so the synced key must win.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    key_dir_b.mkdir(parents=True)
    (key_dir_b / "ssh_key").write_text(generate_test_ssh_private_key())

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    assert (key_dir_b / "ssh_key").read_text() == synced_key


def test_sweep_removes_key_dirs_for_tombstoned_records_but_keeps_owned_leases_and_unrecorded_dirs(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, _ = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    assert key_dir_b.is_dir()

    # A dir with no record at all is never swept: absence is not evidence that the host is gone
    # (a long create may not have pushed its record yet).
    unrecorded_dir = _cloud_host_key_dir(profile_b, HostId.generate())
    unrecorded_dir.mkdir(parents=True)
    (unrecorded_dir / "ssh_key").write_text(generate_test_ssh_private_key())
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert unrecorded_dir.is_dir()

    # The workspace is destroyed from another install; B pulls the tombstone and sweeps the dir at once.
    server_record = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    server_record["state"] = "destroyed"
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert not key_dir_b.exists()
    assert unrecorded_dir.is_dir()

    # A tombstoned row whose dir still holds a lease this device owns is kept.
    key_dir_b.mkdir(parents=True)
    (key_dir_b / "lease.json").write_text("{}")
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert key_dir_b.is_dir()


def test_sweep_removes_a_tombstoned_connection_workspaces_key_dir_in_its_own_layout(tmp_path: Path) -> None:
    """A Modal workspace destroyed on device A loses its per-host dir under the connection instance on device B."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, connections_a, profile_a = make_profiled_device_with_connections_for_test(
        tmp_path, "laptop", cli
    )
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    connection_id = add_modal_connection_for_test(connections_a, _USER_ID, "team modal")
    connections_a.push_connection(_USER_ID, _EMAIL, str(connection_id))
    instance = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    paths_on_a = host_access_paths(profile_a, instance, host_id)
    assert paths_on_a is not None
    paths_on_a.per_host_dir.mkdir(parents=True)
    (paths_on_a.per_host_dir / "modal_ssh_key").write_text("MODAL-CLIENT-KEY")
    (paths_on_a.per_host_dir / "host_key").write_text("MODAL-HOST-KEY")
    session_a.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on(instance, agent_id, host_id, "ws")
    )

    _, store_b, _, connections_b, profile_b = make_profiled_device_with_connections_for_test(tmp_path, "desktop", cli)
    assert connections_b.pull(_USER_ID, _EMAIL).is_changed
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    paths_on_b = host_access_paths(profile_b, instance, host_id)
    assert paths_on_b is not None
    assert (paths_on_b.per_host_dir / "modal_ssh_key").is_file()

    # Device A destroys the workspace; the next sync on B tombstones the row and sweeps the dir.
    store_a.tombstone_record(_USER_ID, _EMAIL, str(agent_id))
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert not paths_on_b.per_host_dir.exists()


def test_sweep_leaves_a_device_hosted_rows_key_dir_alone_when_its_row_is_tombstoned(tmp_path: Path) -> None:
    """A lima dir lives on its hosting device alone and is never re-laid from the record, so a tombstone
    (which local discovery may still overturn) must not cost the live host its only client key."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, _, profile_a = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    lima_paths = host_access_paths(profile_a, "lima", host_id)
    assert lima_paths is not None
    lima_paths.per_host_dir.mkdir(parents=True)
    (lima_paths.per_host_dir / "root_ssh_key").write_text("LIMA-ROOT-KEY")
    session_a.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on("lima", agent_id, host_id, "ws")
    )

    store_a.tombstone_record(_USER_ID, _EMAIL, str(agent_id))
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)

    assert (lima_paths.per_host_dir / "root_ssh_key").is_file()


def test_sweep_leaves_a_device_hosted_connection_rows_key_dir_alone_when_its_row_is_tombstoned(
    tmp_path: Path,
) -> None:
    """A row on a local-profile connection is hosted by this device: local discovery alone tombstones it
    and may still resurrect it, so its per-host dir (which the provider's own destroy removes) is left."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, connections_a, profile_a = make_profiled_device_with_connections_for_test(
        tmp_path, "laptop", cli
    )
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    connection_id = add_modal_connection_for_test(connections_a, LOCAL_PROFILE_USER_ID, "this device only")
    instance = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    modal_paths = host_access_paths(profile_a, instance, host_id)
    assert modal_paths is not None
    modal_paths.per_host_dir.mkdir(parents=True)
    (modal_paths.per_host_dir / "modal_ssh_key").write_text("MODAL-CLIENT-KEY")
    session_a.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on(instance, agent_id, host_id, "ws")
    )
    found = store_a.find_record_any_state(str(agent_id))
    assert found is not None and found[1].hosting_device_id == store_a.device_id

    store_a.tombstone_record(_USER_ID, _EMAIL, str(agent_id))
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)

    assert (modal_paths.per_host_dir / "modal_ssh_key").is_file()


def test_a_change_of_backup_destination_told_to_the_store_reaches_the_record(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:v1\n")
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver_a)
    revision_before = int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]))

    # Unchanged material: a reconcile pushes nothing new.
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    assert int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"])) == revision_before

    # The backups move to another repository, and whatever moved them tells the store.
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:v2-rotated\n")
    session_a.set_backup_credentials_in_record(str(agent_id))
    assert int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"])) > revision_before
    secrets = _server_secrets(paths_a, cli, agent_id)
    assert secrets["restic_env"] == "RESTIC_REPOSITORY=s3:v2-rotated\n"
    # The first repository's credentials hold the only password that opens it, so they are kept.
    assert secrets["restic_env_archived"] == {"s3:v1": "RESTIC_REPOSITORY=s3:v1\n"}

    # A fresh install decrypts the rotated env.
    paths_b, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    records_b = store_b.list_records(_USER_ID)
    assert len(records_b) == 1
    payload = store_b.decrypt_record_secrets(_USER_ID, records_b[0])
    assert payload is not None
    assert payload.restic_env == "RESTIC_REPOSITORY=s3:v2-rotated\n"


def _server_secrets(paths: InstallationPaths, cli: FakeImbueCloudCli, agent_id: AgentId) -> dict[str, object]:
    """The encrypted part of the record the fake connector holds, decrypted with this device's key: its own
    contents, without the record it names."""
    dek = load_dek(paths, _USER_ID)
    assert dek is not None
    blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    return without_sealed_for(json.loads(decrypt_secrets(dek, b64decode(blob))))


def _rewrite_server_secrets(
    paths: InstallationPaths, cli: FakeImbueCloudCli, agent_id: AgentId, secrets: Mapping[str, object]
) -> None:
    """Have another client store ``secrets`` as the encrypted part of the record the fake connector holds."""
    dek = load_dek(paths, _USER_ID)
    assert dek is not None
    rewrite_record_secrets_as_another_client(cli, _EMAIL, agent_id, dek, secrets)


def test_a_device_with_partial_material_fills_what_the_record_lacks_and_replaces_nothing(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, _ = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    # Device B is unlocked, sees the cloud workspace in its own discovery, and
    # holds only PARTIAL local material: a backup env the record lacks, and no
    # SSH key. Its reconcile adds the env and leaves the record's key material.
    paths_b, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    secrets_before = _server_secrets(paths_b, cli, agent_id)
    assert secrets_before.get("restic_env") is None
    write_canonical_env(paths_b, agent_id, "RESTIC_REPOSITORY=s3:partial-view\n")

    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)

    assert _server_secrets(paths_b, cli, agent_id) == {
        **secrets_before,
        "restic_env": "RESTIC_REPOSITORY=s3:partial-view\n",
    }


def test_a_device_without_a_backup_env_never_blanks_the_one_another_client_stored(tmp_path: Path) -> None:
    """The web client sets up a workspace's backups. A desktop that holds no env for it, and whose own
    key material then changes, writes that change and leaves the backup credentials in the record."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    # Another client stores backup credentials in the record's encrypted part.
    web_env = "RESTIC_REPOSITORY=rest:https://backups.example/u/w/\nRESTIC_PASSWORD=from-the-web\n"
    _rewrite_server_secrets(paths_a, cli, agent_id, {**_server_secrets(paths_a, cli, agent_id), "restic_env": web_env})

    # Before the desktop has read that write, its host's key is rotated on this device.
    rotated_pin = f"[198.51.100.7]:22001 ssh-ed25519 AAAAROTATED{uuid4().hex}"
    (_cloud_host_key_dir(profile_a, host_id) / "known_hosts").write_text(rotated_pin + "\n")
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    secrets_after = _server_secrets(paths_a, cli, agent_id)
    assert secrets_after["restic_env"] == web_env
    assert rotated_pin in str(secrets_after["ssh_known_hosts"])

    # And the desktop's own copy of the env is rebuilt from the record.
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_a, agent_id) == web_env


def test_a_key_rotation_an_earlier_build_never_wrote_is_kept_and_written_after_the_update(tmp_path: Path) -> None:
    """An earlier build kept a rotation of a host's keys as a rebuilt encrypted part in its dirty row. The
    first pass after the update leaves the rotated files as they are, where the record's older material
    would lock this device out of the host, and the next pass writes them to the record."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    record_before_the_rotation = dict(cli.sync_records_by_email[_EMAIL][str(agent_id)])
    known_hosts_path = _cloud_host_key_dir(profile_a, host_id) / "known_hosts"
    rotated_pin = f"[198.51.100.7]:22001 ssh-ed25519 AAAAROTATED{uuid4().hex}"
    known_hosts_path.write_text(rotated_pin + "\n")
    # What that build's row held: the encrypted part rebuilt from the rotated files, at the revision it
    # last read, with no word of what it owed. The connector never got it.
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    (row_after_the_rotation,) = store_a.list_records(_USER_ID)
    cli.sync_records_by_email[_EMAIL][str(agent_id)] = record_before_the_rotation
    write_replica_as_an_earlier_build(
        paths_a,
        _USER_ID,
        row_after_the_rotation.model_copy_update(
            to_update(row_after_the_rotation.field_ref().revision, int(str(record_before_the_rotation["revision"]))),
            to_update(row_after_the_rotation.field_ref().is_dirty, True),
        ),
    )
    updated_store = WorkspaceRecordStore(
        paths=paths_a,
        mngr_host_dir=store_a.mngr_host_dir,
        cli=cli,
        device_id=store_a.device_id,
        device_label=store_a.device_label,
        connection_store=store_a.connection_store,
    )

    updated_store.reconcile({_USER_ID: _EMAIL}, resolver_a)
    updated_store.materialize_account_synced_secrets(_USER_ID, _EMAIL)

    assert rotated_pin in known_hosts_path.read_text()
    assert updated_store.list_records(_USER_ID)[0].pending_secrets_actions == (
        RecordSecretsActionKind.SET_HOST_ACCESS,
    )

    updated_store.reconcile({_USER_ID: _EMAIL}, resolver_a)

    assert rotated_pin in str(_server_secrets(paths_a, cli, agent_id)["ssh_known_hosts"])
    assert updated_store.list_records(_USER_ID)[0].pending_secrets_actions == ()


def test_turning_backups_off_archives_the_credentials_in_the_record_and_on_other_devices(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    env = "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n"
    write_canonical_env(paths_a, agent_id, env)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    paths_b, store_b, session_b, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_b, agent_id) == env

    # Device A turns backups off: its env is archived, and the store is told.
    archive_canonical_env(paths_a, agent_id, now=datetime.now(timezone.utc))
    session_a.archive_backup_credentials_in_record(str(agent_id))

    # The record keeps the credentials, which hold the repository's only password, and none is in use.
    archived_secrets = _server_secrets(paths_a, cli, agent_id)
    assert "restic_env" not in archived_secrets
    assert archived_secrets["restic_env_archived"] == {"s3:v1": env}
    # A's own sync does not put the env back from the record.
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_a, agent_id) is None
    # B still holds the env when it reads the record. Its sync does not put the env back in use from
    # its file, and it archives its own copy.
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert _server_secrets(paths_a, cli, agent_id) == archived_secrets
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert _server_secrets(paths_a, cli, agent_id) == archived_secrets
    assert read_canonical_env(paths_b, agent_id) is None
    assert [archive.path.read_text() for archive in list_archived_envs(paths_b, agent_id)] == [env]

    # An env that turns up on B again is not read as backups turned on: nobody told the store.
    write_canonical_env(paths_b, agent_id, env)
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert _server_secrets(paths_a, cli, agent_id) == archived_secrets

    # Turning them on again on B, for the same repository, is told, and puts the credentials back in use.
    session_b.set_backup_credentials_in_record(str(agent_id))
    assert _server_secrets(paths_a, cli, agent_id) == {**archived_secrets, "restic_env": env}


def test_an_env_put_back_while_backups_were_being_turned_off_does_not_turn_them_on_again(tmp_path: Path) -> None:
    """Turning backups off archives the env, then takes seconds to reach the workspace before the record
    is told. A backup status request in between writes the env back from the record."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    env = "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n"
    write_canonical_env(paths_a, agent_id, env)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    archive_canonical_env(paths_a, agent_id, now=datetime.now(timezone.utc))
    assert store_a.materialize_env_from_record(str(agent_id)) is True
    session_a.archive_backup_credentials_in_record(str(agent_id))

    assert read_canonical_env(paths_a, agent_id) is None
    assert [archive.path.read_text() for archive in list_archived_envs(paths_a, agent_id)] == [env, env]
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert "restic_env" not in _server_secrets(paths_a, cli, agent_id)
    assert read_canonical_env(paths_a, agent_id) is None


def test_a_payload_of_a_newer_format_that_shows_no_backup_env_does_not_archive_this_devices(tmp_path: Path) -> None:
    """A newer app may keep the backup credentials under a key this one does not read, so their absence
    from such a payload is not another device turning backups off."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    env = "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n"
    write_canonical_env(paths_a, agent_id, env)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)

    newer_payload = {
        **{name: value for name, value in _server_secrets(paths_a, cli, agent_id).items() if name != "restic_env"},
        "payload_format": SUPPORTED_PAYLOAD_FORMAT + 1,
        "backup": {"restic_env": env},
    }
    _rewrite_server_secrets(paths_a, cli, agent_id, newer_payload)

    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)

    assert read_canonical_env(paths_a, agent_id) == env
    assert _server_secrets(paths_a, cli, agent_id) == newer_payload


def test_desktop_push_in_a_cas_window_is_rebuilt_on_the_stored_record_and_keeps_both_edits(tmp_path: Path) -> None:
    """Desktop and web editing one record inside one CAS window converges.

    The web client edited the record (bumping the server revision) between the
    desktop's read and its push. The desktop's push is refused and built again
    on the record the refusal answered, naming the one field the desktop
    changed, so the web's edit of another field stands. The replica converges
    on the stored record with no dirty row left behind.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a = _make_device(tmp_path, "laptop", cli)

    agent_id = AgentId.generate()
    host_id = HostId.generate()
    resolver = _resolver_with_workspace(agent_id, host_id, "crossed-edit-ws")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver)
    server_rows = cli.sync_records_by_email[_EMAIL]
    assert int(str(server_rows[str(agent_id)]["revision"])) == 1

    # The web client edits the record concurrently: revision 2 with a color
    # the desktop's replica has never seen.
    server_rows[str(agent_id)] = {
        **server_rows[str(agent_id)],
        "revision": 2,
        "color": "#ff0000",
        "display_name": "web-name",
    }

    # The desktop renames from its stale replica (still at revision 1): the
    # push is refused, and the rename is applied to the stored record.
    stale_record = next(record for record in store_a.list_records(_USER_ID) if record.host_id == str(host_id))
    assert stale_record.revision == 1
    renamed = stale_record.model_copy_update(
        to_update(stale_record.field_ref().display_name, "desktop-name"),
    )
    store_a.upsert_local_record(_USER_ID, _EMAIL, renamed)

    stored_row = server_rows[str(agent_id)]
    assert int(str(stored_row["revision"])) == 3
    # Both clients named the name, so the later write has it. Only the web
    # named the color, so it is the web's.
    assert stored_row["display_name"] == "desktop-name"
    assert stored_row["color"] == "#ff0000"

    # The replica converged on the stored record: nothing dirty, and the web's color with it.
    converged = next(record for record in store_a.list_records(_USER_ID) if record.host_id == str(host_id))
    assert converged.revision == 3
    assert converged.is_dirty is False
    assert converged.color == "#ff0000"


def test_import_applies_synced_pins_as_user_origin_through_the_store(tmp_path: Path) -> None:
    """Materialized pins are store-backed user-origin material: a later local
    bootstrap write (e.g. a connector-fed lease-time pin) can never displace them."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, _, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    known_hosts_path = _cloud_host_key_dir(profile_b, host_id) / "known_hosts"
    assert known_hosts_line in known_hosts_path.read_text()
    record = load_host_key_record(known_hosts_path, host_id)
    assert record is not None
    assert [pin.origin for pin in record.pins] == [HostKeyOrigin.USER]

    # A bootstrap-origin write for the same endpoint bounces off the user pin.
    pin_host_key(known_hosts_path, "198.51.100.7", 22001, "ssh-ed25519 AAAABAKEKEY", host_id, HostKeyOrigin.BOOTSTRAP)
    assert known_hosts_line in known_hosts_path.read_text()
    assert "AAAABAKEKEY" not in known_hosts_path.read_text()


def test_import_is_revision_gated_so_an_unchanged_record_never_clobbers_newer_local_pins(tmp_path: Path) -> None:
    """After a record's pins are applied once, re-materializing the same revision is a
    no-op -- so a locally-rotated (newer user-origin) pin survives every later pass
    until the record actually advances."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, _, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    # B rotates the endpoint's key locally (newer user-origin material).
    known_hosts_path = _cloud_host_key_dir(profile_b, host_id) / "known_hosts"
    rotated_key = f"ssh-ed25519 AAAAROTATED{uuid4().hex}"
    pin_host_key(known_hosts_path, "198.51.100.7", 22001, rotated_key, host_id, HostKeyOrigin.USER)

    # The record has not advanced: another pass must not re-apply its old pin.
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False
    content = known_hosts_path.read_text()
    assert rotated_key in content
    assert known_hosts_line not in content


def test_a_metadata_only_revision_advance_does_not_clobber_a_local_rotation(tmp_path: Path) -> None:
    """A rename pushed from another device advances the revision while carrying the
    unchanged secrets blob -- re-applying that payload must not displace a rotation
    this device ran that the record has not caught up to (the old key would brick
    access: the host already serves the rotated one)."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, old_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    # B rotates locally: new client key on disk, new user-origin endpoint pin.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    rotated_private_key = generate_test_ssh_private_key()
    (key_dir_b / "ssh_key").write_text(rotated_private_key)
    rotated_pin = f"ssh-ed25519 AAAAROTATED{uuid4().hex}"
    pin_host_key(key_dir_b / "known_hosts", "198.51.100.7", 22001, rotated_pin, host_id, HostKeyOrigin.USER)

    # Another device pushes a rename: the revision advances, the secrets do not.
    wire = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    wire["display_name"] = "renamed-elsewhere"
    wire["revision"] = int(str(wire["revision"])) + 1

    # B's next pull + materialize must skip the unchanged payload outright.
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False
    assert (key_dir_b / "ssh_key").read_text() == rotated_private_key
    content = (key_dir_b / "known_hosts").read_text()
    assert rotated_pin in content
    assert old_line not in content


def test_a_drifted_local_env_is_converged_to_the_record_and_kept_as_an_archive(tmp_path: Path) -> None:
    """A device holding an env that differs from the record's converges to the
    record on its first gated apply (record-wins for credentials nobody told
    the store of). The env it held opens another repository and may hold that
    repository's only password, so it is kept as an archive, on the device and
    in the record, and is never put in use."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # Device A provisions the cloud workspace, then adds a backup env to the record.
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    record_env = "RESTIC_REPOSITORY=s3:https://r2.example/bucket\nRESTIC_PASSWORD=record-pass\n"
    write_canonical_env(paths_a, agent_id, record_env)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    # Device B already holds a different local env for this workspace.
    paths_b, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    drifted_env = "RESTIC_REPOSITORY=s3:elsewhere\nRESTIC_PASSWORD=drifted\n"
    write_canonical_env(paths_b, agent_id, drifted_env)
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    # B's drifted env was replaced by the record's, and kept aside.
    assert read_canonical_env(paths_b, agent_id) == record_env
    assert [archive.path.read_text() for archive in list_archived_envs(paths_b, agent_id)] == [drifted_env]

    # B's reconcile fills the record's archive with it, and leaves the credentials in use alone.
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    secrets = _server_secrets(paths_b, cli, agent_id)
    assert secrets["restic_env"] == record_env
    assert secrets["restic_env_archived"] == {"s3:elsewhere": drifted_env}

    # Nothing is left to write after that.
    revision_before = int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]))
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"])) == revision_before
    assert len(list_archived_envs(paths_b, agent_id)) == 1


def test_a_backup_env_that_cannot_be_converged_is_left_for_the_next_pass(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root creates a file in a directory whatever its mode, so no failed write can be staged")
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    record_env = "RESTIC_REPOSITORY=s3:https://r2.example/bucket\nRESTIC_PASSWORD=record-pass\n"
    write_canonical_env(paths_a, agent_id, record_env)
    store_a.reconcile({_USER_ID: _EMAIL}, _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws"))
    paths_b, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    drifted_env = "RESTIC_REPOSITORY=s3:elsewhere\nRESTIC_PASSWORD=drifted\n"
    write_canonical_env(paths_b, agent_id, drifted_env)
    # A directory nothing can be created in makes every write beside the env fail.
    env_dir = canonical_env_path(paths_b, agent_id).parent
    env_dir.chmod(0o500)
    try:
        store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    finally:
        env_dir.chmod(0o700)

    assert read_canonical_env(paths_b, agent_id) == drifted_env
    assert store_b.list_records(_USER_ID)[0].last_applied_secrets_revision is None

    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_b, agent_id) == record_env


def test_a_locally_newer_env_is_never_clobbered_and_propagates_outward(tmp_path: Path) -> None:
    """The env producer's protection: after a device re-provisions backups
    locally and tells the store, the change is owed to the record, so
    materialization cannot overwrite the fresh env with the record's older
    one -- and the device's next write delivers it, converging the OTHER
    devices instead."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # Device A provisions the workspace with env v1; device B reaches parity.
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n")
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    paths_b, store_b, session_b, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    # B re-provisions backups locally (env v2) while the connector cannot be
    # reached. A materialize pass running before the change reaches the record
    # must not clobber it with the record's v1.
    new_env = "RESTIC_REPOSITORY=s3:v2-reprovisioned\nRESTIC_PASSWORD=two\n"
    write_canonical_env(paths_b, agent_id, new_env)
    cli.is_sync_offline = True
    session_b.set_backup_credentials_in_record(str(agent_id))
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_b, agent_id) == new_env
    cli.is_sync_offline = False

    # B's reconcile writes the owed change; A converges on its next pass, and keeps the env it replaces.
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_a, agent_id) == new_env
    assert [archive.path.read_text() for archive in list_archived_envs(paths_a, agent_id)] == [
        "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n"
    ]


def test_an_env_change_nobody_told_the_store_of_is_never_written_to_the_record(tmp_path: Path) -> None:
    """Nothing about a workspace's backup credentials is read from the env files: a differing env on a
    device says nothing of what the workspace uses, so the record keeps the credentials it holds."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    record_env = "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n"
    write_canonical_env(paths_a, agent_id, record_env)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    secrets_before = _server_secrets(paths_a, cli, agent_id)

    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:v2\nRESTIC_PASSWORD=two\n")
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    assert _server_secrets(paths_a, cli, agent_id) == secrets_before


def test_env_convergence_covers_rows_hosted_on_another_device(tmp_path: Path) -> None:
    """Env convergence is not cloud-only: a device that materialized a
    locally-hosted (e.g. lima) row's env for backup access picks up a rotated
    env from the record, even though the row has no SSH half here."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # Device A hosts a local-provider workspace with a backup env and syncs it.
    paths_a, store_a, session_a = _make_device(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    write_canonical_env(paths_a, agent_id, "RESTIC_REPOSITORY=s3:v1\nRESTIC_PASSWORD=one\n")
    resolver_a = _resolver_with_workspace(agent_id, host_id, "lima-ws")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver_a)

    # Device B pulls, unlocks, and materializes the env (write-if-missing path).
    paths_b, store_b, _ = _make_device(tmp_path, "desktop", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    store_b.reconcile({_USER_ID: _EMAIL}, empty_resolver)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_b, agent_id) is not None

    # A moves the backups to another repository and tells the store; B converges on its next pass.
    rotated_env = "RESTIC_REPOSITORY=s3:v2-rotated\nRESTIC_PASSWORD=two\n"
    write_canonical_env(paths_a, agent_id, rotated_env)
    session_a.set_backup_credentials_in_record(str(agent_id))
    store_b.reconcile({_USER_ID: _EMAIL}, empty_resolver)
    store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL)
    assert read_canonical_env(paths_b, agent_id) == rotated_env


def test_import_reapplies_pins_when_the_rendered_known_hosts_file_went_missing(tmp_path: Path) -> None:
    """The revision gate has a missing-file escape hatch: a wiped known_hosts file is
    restored from the record even though the revision has not advanced."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _, host_id, _, known_hosts_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    known_hosts_path = _cloud_host_key_dir(profile_b, host_id) / "known_hosts"
    known_hosts_path.unlink()
    host_key_store_path(known_hosts_path).unlink()

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    assert known_hosts_line in known_hosts_path.read_text()


def test_hosting_device_pin_rotation_replaces_pins_on_other_devices_on_the_next_pull(tmp_path: Path) -> None:
    """The whole cross-device rotation story: the hosting device re-pins an endpoint
    (user-origin), its reconcile re-pushes the record (revision advances), and the
    other device's next materialize pass replaces its same-endpoint pin."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)

    # Device A provisions the cloud workspace (device made here so its store stays in hand).
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, old_line = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    key_dir_a = _cloud_host_key_dir(profile_a, host_id)
    resolver_a = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")

    # Device B pulls, unlocks, and materializes the original pin.
    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    known_hosts_path_b = _cloud_host_key_dir(profile_b, host_id) / "known_hosts"
    assert old_line in known_hosts_path_b.read_text()

    # A rotates the endpoint's pin; its reconcile re-pushes the changed material.
    new_key = f"ssh-ed25519 AAAANEWKEY{uuid4().hex}"
    pin_host_key(key_dir_a / "known_hosts", "198.51.100.7", 22001, new_key, host_id, HostKeyOrigin.USER)
    store_a.reconcile({_USER_ID: _EMAIL}, resolver_a)

    # B's next pull + materialize converges on the rotated pin.
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    content_b = known_hosts_path_b.read_text()
    assert new_key in content_b
    assert old_line not in content_b


def test_rotation_run_on_a_non_leasing_device_propagates_through_the_record(tmp_path: Path) -> None:
    """The lost-device healing path: a healthy device that only ever *materialized* a
    cloud workspace's material rotates its keys locally (what `mngr imbue_cloud hosts
    rotate` leaves on disk) and its next reconcile re-pushes the record -- the
    materialization parity stamp is what makes that device eligible to push. A third
    fresh device then converges on the rotated material."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, old_line = _provision_cloud_workspace_on_device_a(tmp_path, cli)

    # Device B materializes the full material (and with it the parity stamp).
    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    revision_before = int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]))

    # A stable pass first: parity means nothing to push.
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"])) == revision_before

    # B rotates locally: new client key on disk, new user-origin endpoint pin.
    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    rotated_private_key = generate_test_ssh_private_key()
    (key_dir_b / "ssh_key").write_text(rotated_private_key)
    rotated_pin = f"ssh-ed25519 AAAAROTATEDHOSTKEY{uuid4().hex}"
    pin_host_key(key_dir_b / "known_hosts", "198.51.100.7", 22001, rotated_pin, host_id, HostKeyOrigin.USER)

    # B's next reconcile detects the drift from its parity stamp and re-pushes.
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    assert int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"])) > revision_before

    # A fresh third device materializes the rotated material, not the original.
    _, store_c, _, profile_c = make_profiled_device_for_test(tmp_path, "tablet", cli)
    store_c.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_c, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_c.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    key_dir_c = _cloud_host_key_dir(profile_c, host_id)
    assert (key_dir_c / "ssh_key").read_text() == rotated_private_key
    content_c = (key_dir_c / "known_hosts").read_text()
    assert rotated_pin in content_c
    assert old_line not in content_c


def test_an_account_with_only_a_synced_connection_is_locked_on_a_fresh_device_after_its_first_key_check(
    tmp_path: Path,
) -> None:
    """The stored bundle is what makes an account locked on a device, whatever of the account has reached it:
    the device's check of its key mirrors the bundle, and the unlock then opens the connection."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, _, _, connections_a, _ = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    connection_id = add_modal_connection_for_test(connections_a, _USER_ID, "team modal")
    connections_a.push_connection(_USER_ID, _EMAIL, str(connection_id))

    paths_b, store_b, _, connections_b, _ = make_profiled_device_with_connections_for_test(tmp_path, "desktop", cli)
    assert connections_b.pull(_USER_ID, _EMAIL).is_changed
    (record_b,) = connections_b.list_connections(_USER_ID)
    assert store_b.list_records(_USER_ID) == []
    assert not is_master_password_set_for_account(paths_b, _USER_ID)
    store_b.reconcile_key_bundle(_USER_ID, _EMAIL)

    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    assert connections_b.availability(_USER_ID, record_b) is ConnectionAvailability.LOCKED

    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    assert store_b.locked_account_user_ids([_USER_ID]) == []
    assert connections_b.availability(_USER_ID, record_b) is ConnectionAvailability.AVAILABLE


# Host access material for every backend (payload format 2)


def test_a_workspace_on_an_account_owned_connection_reaches_another_device(tmp_path: Path) -> None:
    """Device A creates a Modal workspace on a synced connection; device B pulls the connection, unlocks,
    and gets the host's per-host keys and pins laid down under its own copy of the connection instance."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, connections_a, profile_a = make_profiled_device_with_connections_for_test(
        tmp_path, "laptop", cli
    )
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    connection_id = add_modal_connection_for_test(connections_a, _USER_ID, "team modal")
    connections_a.push_connection(_USER_ID, _EMAIL, str(connection_id))
    instance = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    paths_on_a = host_access_paths(profile_a, instance, host_id)
    assert paths_on_a is not None
    paths_on_a.per_host_dir.mkdir(parents=True)
    (paths_on_a.per_host_dir / "modal_ssh_key").write_text("MODAL-CLIENT-KEY")
    (paths_on_a.per_host_dir / "modal_ssh_key.pub").write_text("ssh-ed25519 AAAA-client")
    (paths_on_a.per_host_dir / "host_key").write_text("MODAL-HOST-KEY")
    pin_host_key(
        paths_on_a.pin_store_by_name["known_hosts"],
        "sandbox.modal.host",
        2222,
        "ssh-ed25519 AAAA-sandbox",
        host_id,
        HostKeyOrigin.USER,
    )

    session_a.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on(instance, agent_id, host_id, "ws")
    )

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    # The row is account-synced: any device that unlocks the account may reach it.
    assert pushed["hosting_device_id"] is None
    record_a = store_a.list_records(_USER_ID)[0]
    payload_a = store_a.decrypt_record_secrets(_USER_ID, record_a)
    assert payload_a is not None and payload_a.host_access is not None
    assert payload_a.payload_format == SUPPORTED_PAYLOAD_FORMAT
    assert payload_a.host_access.layout == "modal"
    assert payload_a.host_access.files["modal_ssh_key"] == "MODAL-CLIENT-KEY"
    assert payload_a.ssh_private_key is None

    # Device B: pulls the connection and the record, unlocks, materializes.
    _, store_b, _, connections_b, profile_b = make_profiled_device_with_connections_for_test(tmp_path, "desktop", cli)
    assert connections_b.pull(_USER_ID, _EMAIL).is_changed
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    paths_on_b = host_access_paths(profile_b, instance, host_id)
    assert paths_on_b is not None
    assert (paths_on_b.per_host_dir / "modal_ssh_key").read_text() == "MODAL-CLIENT-KEY"
    assert (paths_on_b.per_host_dir / "modal_ssh_key").stat().st_mode & 0o777 == 0o600
    assert (paths_on_b.per_host_dir / "host_key").read_text() == "MODAL-HOST-KEY"
    assert (paths_on_b.per_host_dir / "known_hosts").is_symlink()
    record_b = load_host_key_record(paths_on_b.pin_store_by_name["known_hosts"], host_id)
    assert record_b is not None and [pin.public_key for pin in record_b.pins] == ["ssh-ed25519 AAAA-sandbox"]
    assert record_b.pins[0].origin is HostKeyOrigin.USER
    assert store_b.host_access_key_path(_USER_ID, store_b.list_records(_USER_ID)[0]) == (
        paths_on_b.per_host_dir / "modal_ssh_key"
    )
    # Idempotent.
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False


def test_a_device_hosted_rows_material_rides_the_record_but_is_not_laid_down_elsewhere(tmp_path: Path) -> None:
    """A lima workspace's per-host material is carried (for a later cross-device connection) while its row
    stays attributed to the hosting device, so another device materializes nothing for it."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, _, session_a, _, profile_a = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    lima_paths = host_access_paths(profile_a, "lima", host_id)
    assert lima_paths is not None
    lima_paths.per_host_dir.mkdir(parents=True)
    (lima_paths.per_host_dir / "root_ssh_key").write_text("LIMA-ROOT-KEY")
    (lima_paths.per_host_dir / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAA-vm")
    # The provider-wide legacy root key must never be collected.
    (lima_paths.per_host_dir.parent.parent / "root_ssh_key").write_text("PROVIDER-WIDE-KEY")

    session_a.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on("lima", agent_id, host_id, "ws")
    )

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["hosting_device_id"] == str(device_id_for_test("laptop"))
    _, store_b, _, _, profile_b = make_profiled_device_with_connections_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    record_b = store_b.list_records(_USER_ID)[0]
    payload_b = store_b.decrypt_record_secrets(_USER_ID, record_b)
    assert payload_b is not None and payload_b.host_access is not None
    assert payload_b.host_access.layout == "lima"
    assert payload_b.host_access.files == {
        "root_ssh_key": "LIMA-ROOT-KEY",
        "ssh_host_ed25519_key.pub": "ssh-ed25519 AAAA-vm",
    }

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is False

    assert not (profile_b / "providers" / "lima").exists()


def test_a_format_1_imbue_cloud_payload_still_materializes_after_the_format_bump(tmp_path: Path) -> None:
    """A record pushed by a pre-format-2 client carries only the imbue_cloud key fields; they still land."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, _, _ = make_profiled_device_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    dek = load_dek(paths_a, _USER_ID)
    assert dek is not None
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    private_key = generate_test_ssh_private_key()
    known_hosts_line = f"[198.51.100.7]:22001 ssh-ed25519 AAAATESTPIN{uuid4().hex}"
    legacy_payload = {"payload_format": 1, "ssh_private_key": private_key, "ssh_known_hosts": known_hosts_line + "\n"}
    cli.sync_records_by_email[_EMAIL] = {
        str(agent_id): ReplicaRecord(
            host_id=str(host_id),
            agent_id=str(agent_id),
            display_name="old-client-ws",
            provider_kind=imbue_cloud_provider_name_for_user(_USER_ID),
            hosting_device_id=None,
            state=RECORD_STATE_ACTIVE,
            encrypted_secrets=encode_encrypted_secrets(dek, json.dumps(legacy_payload).encode("utf-8")),
        ).to_wire(1)
    }

    _, store_b, _, profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.reconcile({_USER_ID: _EMAIL}, make_resolver_with_data(agents_json=json.dumps({"agents": []})))
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))

    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True

    key_dir_b = _cloud_host_key_dir(profile_b, host_id)
    assert (key_dir_b / "ssh_key").read_text() == private_key
    assert (key_dir_b / "ssh_key.pub").read_text().startswith("ssh-ed25519 ")
    assert known_hosts_line in (key_dir_b / "known_hosts").read_text()


def test_create_path_seed_of_a_cloud_machine_carries_its_provider_and_secrets(tmp_path: Path) -> None:
    """The very first push of a created cloud machine is complete enough for another device.

    The lease writes the per-host key before ``mngr create`` returns, and the
    provider follows from the account, so nothing has to wait for the
    reconcile's refresh: a device that pulls right away sees a secret-carrying
    record, reads the account as locked, and materializes the key on unlock.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, _store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    key_dir = _cloud_host_key_dir(profile_a, host_id)
    key_dir.mkdir(parents=True)
    private_key = generate_test_ssh_private_key()
    (key_dir / "ssh_key").write_text(private_key)

    session_a.associate_created_workspace(
        user_id=_USER_ID,
        agent_id=str(agent_id),
        host_id=str(host_id),
        display_name="fresh",
        color=None,
        is_cloud_row=True,
    )

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["provider_kind"] == imbue_cloud_provider_name_for_user(_USER_ID)
    assert pushed["encrypted_secrets"] is not None
    assert pushed["hosting_device_id"] is None

    paths_b, store_b, session_b, _profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    scheduler_b = WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=empty_resolver)
    scheduler_b.run_one_pass()
    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    scheduler_b.run_one_pass()
    key_path_b = store_b.host_access_key_path(_USER_ID, store_b.list_records(_USER_ID)[0])
    assert key_path_b is not None
    assert key_path_b.read_text() == private_key


def test_create_path_seed_of_a_machine_on_an_account_owned_connection_carries_the_connection(
    tmp_path: Path,
) -> None:
    """A create on a connection the account owns is seeded under that instance (not the account's Imbue
    Cloud instance), as an account-synced row, with the per-host material the create wrote."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, connections_a, profile_a = make_profiled_device_with_connections_for_test(
        tmp_path, "laptop", cli
    )
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    connection_id = add_modal_connection_for_test(connections_a, _USER_ID, "team modal")
    instance = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    paths_on_a = host_access_paths(profile_a, instance, host_id)
    assert paths_on_a is not None
    paths_on_a.per_host_dir.mkdir(parents=True)
    (paths_on_a.per_host_dir / "modal_ssh_key").write_text("MODAL-CLIENT-KEY")

    session_a.associate_created_workspace(
        user_id=_USER_ID,
        agent_id=str(agent_id),
        host_id=str(host_id),
        display_name="fresh",
        color=None,
        is_cloud_row=True,
        provider_kind=instance,
    )

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["provider_kind"] == instance
    assert pushed["hosting_device_id"] is None
    payload = store_a.decrypt_record_secrets(_USER_ID, store_a.list_records(_USER_ID)[0])
    assert payload is not None and payload.host_access is not None
    assert payload.host_access.layout == "modal"
    assert payload.host_access.files["modal_ssh_key"] == "MODAL-CLIENT-KEY"


def test_create_path_seed_of_a_local_machine_leaves_the_provider_to_discovery(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _paths_a, _store_a, session_a = _make_device(tmp_path, "laptop", cli)
    agent_id = AgentId.generate()

    session_a.associate_created_workspace(
        user_id=_USER_ID,
        agent_id=str(agent_id),
        host_id=str(HostId.generate()),
        display_name="local",
        color=None,
        is_cloud_row=False,
    )

    pushed = cli.sync_records_by_email[_EMAIL][str(agent_id)]
    assert pushed["provider_kind"] == ""
    assert pushed["encrypted_secrets"] is None
    assert pushed["hosting_device_id"] == device_id_for_test("laptop")


def test_fresh_device_mirrors_the_server_bundle_before_any_record_carries_secrets(tmp_path: Path) -> None:
    """A device signed in to an account with a master password reads as locked from its first sync.

    The mirror of the stored bundle is what marks the account locked, whether
    or not any record carries secrets yet. The unlock reads the bundle from the
    connector and not from that mirror, so it needs the connector.
    """
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, _store_a, session_a = _make_device(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    resolver_a = _resolver_with_workspace(agent_id, HostId.generate(), "no-material-yet")
    session_a.associate_workspace(_USER_ID, str(agent_id), resolver_a)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None

    paths_b, store_b, session_b = _make_device(tmp_path, "desktop", cli)
    assert read_bundle_mirror(paths_b, _USER_ID) is None
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=empty_resolver).run_one_pass()

    assert read_bundle_mirror(paths_b, _USER_ID) == cli.sync_bundle_by_email[_EMAIL]
    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    cli.is_sync_offline = True
    with pytest.raises(MasterPasswordRequestFailedError):
        unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    cli.is_sync_offline = False
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.locked_account_user_ids([_USER_ID]) == []


def test_a_master_password_set_elsewhere_between_two_passes_locks_the_device_at_the_second(tmp_path: Path) -> None:
    """The check of the device's key runs on every pass, and not once in a run of the app."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_b, store_b, session_b = _make_device(tmp_path, "desktop", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    scheduler_b = WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=empty_resolver)

    scheduler_b.run_one_pass()

    assert load_dek(paths_b, _USER_ID) == cli.default_key_of(_EMAIL)
    assert store_b.locked_account_user_ids([_USER_ID]) == []
    paths_a, _store_a, _session_a = _make_device(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths_a, _USER_ID, _EMAIL)

    scheduler_b.run_one_pass()

    assert store_b.locked_account_user_ids([_USER_ID]) == [_USER_ID]
    assert load_dek(paths_b, _USER_ID) is None


def test_with_no_master_password_a_cloud_workspace_made_on_one_device_opens_on_another_with_nothing_asked(
    tmp_path: Path,
) -> None:
    """Each device fetches the account's default key, so the machine's key reaches the second with a sync."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    _paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    WorkspaceSyncScheduler(record_store=store_a, session_store=session_a, resolver=empty_resolver).run_one_pass()
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    key_dir = _cloud_host_key_dir(profile_a, host_id)
    key_dir.mkdir(parents=True)
    private_key = generate_test_ssh_private_key()
    (key_dir / "ssh_key").write_text(private_key)

    session_a.associate_created_workspace(
        user_id=_USER_ID,
        agent_id=str(agent_id),
        host_id=str(host_id),
        display_name="fresh",
        color=None,
        is_cloud_row=True,
    )

    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is not None
    assert _EMAIL not in cli.sync_bundle_by_email
    _paths_b, store_b, session_b, _profile_b = make_profiled_device_for_test(tmp_path, "desktop", cli)
    WorkspaceSyncScheduler(record_store=store_b, session_store=session_b, resolver=empty_resolver).run_one_pass()

    assert store_b.locked_account_user_ids([_USER_ID]) == []
    key_path_b = store_b.host_access_key_path(_USER_ID, store_b.list_records(_USER_ID)[0])
    assert key_path_b is not None
    assert key_path_b.read_text() == private_key


def _server_revision(cli: FakeImbueCloudCli, agent_id: AgentId) -> int:
    return int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]))


def test_a_device_whose_doorway_does_not_serve_a_workspace_leaves_the_answer_key_its_record_names(
    tmp_path: Path,
) -> None:
    """A second desktop's own doorway serves no workspace with a machine of its own, so neither its sync pass nor
    a publish from it writes that doorway's key over the machine's."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths_a, store_a, session_a, profile_a = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths_a, session_a, profile_a, cli)
    key_reported_to_a = f"ssh-ed25519 AAAAMACHINEDOORWAYKEY{uuid4().hex}"
    assert store_a.set_reported_doorway_answer_key(str(agent_id), _EMAIL, key_reported_to_a) is True
    revision_named_by_a = _server_revision(cli, agent_id)

    _, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    store_b.local_doorway_answer_key_for = lambda _agent_id: None
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    assert store_b.materialize_account_synced_secrets(_USER_ID, _EMAIL) is True
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    store_b.set_local_doorway_answer_key(str(agent_id), _EMAIL)
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)

    assert _server_secrets(paths_a, cli, agent_id)["doorway_answer_key"] == key_reported_to_a
    assert _server_revision(cli, agent_id) == revision_named_by_a
    (row_b,) = store_b.list_records(_USER_ID)
    assert (row_b.is_dirty, row_b.pending_secrets_actions) == (False, ())


class _SharedCloudWorkspaceDevice(FrozenModel):
    """A device whose sync pass opens the listener of a shared workspace on a machine of its own, and has the
    workspace's record name the key that machine's doorway reports."""

    paths: InstallationPaths
    store: WorkspaceRecordStore
    scheduler: WorkspaceSyncScheduler
    operator: RecordingMachineOperator
    agent_id: AgentId


def _wire_shared_cloud_workspace_device(
    tmp_path: Path,
    cli: FakeImbueCloudCli,
    paths: InstallationPaths,
    store: WorkspaceRecordStore,
    session: MultiAccountSessionStore,
    agent_id: AgentId,
    host_id: HostId,
) -> _SharedCloudWorkspaceDevice:
    """Have the connector list a cloud workspace as shared, and wire a device's sync pass to it as the app wires it."""
    cli.shared_agent_ids_by_email[_EMAIL] = {str(agent_id)}
    resolver = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    operator = build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent"),
        backend_resolver=resolver,
    )
    operator.record_machine_answer_key = session.set_reported_doorway_answer_key_in_record
    scheduler = WorkspaceSyncScheduler(
        record_store=store, session_store=session, resolver=resolver, machine_operator=operator
    )
    return _SharedCloudWorkspaceDevice(
        paths=paths, store=store, scheduler=scheduler, operator=operator, agent_id=agent_id
    )


def _make_shared_cloud_workspace_device(tmp_path: Path, cli: FakeImbueCloudCli) -> _SharedCloudWorkspaceDevice:
    """A device that leased a cloud machine for a workspace the connector lists as shared."""
    paths, store, session, profile = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, host_id, _, _ = _provision_cloud_workspace(paths, session, profile, cli)
    return _wire_shared_cloud_workspace_device(tmp_path, cli, paths, store, session, agent_id, host_id)


@pytest.mark.parametrize("is_another_key_named", [False, True], ids=["record-names-none", "record-names-another"])
def test_the_pass_that_opens_a_shared_cloud_workspaces_listener_writes_the_key_its_doorway_reported(
    tmp_path: Path, is_another_key_named: bool
) -> None:
    """A workspace published from elsewhere, or before the app started: the machine's doorway reports its key in
    its answer to the open, and the record is made to name it in the same step."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    device = _make_shared_cloud_workspace_device(tmp_path, cli)
    paths, agent_id = device.paths, device.agent_id
    if is_another_key_named:
        named_before = {**_server_secrets(paths, cli, agent_id), "doorway_answer_key": "ssh-ed25519 AAAAOLDKEY"}
        _rewrite_server_secrets(paths, cli, agent_id, named_before)
    machine_key = generate_test_ssh_public_key_line()
    device.operator.machine_answer_key = machine_key

    device.scheduler.run_one_pass()
    secrets_after_the_pass_that_opened = _server_secrets(paths, cli, agent_id)
    revision_once_named = _server_revision(cli, agent_id)
    device.scheduler.run_one_pass()

    assert device.operator.web_access_calls == [(str(agent_id), True)]
    assert secrets_after_the_pass_that_opened["doorway_answer_key"] == machine_key
    # The field is one more member of the encrypted part: the payload format is the one host access needs.
    assert secrets_after_the_pass_that_opened["payload_format"] == SUPPORTED_PAYLOAD_FORMAT
    assert _server_revision(cli, agent_id) == revision_once_named


def test_a_pass_that_tells_a_machines_doorway_nothing_leaves_the_key_another_desktop_named(tmp_path: Path) -> None:
    """Two desktops: the machine's doorway made another key, and the other desktop heard it and named it. This
    one, which heard the earlier key and has asserted the host since, must not write that one back."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    device = _make_shared_cloud_workspace_device(tmp_path, cli)
    paths, agent_id = device.paths, device.agent_id
    device.operator.machine_answer_key = generate_test_ssh_public_key_line()
    device.scheduler.run_one_pass()
    key_named_by_the_other_desktop = generate_test_ssh_public_key_line()
    _rewrite_server_secrets(
        paths,
        cli,
        agent_id,
        {**_server_secrets(paths, cli, agent_id), "doorway_answer_key": key_named_by_the_other_desktop},
    )
    revision_named_by_the_other_desktop = _server_revision(cli, agent_id)

    device.scheduler.run_one_pass()
    device.scheduler.run_one_pass()

    assert device.operator.web_access_calls == [(str(agent_id), True)]
    assert _server_secrets(paths, cli, agent_id)["doorway_answer_key"] == key_named_by_the_other_desktop
    assert _server_revision(cli, agent_id) == revision_named_by_the_other_desktop


def test_a_reported_key_that_could_not_be_written_is_asked_of_the_doorway_again_and_not_remembered(
    tmp_path: Path,
) -> None:
    """The connector is away when the key is to be written. The next pass opens the listener again, and writes
    the key the doorway reports then, which is another by now."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    device = _make_shared_cloud_workspace_device(tmp_path, cli)
    paths, agent_id = device.paths, device.agent_id
    record_in_the_store = device.operator.record_machine_answer_key
    assert record_in_the_store is not None

    def record_with_the_connector_away(recorded_agent_id: str, answer_key: str) -> bool:
        cli.is_sync_offline = True
        try:
            return record_in_the_store(recorded_agent_id, answer_key)
        finally:
            cli.is_sync_offline = False

    device.operator.record_machine_answer_key = record_with_the_connector_away
    device.operator.machine_answer_key = generate_test_ssh_public_key_line()
    device.scheduler.run_one_pass()
    secrets_while_the_write_failed = _server_secrets(paths, cli, agent_id)
    (row_while_the_write_failed,) = device.store.list_records(_USER_ID)
    key_reported_to_the_second_open = generate_test_ssh_public_key_line()
    device.operator.machine_answer_key = key_reported_to_the_second_open
    device.operator.record_machine_answer_key = record_in_the_store

    device.scheduler.run_one_pass()
    device.scheduler.run_one_pass()

    assert "doorway_answer_key" not in secrets_while_the_write_failed
    # Nothing is owed to a later write: what is written later is what the doorway reports later.
    assert row_while_the_write_failed.pending_secrets_actions == ()
    assert device.operator.web_access_calls == [(str(agent_id), True)] * 2
    assert _server_secrets(paths, cli, agent_id)["doorway_answer_key"] == key_reported_to_the_second_open


def test_a_locked_device_opens_the_listener_once_and_writes_no_reported_key(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, _ = _provision_cloud_workspace_on_device_a(tmp_path, cli)
    paths_b, store_b, session_b, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    device = _wire_shared_cloud_workspace_device(tmp_path, cli, paths_b, store_b, session_b, agent_id, host_id)
    device.operator.machine_answer_key = generate_test_ssh_public_key_line()
    revision_before_any_pass = _server_revision(cli, agent_id)

    device.scheduler.run_one_pass()
    device.scheduler.run_one_pass()

    assert device.operator.web_access_calls == [(str(agent_id), True)]
    assert _server_revision(cli, agent_id) == revision_before_any_pass


def test_a_reported_key_is_still_to_be_written_when_the_accounts_key_file_cannot_be_read(tmp_path: Path) -> None:
    """A key file that cannot be read fails neither the publish nor the pass whose open reported the key."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths, store, session, profile = make_profiled_device_for_test(tmp_path, "laptop", cli)
    agent_id, _, _, _ = _provision_cloud_workspace(paths, session, profile, cli)
    revision_before = _server_revision(cli, agent_id)
    dek_file_path(paths, _USER_ID).write_bytes(b"truncated")

    is_written = store.set_reported_doorway_answer_key(str(agent_id), _EMAIL, generate_test_ssh_public_key_line())

    assert is_written is False
    assert _server_revision(cli, agent_id) == revision_before


def test_the_record_of_a_local_workspace_names_this_computers_doorway_key_once_it_has_web_access(
    tmp_path: Path,
) -> None:
    """A workspace this computer hosts with no machine of its own is served by this computer's doorway."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths, store, session, _, profile = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    agent_id, host_id = AgentId.generate(), HostId.generate()
    docker_paths = host_access_paths(profile, "docker", host_id)
    assert docker_paths is not None
    docker_paths.per_host_dir.mkdir(parents=True)
    (docker_paths.per_host_dir / "docker_ssh_key").write_text(generate_test_ssh_private_key())
    doorway_key_by_shared_agent_id: dict[str, str] = {}
    store.local_doorway_answer_key_for = doorway_key_by_shared_agent_id.get
    resolver = _resolver_with_workspace_on("docker", agent_id, host_id, "docker-ws")
    session.associate_workspace(_USER_ID, str(agent_id), resolver)

    store.reconcile({_USER_ID: _EMAIL}, resolver)
    secrets_without_web_access = _server_secrets(paths, cli, agent_id)
    first_key = f"ssh-ed25519 AAAADOORWAYKEY{uuid4().hex}"
    doorway_key_by_shared_agent_id[str(agent_id)] = first_key
    store.reconcile({_USER_ID: _EMAIL}, resolver)
    key_with_web_access = _server_secrets(paths, cli, agent_id)["doorway_answer_key"]
    revision_with_web_access = _server_revision(cli, agent_id)
    store.reconcile({_USER_ID: _EMAIL}, resolver)
    revision_after_a_quiet_pass = _server_revision(cli, agent_id)
    # The doorway lost its key file and made another.
    second_key = f"ssh-ed25519 AAAADOORWAYKEY{uuid4().hex}"
    doorway_key_by_shared_agent_id[str(agent_id)] = second_key
    store.reconcile({_USER_ID: _EMAIL}, resolver)
    key_after_the_doorway_made_another = _server_secrets(paths, cli, agent_id)["doorway_answer_key"]
    # Unpublished: nothing takes the key out of the record, which no client reads for a workspace off the web.
    del doorway_key_by_shared_agent_id[str(agent_id)]
    store.reconcile({_USER_ID: _EMAIL}, resolver)

    assert "doorway_answer_key" not in secrets_without_web_access
    assert key_with_web_access == first_key
    assert revision_after_a_quiet_pass == revision_with_web_access
    assert key_after_the_doorway_made_another == second_key
    assert _server_secrets(paths, cli, agent_id)["doorway_answer_key"] == second_key


@pytest.mark.parametrize("is_key_reported_by_a_machine", [False, True], ids=["this-computers", "a-machines"])
def test_a_workspace_given_web_access_has_its_record_told_the_doorways_key_at_once(
    tmp_path: Path, is_key_reported_by_a_machine: bool
) -> None:
    """A publish tells the record without waiting for a sync pass, whichever doorway serves the workspace."""
    provider_kind = "vultr" if is_key_reported_by_a_machine else "lima"
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths, store, session, _, _profile = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    agent_id, host_id = AgentId.generate(), HostId.generate()
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=s3:local-ws\n")
    session.associate_workspace(
        _USER_ID, str(agent_id), _resolver_with_workspace_on(provider_kind, agent_id, host_id, "ws")
    )
    doorway_key = f"ssh-ed25519 AAAADOORWAYKEY{uuid4().hex}"
    revision_before = _server_revision(cli, agent_id)

    if is_key_reported_by_a_machine:
        assert session.set_reported_doorway_answer_key_in_record(str(agent_id), doorway_key) is True
        assert session.set_reported_doorway_answer_key_in_record(str(agent_id), doorway_key) is True
    else:
        store.local_doorway_answer_key_for = lambda _agent_id: doorway_key
        session.set_local_doorway_answer_key_in_record(str(agent_id))
        session.set_local_doorway_answer_key_in_record(str(agent_id))

    assert _server_secrets(paths, cli, agent_id) == {
        "payload_format": 1,
        "restic_env": "RESTIC_REPOSITORY=s3:local-ws\n",
        "doorway_answer_key": doorway_key,
    }
    # The second telling found the record naming the key already, and wrote nothing.
    assert _server_revision(cli, agent_id) == revision_before + 1
    (row,) = store.list_records(_USER_ID)
    assert (row.is_dirty, row.pending_secrets_actions) == (False, ())


def test_a_workspace_created_with_web_access_has_its_key_named_by_the_first_pass_after_it_is_known(
    tmp_path: Path,
) -> None:
    """A create seeds a workspace's record, and publishes it, before discovery has placed it on a provider, which
    is before this device can tell which doorway serves it. The first pass after that names the key."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    paths, store, session, _, _profile = make_profiled_device_with_connections_for_test(tmp_path, "laptop", cli)
    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    agent_id, host_id = AgentId.generate(), HostId.generate()
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=s3:local-ws\n")
    doorway_key_by_placed_agent_id: dict[str, str] = {}
    store.local_doorway_answer_key_for = doorway_key_by_placed_agent_id.get
    session.associate_created_workspace(
        _USER_ID, str(agent_id), str(host_id), "docker-ws", color=None, is_cloud_row=False
    )
    session.set_local_doorway_answer_key_in_record(str(agent_id))
    secrets_before_discovery = _server_secrets(paths, cli, agent_id)
    doorway_key = f"ssh-ed25519 AAAADOORWAYKEY{uuid4().hex}"
    doorway_key_by_placed_agent_id[str(agent_id)] = doorway_key

    store.reconcile({_USER_ID: _EMAIL}, _resolver_with_workspace_on("docker", agent_id, host_id, "docker-ws"))

    assert "doorway_answer_key" not in secrets_before_discovery
    assert _server_secrets(paths, cli, agent_id)["doorway_answer_key"] == doorway_key


def test_a_write_by_a_client_from_before_the_answer_key_keeps_the_one_the_record_names(tmp_path: Path) -> None:
    """The web names the key when it creates a workspace. A desktop that knows no such field sets nothing in its place."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    agent_id, host_id, _, _ = _provision_cloud_workspace_on_device_a(tmp_path, cli)
    paths_b, store_b, _, _ = make_profiled_device_for_test(tmp_path, "desktop", cli)
    resolver_b = _cloud_resolver_with_workspace(agent_id, host_id, "cloud-ws")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)
    unlock_with_master_password(store_b, _USER_ID, _EMAIL, SecretStr(_PASSWORD))
    web_named_key = f"ssh-ed25519 AAAAWEBNAMEDKEY{uuid4().hex}"
    _rewrite_server_secrets(
        paths_b, cli, agent_id, {**_server_secrets(paths_b, cli, agent_id), "doorway_answer_key": web_named_key}
    )
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)

    # What a desktop of any build does to the encrypted part: set the backup credentials, and fill what it holds.
    write_canonical_env(paths_b, agent_id, "RESTIC_REPOSITORY=s3:from-the-desktop\n")
    store_b.set_backup_credentials(str(agent_id), _EMAIL)
    store_b.set_display_name(str(agent_id), _EMAIL, "renamed")
    store_b.reconcile({_USER_ID: _EMAIL}, resolver_b)

    secrets = _server_secrets(paths_b, cli, agent_id)
    assert secrets["restic_env"] == "RESTIC_REPOSITORY=s3:from-the-desktop\n"
    assert secrets["doorway_answer_key"] == web_named_key
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["display_name"] == "renamed"
