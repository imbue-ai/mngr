import json
from base64 import b64decode
from base64 import b64encode
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import encrypt_secrets
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_MASTER_PASSWORD
from imbue.minds.desktop_client.conftest import add_modal_connection_for_test
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_profiled_device_with_connections_for_test
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_sync_test_device
from imbue.minds.desktop_client.conftest import plant_cloud_workspace_record
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.connections.primitives import CONNECTION_DOCUMENT_KIND
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.data_types import MasterPasswordRemovalBlocker
from imbue.minds.desktop_client.data_types import MasterPasswordRemovalBlockerKind
from imbue.minds.desktop_client.data_types import MasterPasswordState
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import key_check_of_bundle
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import read_bundle_mirror
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_dek
from imbue.minds.desktop_client.master_password import MasterPasswordStatus
from imbue.minds.desktop_client.master_password import REKEY_REBUILD_LIMIT
from imbue.minds.desktop_client.master_password import change_master_password
from imbue.minds.desktop_client.master_password import confirm_master_password_removal
from imbue.minds.desktop_client.master_password import read_master_password_status
from imbue.minds.desktop_client.master_password import remove_master_password
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_DESTROYED
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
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
from imbue.minds.errors import WrongMasterPasswordError
from imbue.mngr.primitives import AgentId

_EMAIL = "alice@example.com"
_NEW_PASSWORD = SecretStr("a new master password")
_NOTES_SECRETS = {"payload_format": 1, "ssh_private_key": "the key of notes"}
_EMPTY_RESOLVER_JSON = json.dumps({"agents": []})


def _user_id() -> str:
    return uuid4().hex


def _make_device(tmp_path: Path, name: str, cli: FakeImbueCloudCli) -> WorkspaceRecordStore:
    record_store, _session_store = make_sync_test_device(tmp_path, name, cli)
    return record_store


def _plant_sealed_record(
    cli: FakeImbueCloudCli,
    agent_id: AgentId,
    key: bytes,
    provider_kind: str = "imbue_cloud_alice",
    state: str = "active",
) -> None:
    """Have the fake connector hold a record whose encrypted part is ``_NOTES_SECRETS`` under ``key``."""
    plant_cloud_workspace_record(
        cli,
        _EMAIL,
        agent_id,
        provider_kind=provider_kind,
        state=state,
        display_name=f"workspace on {provider_kind}",
        encrypted_secrets=encode_encrypted_secrets(key, json.dumps(_NOTES_SECRETS).encode("utf-8")),
    )


def _part_under(cli: FakeImbueCloudCli, agent_id: AgentId, key: bytes) -> dict[str, object]:
    blob = cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    return without_sealed_for(json.loads(decrypt_secrets(key, b64decode(blob))))


def test_setting_a_master_password_seals_what_the_account_holds_under_a_new_key_in_one_request(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    default_key = cli.default_key_of(_EMAIL)
    _plant_sealed_record(cli, agent_id, default_key)
    revision_before = int(str(cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"]))
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile({user_id: _EMAIL}, resolver)

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    # The connector stores a bundle that wraps a new key under the password, with that key's check value.
    stored_bundle = cli.sync_bundle_by_email[_EMAIL]
    new_key = unwrap_bundle_json(stored_bundle, _NEW_PASSWORD)
    assert new_key != default_key
    assert stored_bundle["key_epoch"] == 1
    assert key_check_of_bundle(stored_bundle) == compute_key_check(new_key)
    # The part is under the new key, at a raised revision, and this device holds that key and the bundle.
    assert _part_under(cli, agent_id, new_key) == _NOTES_SECRETS
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"] == revision_before + 1
    assert load_dek(store.paths, user_id) == new_key
    assert read_bundle_mirror(store.paths, user_id) == stored_bundle
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.SET)
    # The row this device keeps is the one the connector now holds.
    (row,) = store.list_records(user_id)
    assert row.revision == revision_before + 1
    payload = store.decrypt_record_secrets(user_id, row)
    assert payload is not None and payload.ssh_private_key == "the key of notes"


def test_setting_a_master_password_writes_the_parts_the_account_could_not_seal_before(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store, session_store = make_sync_test_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    cli.add_account(user_id=user_id, email=_EMAIL)
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    resolver = make_resolver_with_data(agents_json=make_agents_json(agent_id, host_name="on-this-computer"))
    write_canonical_env(store.paths, agent_id, env_text)
    session_store.associate_workspace(user_id, str(agent_id), resolver)
    store.reconcile({user_id: _EMAIL}, resolver)
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] is None

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    new_key = load_dek(store.paths, user_id)
    assert new_key is not None
    assert _part_under(cli, agent_id, new_key) == {"payload_format": 1, "restic_env": env_text}


@pytest.mark.parametrize("password", ["hunter2", "hunter\U0001f511", ""])
def test_a_new_master_password_of_fewer_than_eight_code_points_is_refused_before_anything_is_asked(
    tmp_path: Path, password: str
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    cli.is_sync_offline = True

    with pytest.raises(MasterPasswordTooShortError):
        set_master_password(store, resolver, user_id, _EMAIL, SecretStr(password))
    with pytest.raises(MasterPasswordTooShortError):
        change_master_password(store, user_id, _EMAIL, SecretStr(password))


def test_a_first_master_password_is_refused_for_an_account_that_has_one(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile_key_bundle(user_id, _EMAIL)
    # A master password is set on another device, which this one has yet to learn.
    protect_account_for_test(cli, _make_device(tmp_path, "desktop", cli).paths, user_id, _EMAIL)
    stored_bundle = dict(cli.sync_bundle_by_email[_EMAIL])

    with pytest.raises(MasterPasswordAlreadySetError):
        set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    assert cli.sync_bundle_by_email[_EMAIL] == stored_bundle
    # The refusal comes with the check of this device's key: it is locked, and asks for that password.
    assert read_master_password_status(store, user_id).state is MasterPasswordState.LOCKED


def test_two_devices_setting_a_first_master_password_at_once_leave_one_set_and_the_other_locked(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    other_device = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile_key_bundle(user_id, _EMAIL)

    def set_on_the_other_device(_account: str) -> None:
        cli.on_sealed_blobs_listed = None
        set_master_password(other_device, resolver, user_id, _EMAIL, SecretStr("the other device's password"))

    cli.on_sealed_blobs_listed = set_on_the_other_device

    with pytest.raises(MasterPasswordAlreadySetError):
        set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    other_key = load_dek(other_device.paths, user_id)
    assert other_key is not None
    assert unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], SecretStr("the other device's password")) == other_key
    assert read_master_password_status(store, user_id).state is MasterPasswordState.LOCKED
    unlock_with_master_password(store, user_id, _EMAIL, SecretStr("the other device's password"))
    assert load_dek(store.paths, user_id) == other_key


def test_a_rekey_is_built_again_when_a_record_changes_while_it_is_built(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    _plant_sealed_record(cli, agent_id, cli.default_key_of(_EMAIL))
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile_key_bundle(user_id, _EMAIL)
    listing_count = 0

    def another_client_writes_the_record_once(_account: str) -> None:
        nonlocal listing_count
        listing_count += 1
        if listing_count == 1:
            record = cli.sync_records_by_email[_EMAIL][str(agent_id)]
            record["revision"] = int(str(record["revision"])) + 1

    cli.on_sealed_blobs_listed = another_client_writes_the_record_once

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    assert listing_count == 2
    new_key = load_dek(store.paths, user_id)
    assert new_key is not None and _part_under(cli, agent_id, new_key) == _NOTES_SECRETS


def test_a_rekey_gives_up_when_the_accounts_records_keep_changing_and_changes_nothing(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    default_key = cli.default_key_of(_EMAIL)
    _plant_sealed_record(cli, agent_id, default_key)
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile_key_bundle(user_id, _EMAIL)
    listing_count = 0

    def another_client_writes_the_record(_account: str) -> None:
        nonlocal listing_count
        listing_count += 1
        record = cli.sync_records_by_email[_EMAIL][str(agent_id)]
        record["revision"] = int(str(record["revision"])) + 1

    cli.on_sealed_blobs_listed = another_client_writes_the_record

    with pytest.raises(SealedBlobsKeptChangingError):
        set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    assert listing_count == REKEY_REBUILD_LIMIT + 1
    assert cli.sync_bundle_by_email == {}
    assert _part_under(cli, agent_id, default_key) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == default_key
    assert read_master_password_status(store, user_id).state is MasterPasswordState.NOT_SET


def test_a_master_password_cannot_be_set_while_the_default_key_is_unavailable(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    cli.is_default_key_unavailable = True

    with pytest.raises(DefaultKeyUnavailableError):
        set_master_password(store, resolver, _user_id(), _EMAIL, _NEW_PASSWORD)

    assert cli.sync_bundle_by_email == {}


def test_changing_a_master_password_wraps_the_same_key_and_asks_no_other_device_for_it(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    other_device = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    protect_account_for_test(cli, other_device.paths, user_id, _EMAIL)
    agent_id = AgentId.generate()
    _plant_sealed_record(cli, agent_id, dek, provider_kind="docker")
    bundle_before = dict(cli.sync_bundle_by_email[_EMAIL])
    record_before = dict(cli.sync_records_by_email[_EMAIL][str(agent_id)])

    change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    stored_bundle = cli.sync_bundle_by_email[_EMAIL]
    assert unwrap_bundle_json(stored_bundle, _NEW_PASSWORD) == dek
    assert stored_bundle["key_check"] == bundle_before["key_check"]
    assert stored_bundle["key_epoch"] == bundle_before["key_epoch"]
    assert stored_bundle["wrapped_dek"] != bundle_before["wrapped_dek"]
    with pytest.raises(WrongMasterPasswordError):
        unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))
    # No blob changed, and this device keeps its key beside the new bundle.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)] == record_before
    assert load_dek(store.paths, user_id) == dek
    assert read_bundle_mirror(store.paths, user_id) == stored_bundle
    # The other device finds its key still the account's at its next check, and is asked for nothing.
    other_device.reconcile_key_bundle(user_id, _EMAIL)
    assert load_dek(other_device.paths, user_id) == dek
    assert read_bundle_mirror(other_device.paths, user_id) == stored_bundle
    assert read_master_password_status(other_device, user_id).state is MasterPasswordState.SET


def test_a_change_carries_the_stored_key_epoch_forward(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = generate_dek()
    cli.sync_bundle_by_email[_EMAIL] = wrap_dek_to_bundle_json(dek, SecretStr(TEST_MASTER_PASSWORD), key_epoch=4)
    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    assert cli.sync_bundle_by_email[_EMAIL]["key_epoch"] == 4


def test_a_change_is_refused_for_a_locked_account_and_for_one_with_no_master_password(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()

    with pytest.raises(MasterPasswordNotSetError):
        change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    bundle_before = dict(cli.sync_bundle_by_email[_EMAIL])
    delete_dek(store.paths, user_id)

    with pytest.raises(AccountKeyLockedError):
        change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    assert cli.sync_bundle_by_email[_EMAIL] == bundle_before


def test_a_change_from_a_device_whose_key_is_no_longer_the_accounts_is_refused_and_locks_the_device(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    set_anew = wrap_dek_to_bundle_json(generate_dek(), SecretStr("set anew elsewhere"), key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = dict(set_anew)

    with pytest.raises(AccountKeyNotCurrentError):
        change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    assert cli.sync_bundle_by_email[_EMAIL] == set_anew
    assert read_master_password_status(store, user_id).state is MasterPasswordState.LOCKED


def test_removing_a_master_password_seals_every_part_under_the_default_key_and_drops_the_bundle(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    active_agent_id = AgentId.generate()
    destroyed_agent_id = AgentId.generate()
    _plant_sealed_record(cli, active_agent_id, dek)
    _plant_sealed_record(cli, destroyed_agent_id, dek, state=RECORD_STATE_DESTROYED)
    store.pull(user_id, _EMAIL)
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.SET)

    remove_master_password(store, user_id, _EMAIL)

    default_key = cli.default_key_of(_EMAIL)
    assert cli.sync_bundle_by_email == {}
    assert _part_under(cli, active_agent_id, default_key) == _NOTES_SECRETS
    assert _part_under(cli, destroyed_agent_id, default_key) == _NOTES_SECRETS
    assert cli.sync_records_by_email[_EMAIL][str(destroyed_agent_id)]["state"] == RECORD_STATE_DESTROYED
    assert load_dek(store.paths, user_id) == default_key
    assert read_bundle_mirror(store.paths, user_id) is None
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.NOT_SET)
    # The rows this device keeps are the ones the connector now holds, which its key opens.
    (active_row,) = [row for row in store.list_records(user_id) if row.agent_id == str(active_agent_id)]
    payload = store.decrypt_record_secrets(user_id, active_row)
    assert payload is not None and payload.ssh_private_key == "the key of notes"


def test_a_master_password_is_not_removed_while_the_account_holds_what_only_it_may_protect(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    paths, store, _session_store, connection_store, _profile_dir = make_profiled_device_with_connections_for_test(
        tmp_path, "laptop", cli
    )
    user_id = _user_id()
    dek = protect_account_for_test(cli, paths, user_id, _EMAIL)
    cloud_agent_id = AgentId.generate()
    docker_agent_id = AgentId.generate()
    destroyed_agent_id = AgentId.generate()
    _plant_sealed_record(cli, cloud_agent_id, dek)
    _plant_sealed_record(cli, docker_agent_id, dek, provider_kind="docker")
    _plant_sealed_record(cli, destroyed_agent_id, dek, provider_kind="lima", state=RECORD_STATE_DESTROYED)
    connection_id = add_modal_connection_for_test(connection_store, user_id, "team modal")
    connection_store.push_connection(user_id, _EMAIL, str(connection_id))
    store.pull(user_id, _EMAIL)
    bundle_before = dict(cli.sync_bundle_by_email[_EMAIL])
    records_before = {agent_id: dict(record) for agent_id, record in cli.sync_records_by_email[_EMAIL].items()}
    expected_blockers = (
        MasterPasswordRemovalBlocker(
            kind=MasterPasswordRemovalBlockerKind.CONNECTION, id=str(connection_id), name="team modal"
        ),
        *sorted(
            (
                MasterPasswordRemovalBlocker(
                    kind=MasterPasswordRemovalBlockerKind.WORKSPACE,
                    id=str(docker_agent_id),
                    name="workspace on docker",
                ),
                MasterPasswordRemovalBlocker(
                    kind=MasterPasswordRemovalBlockerKind.WORKSPACE,
                    id=str(destroyed_agent_id),
                    name="workspace on lima",
                    is_destroyed=True,
                ),
            ),
            key=lambda blocker: blocker.id,
        ),
    )

    # The account's page lists what stands in the way before the removal is asked for.
    status = read_master_password_status(store, user_id)
    assert status.state is MasterPasswordState.SET
    assert sorted(status.removal_blockers, key=lambda blocker: (blocker.kind, blocker.id)) == sorted(
        expected_blockers, key=lambda blocker: (blocker.kind, blocker.id)
    )

    with pytest.raises(MasterPasswordRemovalBlockedError) as refused:
        remove_master_password(store, user_id, _EMAIL)

    assert sorted(refused.value.workspace_ids) == sorted([str(docker_agent_id), str(destroyed_agent_id)])
    assert refused.value.document_keys == ((CONNECTION_DOCUMENT_KIND, str(connection_id)),)
    assert cli.sync_bundle_by_email[_EMAIL] == bundle_before
    assert cli.sync_records_by_email[_EMAIL] == records_before
    assert load_dek(paths, user_id) == dek


class _RekeyRecordingCli(FakeImbueCloudCli):
    """A fake connector that keeps every rekey as it was sent, refused or not."""

    rekey_requests: list[dict[str, Any]] = Field(default_factory=list, description="Each rekey request, in order")

    def sync_rekey(self, account: str, rekey_request: Mapping[str, Any]) -> None:
        self.rekey_requests.append(dict(rekey_request))
        super().sync_rekey(account, rekey_request)


def _key_check_text(key: bytes) -> str:
    return b64encode(compute_key_check(key)).decode("ascii")


def test_a_rekey_names_the_key_its_blobs_are_sealed_under(tmp_path: Path) -> None:
    cli = _RekeyRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    _plant_sealed_record(cli, AgentId.generate(), cli.default_key_of(_EMAIL))
    store.reconcile({user_id: _EMAIL}, resolver)

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)
    remove_master_password(store, user_id, _EMAIL)

    set_request, removal_request = cli.rekey_requests
    # A set names the key its bundle wraps, by the value the bundle carries.
    assert set_request["sealing_key_check"] == set_request["bundle"]["key_check"]
    assert set_request["sealing_key_check"] != _key_check_text(cli.default_key_of(_EMAIL))
    # A removal names the default key it sealed under.
    assert removal_request["bundle"] is None
    assert removal_request["sealing_key_check"] == _key_check_text(cli.default_key_of(_EMAIL))


def test_a_set_opens_the_parts_with_the_default_key_the_connector_answers_then_and_not_one_fetched_earlier(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    _plant_sealed_record(cli, agent_id, cli.default_key_of(_EMAIL))
    store.reconcile({user_id: _EMAIL}, resolver)
    key_before_the_rotation = cli.default_key_of(_EMAIL)
    assert load_dek(store.paths, user_id) == key_before_the_rotation
    # The connector's secret is replaced and its sweep run while this device runs, and before its next pass.
    cli.rotate_default_key_secret()
    cli.sweep_default_key_rotation(_EMAIL)
    assert _part_under(cli, agent_id, cli.default_key_of(_EMAIL)) == _NOTES_SECRETS

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    # The part is under the new key, and not left under the default key for want of a key that opens it.
    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    assert _part_under(cli, agent_id, new_key) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == new_key
    (row,) = store.list_records(user_id)
    payload = store.decrypt_record_secrets(user_id, row)
    assert payload is not None and payload.ssh_private_key == "the key of notes"


def test_a_set_built_again_after_a_rotation_swept_the_parts_opens_them_with_the_default_key_fetched_again(
    tmp_path: Path,
) -> None:
    cli = _RekeyRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_ids = (AgentId.generate(), AgentId.generate())
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    for agent_id in agent_ids:
        _plant_sealed_record(cli, agent_id, cli.default_key_of(_EMAIL))
    store.reconcile({user_id: _EMAIL}, resolver)

    def rotate_the_secret_and_sweep_once(_account: str) -> None:
        cli.on_sealed_blobs_listed = None
        cli.rotate_default_key_secret()
        cli.sweep_default_key_rotation(_EMAIL)

    # The secret is replaced and its sweep run between the set's first listing and its request, which the
    # raised revisions have refused.
    cli.on_sealed_blobs_listed = rotate_the_secret_and_sweep_once

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    # Every part is under the new key, and none is left under a default key for want of a key that opens it.
    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    for agent_id in agent_ids:
        assert _part_under(cli, agent_id, new_key) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == new_key
    rows = store.list_records(user_id)
    assert len(rows) == len(agent_ids)
    for row in rows:
        payload = store.decrypt_record_secrets(user_id, row)
        assert payload is not None and payload.ssh_private_key == "the key of notes"
    assert len(cli.rekey_requests) == 2


def test_a_removal_seals_under_the_default_key_the_connector_answers_then_and_not_one_fetched_earlier(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    agent_id = AgentId.generate()
    _plant_sealed_record(cli, agent_id, dek)
    # This run of the app has fetched the default key, which the connector's secret is then rotated away from.
    assert store.default_key_of_account(user_id, _EMAIL) == cli.default_key_of(_EMAIL)
    cli.rotate_default_key_secret()
    key_after_the_rotation = cli.default_key_of(_EMAIL)

    remove_master_password(store, user_id, _EMAIL)

    assert cli.sync_bundle_by_email == {}
    assert _part_under(cli, agent_id, key_after_the_rotation) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == key_after_the_rotation
    assert store.default_key_of_account(user_id, _EMAIL) == key_after_the_rotation


def test_a_removal_refused_for_a_default_key_that_was_just_replaced_is_built_again_under_the_key_fetched_again(
    tmp_path: Path,
) -> None:
    cli = _RekeyRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    agent_id = AgentId.generate()
    _plant_sealed_record(cli, agent_id, dek)
    key_before_the_rotation = cli.default_key_of(_EMAIL)

    def rotate_the_secret_once(_account: str) -> None:
        cli.on_sealed_blobs_listed = None
        cli.rotate_default_key_secret()

    # The secret is replaced between the removal's read of the default key and its request.
    cli.on_sealed_blobs_listed = rotate_the_secret_once

    remove_master_password(store, user_id, _EMAIL)

    key_after_the_rotation = cli.default_key_of(_EMAIL)
    refused_request, accepted_request = cli.rekey_requests
    assert refused_request["sealing_key_check"] == _key_check_text(key_before_the_rotation)
    assert accepted_request["sealing_key_check"] == _key_check_text(key_after_the_rotation)
    assert cli.sync_bundle_by_email == {}
    assert _part_under(cli, agent_id, key_after_the_rotation) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == key_after_the_rotation
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.NOT_SET)


def test_a_removal_whose_default_key_is_never_the_current_one_gives_up_and_changes_nothing(tmp_path: Path) -> None:
    cli = _RekeyRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    agent_id = AgentId.generate()
    _plant_sealed_record(cli, agent_id, dek)
    bundle_before = dict(cli.sync_bundle_by_email[_EMAIL])

    def rotate_the_secret_and_move_the_record(_account: str) -> None:
        cli.rotate_default_key_secret()
        record = cli.sync_records_by_email[_EMAIL][str(agent_id)]
        record["revision"] = int(str(record["revision"])) + 1

    # Each request is built for a default key and a listing the account has left by the time it arrives. The
    # connector judges the key before the listing, so the key is what the removal is told of.
    cli.on_sealed_blobs_listed = rotate_the_secret_and_move_the_record

    with pytest.raises(AccountKeyNotCurrentError):
        remove_master_password(store, user_id, _EMAIL)

    assert len(cli.rekey_requests) == REKEY_REBUILD_LIMIT + 1
    assert cli.sync_bundle_by_email[_EMAIL] == bundle_before
    assert _part_under(cli, agent_id, dek) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == dek
    assert read_bundle_mirror(store.paths, user_id) == bundle_before
    assert read_master_password_status(store, user_id).state is MasterPasswordState.SET


def test_a_master_password_is_not_removed_while_an_imbue_cloud_workspace_holds_keys_of_the_users_own_storage(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    imbue_cloud_env = (
        f"RESTIC_REPOSITORY=rest:https://backups.example/{'0123456789abcdef' * 2}/agent-{'7' * 32}/\n"
        "RESTIC_PASSWORD=basement\n"
    )
    own_storage_env = "RESTIC_REPOSITORY=s3:https://s3.example/alice-backups\nRESTIC_PASSWORD=cellar\n"
    secrets_by_agent_id = {
        AgentId.generate(): {"payload_format": 1, "restic_env": imbue_cloud_env},
        AgentId.generate(): {"payload_format": 1, "restic_env": own_storage_env},
        AgentId.generate(): {
            "payload_format": 1,
            "restic_env": imbue_cloud_env,
            "restic_env_archived": {"s3:https://s3.example/alice-backups": own_storage_env},
        },
    }
    for agent_id, secrets in secrets_by_agent_id.items():
        plant_cloud_workspace_record(
            cli,
            _EMAIL,
            agent_id,
            provider_kind="imbue_cloud_alice",
            display_name=f"workspace {agent_id}",
            encrypted_secrets=encode_encrypted_secrets(dek, json.dumps(secrets).encode("utf-8")),
        )
    store.pull(user_id, _EMAIL)
    _on_imbue_cloud_storage, on_own_storage, moved_from_own_storage = (
        str(agent_id) for agent_id in secrets_by_agent_id
    )
    bundle_before = dict(cli.sync_bundle_by_email[_EMAIL])

    status = read_master_password_status(store, user_id)
    assert sorted(blocker.id for blocker in status.removal_blockers) == sorted(
        [on_own_storage, moved_from_own_storage]
    )

    with pytest.raises(MasterPasswordRemovalBlockedError) as refused:
        remove_master_password(store, user_id, _EMAIL)

    assert sorted(refused.value.workspace_ids) == sorted([on_own_storage, moved_from_own_storage])
    assert refused.value.document_keys == ()
    assert cli.sync_bundle_by_email[_EMAIL] == bundle_before
    assert load_dek(store.paths, user_id) == dek


def test_a_removal_is_refused_for_a_locked_account_and_for_one_with_no_master_password(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()

    with pytest.raises(MasterPasswordNotSetError):
        remove_master_password(store, user_id, _EMAIL)

    protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    delete_dek(store.paths, user_id)

    with pytest.raises(AccountKeyLockedError):
        remove_master_password(store, user_id, _EMAIL)

    assert _EMAIL in cli.sync_bundle_by_email


def test_unlocking_holds_the_key_of_the_stored_bundle_and_a_wrong_password_holds_nothing(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, _make_device(tmp_path, "laptop", cli).paths, user_id, _EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.LOCKED)

    with pytest.raises(WrongMasterPasswordError):
        unlock_with_master_password(store, user_id, _EMAIL, SecretStr("not the password"))
    assert load_dek(store.paths, user_id) is None

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    assert load_dek(store.paths, user_id) == dek
    assert read_master_password_status(store, user_id).state is MasterPasswordState.SET


def test_unlocking_writes_the_key_over_a_key_file_that_holds_none(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, _make_device(tmp_path, "laptop", cli).paths, user_id, _EMAIL)
    write_dek(store.paths, user_id, dek)
    dek_file_path(store.paths, user_id).write_bytes(b"truncated")

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    assert load_dek(store.paths, user_id) == dek


def test_a_password_changed_since_the_mirror_was_written_unlocks_at_the_first_attempt(tmp_path: Path) -> None:
    """The unlock reads the bundle the connector stores, not the one this device mirrored before the change."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = protect_account_for_test(cli, _make_device(tmp_path, "laptop", cli).paths, user_id, _EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    changed_bundle = wrap_dek_to_bundle_json(dek, _NEW_PASSWORD, key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = dict(changed_bundle)

    unlock_with_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)

    assert load_dek(store.paths, user_id) == dek
    assert read_bundle_mirror(store.paths, user_id) == changed_bundle


def test_an_unlock_adds_the_check_value_a_stored_bundle_lacks(tmp_path: Path) -> None:
    """A released desktop stored the bundle. The device that has just unwrapped it knows which key it wraps."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, SecretStr(TEST_MASTER_PASSWORD), key_epoch=1)
    without_check = {name: value for name, value in bundle.items() if name != "key_check"}
    cli.sync_bundle_by_email[_EMAIL] = dict(without_check)

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    assert cli.sync_bundle_by_email[_EMAIL] == bundle
    assert read_bundle_mirror(store.paths, user_id) == bundle
    assert load_dek(store.paths, user_id) == dek


class _CliWhoseBundleChangesAfterItIsRead(FakeImbueCloudCli):
    """A fake connector whose stored bundle another device replaces right after it answers a read of it."""

    bundle_stored_after_the_read: dict[str, object] | None = Field(
        default=None, description="What the next bundle read leaves stored, once"
    )

    def sync_bundle_pull(self, account: str) -> dict[str, object] | None:
        answered = super().sync_bundle_pull(account)
        if self.bundle_stored_after_the_read is not None:
            self.sync_bundle_by_email[account] = self.bundle_stored_after_the_read
            self.bundle_stored_after_the_read = None
        return answered


def test_an_unlock_stands_when_the_check_value_cannot_be_added(tmp_path: Path) -> None:
    """The stored bundle is replaced between this device's read of it and its push of the same bundle with a
    check value: the push is conditional, so it changes nothing, and the device's next check judges its key."""
    cli = _CliWhoseBundleChangesAfterItIsRead(connector_url=FAKE_CONNECTOR_URL)
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, SecretStr(TEST_MASTER_PASSWORD), key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = {name: value for name, value in bundle.items() if name != "key_check"}
    changed_meanwhile = wrap_dek_to_bundle_json(dek, _NEW_PASSWORD, key_epoch=1)
    cli.bundle_stored_after_the_read = dict(changed_meanwhile)

    unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    assert cli.sync_bundle_by_email[_EMAIL] == changed_meanwhile
    assert load_dek(store.paths, user_id) == dek


def test_an_unlock_says_a_damaged_bundle_from_a_wrong_password_and_an_account_with_none(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()

    with pytest.raises(MasterPasswordNotSetError):
        unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    # The refusal came with the check of this device's key, which holds the default key of such an account.
    assert load_dek(store.paths, user_id) == cli.default_key_of(_EMAIL)
    bundle = wrap_dek_to_bundle_json(generate_dek(), SecretStr(TEST_MASTER_PASSWORD), key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = {**bundle, "kdf_time_cost": "3"}

    with pytest.raises(DamagedKeyBundleError):
        unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))

    assert load_dek(store.paths, user_id) == cli.default_key_of(_EMAIL)
    assert read_bundle_mirror(store.paths, user_id) is None


def test_an_operation_that_cannot_reach_the_connector_is_a_request_that_failed(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    dek = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    mirror_before = read_bundle_mirror(store.paths, user_id)
    cli.is_sync_offline = True

    with pytest.raises(MasterPasswordRequestFailedError):
        set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)
    with pytest.raises(MasterPasswordRequestFailedError):
        change_master_password(store, user_id, _EMAIL, _NEW_PASSWORD)
    with pytest.raises(MasterPasswordRequestFailedError):
        remove_master_password(store, user_id, _EMAIL)
    with pytest.raises(MasterPasswordRequestFailedError):
        unlock_with_master_password(store, user_id, _EMAIL, SecretStr(TEST_MASTER_PASSWORD))
    with pytest.raises(MasterPasswordRequestFailedError):
        confirm_master_password_removal(store, user_id, _EMAIL)

    assert load_dek(store.paths, user_id) == dek
    assert read_bundle_mirror(store.paths, user_id) == mirror_before


def test_a_removal_the_connector_answers_is_followed_only_once_the_accounts_owner_confirms_it(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    key_before = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    cli.reset_master_password_as_support(_EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)

    assert read_master_password_status(store, user_id) == MasterPasswordStatus(
        state=MasterPasswordState.REMOVED_ELSEWHERE
    )
    assert load_dek(store.paths, user_id) == key_before

    confirm_master_password_removal(store, user_id, _EMAIL)

    assert read_bundle_mirror(store.paths, user_id) is None
    assert load_dek(store.paths, user_id) == cli.default_key_of(_EMAIL)
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.NOT_SET)


def test_confirming_a_removal_changes_nothing_while_the_default_key_is_unavailable(tmp_path: Path) -> None:
    """The kept key is this device's only copy of it, and is not dropped for a default key that cannot be held."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    key_before = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    mirror_before = read_bundle_mirror(store.paths, user_id)
    cli.reset_master_password_as_support(_EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    cli.is_default_key_unavailable = True

    with pytest.raises(DefaultKeyUnavailableError):
        confirm_master_password_removal(store, user_id, _EMAIL)

    assert load_dek(store.paths, user_id) == key_before
    assert read_bundle_mirror(store.paths, user_id) == mirror_before
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(
        state=MasterPasswordState.REMOVED_ELSEWHERE
    )


def test_confirming_a_removal_follows_a_bundle_the_connector_stores_after_all(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    key_before = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    stored_bundle = cli.sync_bundle_by_email.pop(_EMAIL)
    store.reconcile_key_bundle(user_id, _EMAIL)
    cli.sync_bundle_by_email[_EMAIL] = stored_bundle

    confirm_master_password_removal(store, user_id, _EMAIL)

    assert load_dek(store.paths, user_id) == key_before
    assert read_master_password_status(store, user_id) == MasterPasswordStatus(state=MasterPasswordState.SET)
    assert cli.default_key_fetch_count == 0


@pytest.mark.parametrize("is_key_checked_since_the_bundle_went", [True, False])
def test_setting_a_master_password_again_keeps_what_the_one_the_connector_no_longer_stores_protected(
    tmp_path: Path, is_key_checked_since_the_bundle_went: bool
) -> None:
    """The connector answers no bundle and still holds what the account sealed under the password before.

    The set reads that itself, so it keeps what the kept key opens whether or
    not a check of the key has found the bundle gone in this run of the app.
    """
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    garden_id = AgentId.generate()
    notes_id = AgentId.generate()
    key_before = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    _plant_sealed_record(cli, garden_id, key_before, provider_kind="docker")
    _plant_sealed_record(cli, notes_id, cli.default_key_of(_EMAIL))
    del cli.sync_bundle_by_email[_EMAIL]
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    if is_key_checked_since_the_bundle_went:
        store.reconcile({user_id: _EMAIL}, resolver)
    assert store.is_master_password_removal_unconfirmed(user_id) is is_key_checked_since_the_bundle_went

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    assert _part_under(cli, garden_id, new_key) == _NOTES_SECRETS
    assert _part_under(cli, notes_id, new_key) == _NOTES_SECRETS
    assert load_dek(store.paths, user_id) == new_key
    assert read_master_password_status(store, user_id).state is MasterPasswordState.SET


def _plant_sealed_connection(cli: FakeImbueCloudCli, connection_id: ConnectionId, key: bytes) -> str:
    """Have the fake connector hold a cloud connection whose payload is sealed under ``key``, and answer that payload."""
    credentials = {"payload_format": 1, "token_id": "ak", "token_secret": "as"}
    payload = b64encode(encrypt_secrets(key, json.dumps(credentials).encode("utf-8"))).decode("ascii")
    cli.seed_connection_document(
        _EMAIL,
        str(connection_id),
        {"backend": "modal", "alias": "team modal", "connection_format": 1},
        encrypted_payload=payload,
    )
    return payload


def test_setting_a_master_password_leaves_as_stored_what_no_client_seals_under_the_default_key(tmp_path: Path) -> None:
    """The connector derives the default key, so it could store a blob of its own making under it.

    A set that sealed such a blob under the new key would have every device
    take it for what the master password protects.
    """
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    default_key = cli.default_key_of(_EMAIL)
    cloud_id = AgentId.generate()
    docker_id = AgentId.generate()
    relabelled_id = AgentId.generate()
    connection_id = ConnectionId.generate()
    _plant_sealed_record(cli, cloud_id, default_key)
    _plant_sealed_record(cli, docker_id, default_key, provider_kind="docker")
    # The record's own field names Imbue Cloud, and the part says it was sealed for a workspace on Docker.
    plant_cloud_workspace_record(
        cli,
        _EMAIL,
        relabelled_id,
        provider_kind="imbue_cloud_alice",
        encrypted_secrets=encode_encrypted_secrets(
            default_key,
            json.dumps(record_part_sealed_for(_NOTES_SECRETS, user_id, str(relabelled_id), "docker")).encode("utf-8"),
        ),
    )
    payload_before = _plant_sealed_connection(cli, connection_id, default_key)
    part_before_by_agent_id = {
        agent_id: cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"]
        for agent_id in (docker_id, relabelled_id)
    }
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile({user_id: _EMAIL}, resolver)

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    assert _part_under(cli, cloud_id, new_key) == _NOTES_SECRETS
    for agent_id, part_before in part_before_by_agent_id.items():
        assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part_before
        with pytest.raises(SecretWrappingError):
            _part_under(cli, agent_id, new_key)
    document = cli.sync_documents_by_email[_EMAIL][CONNECTION_DOCUMENT_KIND][str(connection_id)]
    assert document["encrypted_payload"] == payload_before
    with pytest.raises(SecretWrappingError):
        decrypt_secrets(new_key, b64decode(payload_before))


def test_setting_a_master_password_tries_the_default_key_on_no_part_of_a_workspace_discovery_places_elsewhere(
    tmp_path: Path,
) -> None:
    """The connector's listing names a workspace this device runs on Docker as on Imbue Cloud."""
    cli = make_fake_imbue_cloud_cli()
    user_id = _user_id()
    default_key = cli.default_key_of(_EMAIL)
    cloud_id = AgentId.generate()
    local_id = AgentId.generate()
    unknown_id = AgentId.generate()
    store = WorkspaceRecordStore(
        paths=InstallationPaths(data_dir=tmp_path / "laptop"),
        cli=cli,
        device_id=device_id_for_test("laptop"),
        device_label="laptop",
        discovered_provider_kind_of={str(cloud_id): "imbue_cloud_alice", str(local_id): "docker"}.get,
    )
    for agent_id in (cloud_id, local_id, unknown_id):
        _plant_sealed_record(cli, agent_id, default_key)
    part_before = cli.sync_records_by_email[_EMAIL][str(local_id)]["encrypted_secrets"]
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    # A workspace discovery places on Imbue Cloud, and one it does not know, are judged by the listing.
    assert _part_under(cli, cloud_id, new_key) == _NOTES_SECRETS
    assert _part_under(cli, unknown_id, new_key) == _NOTES_SECRETS
    assert cli.sync_records_by_email[_EMAIL][str(local_id)]["encrypted_secrets"] == part_before
    assert _part_under(cli, local_id, default_key) == _NOTES_SECRETS


def test_setting_a_master_password_again_tries_the_kept_key_on_every_blob_and_the_default_key_as_any_set_does(
    tmp_path: Path,
) -> None:
    """Only the user's devices ever held the kept key, so what it opens is the account's own, whatever row it is on."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    kept_connection_id = ConnectionId.generate()
    forged_connection_id = ConnectionId.generate()
    forged_docker_id = AgentId.generate()
    key_before = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    default_key = cli.default_key_of(_EMAIL)
    kept_payload = _plant_sealed_connection(cli, kept_connection_id, key_before)
    forged_payload = _plant_sealed_connection(cli, forged_connection_id, default_key)
    _plant_sealed_record(cli, forged_docker_id, default_key, provider_kind="docker")
    forged_part = cli.sync_records_by_email[_EMAIL][str(forged_docker_id)]["encrypted_secrets"]
    del cli.sync_bundle_by_email[_EMAIL]
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)

    set_master_password(store, resolver, user_id, _EMAIL, _NEW_PASSWORD)

    new_key = unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], _NEW_PASSWORD)
    documents = cli.sync_documents_by_email[_EMAIL][CONNECTION_DOCUMENT_KIND]
    resealed_payload = documents[str(kept_connection_id)]["encrypted_payload"]
    assert isinstance(resealed_payload, str)
    assert decrypt_secrets(new_key, b64decode(resealed_payload)) == decrypt_secrets(
        key_before, b64decode(kept_payload)
    )
    assert documents[str(forged_connection_id)]["encrypted_payload"] == forged_payload
    assert cli.sync_records_by_email[_EMAIL][str(forged_docker_id)]["encrypted_secrets"] == forged_part


def test_a_master_password_is_not_removed_while_a_part_names_a_workspace_on_another_provider(tmp_path: Path) -> None:
    """The connector names the record as an Imbue Cloud record, and the part itself says otherwise."""
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    user_id = _user_id()
    agent_id = AgentId.generate()
    key = protect_account_for_test(cli, store.paths, user_id, _EMAIL)
    part = encode_encrypted_secrets(
        key, json.dumps(record_part_sealed_for(_NOTES_SECRETS, user_id, str(agent_id), "docker")).encode("utf-8")
    )
    plant_cloud_workspace_record(cli, _EMAIL, agent_id, provider_kind="imbue_cloud_alice", encrypted_secrets=part)
    store.pull(user_id, _EMAIL)

    # The account's page lists it before the removal is asked for.
    assert [blocker.id for blocker in read_master_password_status(store, user_id).removal_blockers] == [str(agent_id)]

    with pytest.raises(MasterPasswordRemovalBlockedError) as refused:
        remove_master_password(store, user_id, _EMAIL)

    assert refused.value.workspace_ids == (str(agent_id),)
    assert _EMAIL in cli.sync_bundle_by_email
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["encrypted_secrets"] == part


def test_a_master_password_typed_in_another_unicode_form_unlocks(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = _make_device(tmp_path, "laptop", cli)
    another = _make_device(tmp_path, "desktop", cli)
    user_id = _user_id()
    resolver = make_resolver_with_data(agents_json=_EMPTY_RESOLVER_JSON)
    store.reconcile({user_id: _EMAIL}, resolver)
    set_master_password(store, resolver, user_id, _EMAIL, SecretStr("p\u00e4ssw\u00f6rd-one"))
    another.reconcile({user_id: _EMAIL}, resolver)

    unlock_with_master_password(another, user_id, _EMAIL, SecretStr("pa\u0308sswo\u0308rd-one"))

    assert load_dek(another.paths, user_id) == load_dek(store.paths, user_id)
