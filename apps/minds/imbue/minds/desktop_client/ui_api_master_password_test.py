import json
import queue
from pathlib import Path
from typing import Any

from flask.testing import FlaskClient
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.api_transport import LOCAL_TRUSTED_ENVIRON_KEY
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_MASTER_PASSWORD
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import build_desktop_client_with_accounts
from imbue.minds.desktop_client.conftest import make_connection_store_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import plant_cloud_workspace_record
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import keys_dir
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.testing import await_ui_channel_frame
from imbue.minds.desktop_client.testing import drain_ui_channel_frames
from imbue.minds.desktop_client.testing import register_ui_window
from imbue.minds.desktop_client.testing import running_ui_publisher
from imbue.minds.desktop_client.ui_publisher import UiStatePublisher
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.mngr.primitives import AgentId

_USER_ID = "user-1"
_EMAIL = f"{_USER_ID}@example.com"
_BASE = f"/ui/api/accounts/{_USER_ID}/master-password"
_NEW_PASSWORD = "a new master password"


def _signed_in_device(tmp_path: Path, cli: FakeImbueCloudCli) -> tuple[FlaskClient, WorkspaceRecordStore]:
    """An authenticated desktop client with the test's account signed in, and the device's record store."""
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    session_store = make_session_store_for_test(tmp_path / "session-store", cli)
    assert session_store.record_store is not None
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, imbue_cloud_cli=cli, session_store=session_store
    )
    return client, session_store.record_store


def _signed_in_client(tmp_path: Path, cli: FakeImbueCloudCli) -> tuple[FlaskClient, InstallationPaths]:
    """An authenticated desktop client with the test's account signed in, and the device's paths."""
    client, record_store = _signed_in_device(tmp_path, cli)
    return client, record_store.paths


def _signed_in_device_with_a_window(
    tmp_path: Path, cli: FakeImbueCloudCli
) -> tuple[FlaskClient, WorkspaceRecordStore, UiStatePublisher, "queue.Queue[str | None]"]:
    """A signed-in device whose connections live beside its keys, with a window on the account that holds its frames."""
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    data_dir = tmp_path / "session-store"
    connection_store = make_connection_store_for_test(data_dir, cli)
    session_store = make_session_store_for_test(data_dir, cli, connection_store=connection_store)
    assert session_store.record_store is not None
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=cli,
        session_store=session_store,
        connection_store=connection_store,
    )
    publisher, client_queue = register_ui_window(app, _USER_ID)
    return client, session_store.record_store, publisher, client_queue


def _own_providers_entry(frame: dict[str, Any]) -> dict[str, Any]:
    return next(entry for entry in frame["accounts"] if entry["user_id"] == _USER_ID)


def _own_providers_entry_held_by_window(
    publisher: UiStatePublisher, client_queue: "queue.Queue[str | None]"
) -> dict[str, Any]:
    """The account's providers entry as its window holds it, with the queue left empty."""
    publisher.publish_now()
    frames = [frame for frame in drain_ui_channel_frames(client_queue) if frame["type"] == "providers"]
    return _own_providers_entry(frames[-1])


def test_the_status_of_an_account_with_no_master_password_is_not_set(tmp_path: Path) -> None:
    client, _paths = _signed_in_client(tmp_path, make_fake_imbue_cloud_cli())

    response = client.get(_BASE)

    assert response.status_code == 200
    assert response.get_json() == {"state": "NOT_SET", "removal_blockers": []}


def test_setting_a_master_password_answers_the_status_after_it(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert response.status_code == 200
    assert response.get_json() == {"state": "SET", "removal_blockers": []}
    assert unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], SecretStr(_NEW_PASSWORD)) == load_dek(paths, _USER_ID)
    assert client.get(_BASE).get_json() == {"state": "SET", "removal_blockers": []}


def test_setting_a_master_password_tells_the_accounts_windows_it_can_now_own_a_connection(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    client, _record_store, publisher, client_queue = _signed_in_device_with_a_window(
        tmp_path, make_fake_imbue_cloud_cli()
    )
    entry_before = _own_providers_entry_held_by_window(publisher, client_queue)

    with running_ui_publisher(publisher, root_concurrency_group):
        response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})
        entry_after = _own_providers_entry(await_ui_channel_frame(client_queue, "providers"))

    assert response.status_code == 200
    assert (entry_before["state"], entry_before["is_connection_owner_eligible"]) == ("SIGNED_IN", False)
    assert (entry_after["state"], entry_after["is_connection_owner_eligible"]) == ("SIGNED_IN", True)


def test_entering_a_master_password_tells_the_accounts_windows_it_is_no_longer_locked(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, record_store, publisher, client_queue = _signed_in_device_with_a_window(tmp_path, cli)
    protect_account_for_test(cli, InstallationPaths(data_dir=tmp_path / "another-device"), _USER_ID, _EMAIL)
    # A sync pass found the master password set on the other device.
    record_store.reconcile_key_bundle(_USER_ID, _EMAIL)
    entry_before = _own_providers_entry_held_by_window(publisher, client_queue)

    with running_ui_publisher(publisher, root_concurrency_group):
        response = client.post(f"{_BASE}/unlock", json={"password": TEST_MASTER_PASSWORD})
        entry_after = _own_providers_entry(await_ui_channel_frame(client_queue, "providers"))

    assert response.status_code == 200
    assert (entry_before["state"], entry_before["is_connection_owner_eligible"]) == ("LOCKED", False)
    assert (entry_after["state"], entry_after["is_connection_owner_eligible"]) == ("SIGNED_IN", True)


def test_a_set_refused_as_already_set_tells_the_accounts_windows_it_is_locked(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _record_store, publisher, client_queue = _signed_in_device_with_a_window(tmp_path, cli)
    entry_before = _own_providers_entry_held_by_window(publisher, client_queue)
    protect_account_for_test(cli, InstallationPaths(data_dir=tmp_path / "another-device"), _USER_ID, _EMAIL)

    with running_ui_publisher(publisher, root_concurrency_group):
        response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})
        entry_after = _own_providers_entry(await_ui_channel_frame(client_queue, "providers"))

    assert (response.status_code, response.get_json()["refusal"]) == (409, "ALREADY_SET")
    assert entry_before["state"] == "SIGNED_IN"
    assert entry_after["state"] == "LOCKED"


def test_nothing_is_trimmed_from_a_password(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)
    password_with_blanks = "  spaced out  "

    assert client.post(f"{_BASE}/set", json={"password": password_with_blanks}).status_code == 200

    assert unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], SecretStr(password_with_blanks)) is not None
    assert client.post(f"{_BASE}/unlock", json={"password": "spaced out"}).status_code == 403


def test_a_removal_the_connector_answers_is_read_as_such_and_followed_once_it_is_confirmed(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, record_store = _signed_in_device(tmp_path, cli)
    paths = record_store.paths
    key_before = protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    cli.reset_master_password_as_support(_EMAIL)
    record_store.reconcile_key_bundle(_USER_ID, _EMAIL)

    assert client.get(_BASE).get_json() == {"state": "REMOVED_ELSEWHERE", "removal_blockers": []}
    assert load_dek(paths, _USER_ID) == key_before

    confirmed = client.post(f"{_BASE}/confirm-removal")

    assert (confirmed.status_code, confirmed.get_json()) == (200, {"state": "NOT_SET", "removal_blockers": []})
    assert load_dek(paths, _USER_ID) == cli.default_key_of(_EMAIL)


def test_a_new_password_that_is_too_short_is_refused_by_the_backend_itself(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)

    response = client.post(f"{_BASE}/set", json={"password": "hunter\U0001f511"})

    assert response.status_code == 400
    body = response.get_json()
    assert (body["refusal"], body["removal_blockers"]) == ("PASSWORD_TOO_SHORT", [])
    assert "8 characters" in body["error"]
    assert cli.sync_bundle_by_email == {}


def test_a_set_for_an_account_that_has_a_master_password_is_refused_as_already_set(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)
    protect_account_for_test(cli, InstallationPaths(data_dir=tmp_path / "another-device"), _USER_ID, _EMAIL)

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert response.status_code == 409
    assert response.get_json()["refusal"] == "ALREADY_SET"
    # The page reads the state again and finds the account locked on this device.
    assert client.get(_BASE).get_json() == {"state": "LOCKED", "removal_blockers": []}


def test_unlocking_refuses_a_wrong_password_and_installs_the_key_for_the_right_one(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)
    dek = protect_account_for_test(cli, InstallationPaths(data_dir=tmp_path / "another-device"), _USER_ID, _EMAIL)

    wrong = client.post(f"{_BASE}/unlock", json={"password": "not the password"})

    assert wrong.status_code == 403
    assert wrong.get_json()["refusal"] == "WRONG_PASSWORD"
    assert load_dek(paths, _USER_ID) is None

    response = client.post(f"{_BASE}/unlock", json={"password": TEST_MASTER_PASSWORD})

    assert response.status_code == 200
    assert response.get_json() == {"state": "SET", "removal_blockers": []}
    assert load_dek(paths, _USER_ID) == dek


def test_an_unlock_materializes_what_the_accounts_records_carry_under_the_key(tmp_path: Path) -> None:
    """The page that follows an unlock reads backups at once, without waiting for a sync pass."""
    cli = make_fake_imbue_cloud_cli()
    client, record_store = _signed_in_device(tmp_path, cli)
    dek = protect_account_for_test(cli, InstallationPaths(data_dir=tmp_path / "another-device"), _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    env_text = "RESTIC_REPOSITORY=x\nRESTIC_PASSWORD=y\n"
    plant_cloud_workspace_record(
        cli,
        _EMAIL,
        agent_id,
        provider_kind="docker",
        encrypted_secrets=encode_encrypted_secrets(
            dek, json.dumps({"payload_format": 1, "restic_env": env_text}).encode("utf-8")
        ),
    )
    # A sync pass pulled the account's records while the device was locked.
    record_store.reconcile_key_bundle(_USER_ID, _EMAIL)
    record_store.pull(_USER_ID, _EMAIL)
    assert read_canonical_env(record_store.paths, agent_id) is None

    assert client.post(f"{_BASE}/unlock", json={"password": TEST_MASTER_PASSWORD}).status_code == 200

    assert read_canonical_env(record_store.paths, agent_id) == env_text


def test_changing_a_master_password_is_refused_as_locked_and_as_not_set_where_the_state_has_moved(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)

    not_set = client.post(f"{_BASE}/change", json={"password": _NEW_PASSWORD})
    assert (not_set.status_code, not_set.get_json()["refusal"]) == (409, "NOT_SET")

    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    delete_dek(paths, _USER_ID)

    locked = client.post(f"{_BASE}/change", json={"password": _NEW_PASSWORD})
    assert (locked.status_code, locked.get_json()["refusal"]) == (409, "LOCKED")


def test_changing_a_master_password_keeps_the_key_and_takes_the_new_password(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)
    dek = protect_account_for_test(cli, paths, _USER_ID, _EMAIL)

    response = client.post(f"{_BASE}/change", json={"password": _NEW_PASSWORD})

    assert response.status_code == 200
    assert response.get_json() == {"state": "SET", "removal_blockers": []}
    assert unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], SecretStr(_NEW_PASSWORD)) == dek
    assert load_dek(paths, _USER_ID) == dek


def test_a_change_from_a_device_whose_key_was_replaced_is_refused_as_key_not_current(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)
    protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    other_key_bundle = wrap_dek_to_bundle_json(bytes(range(32)), SecretStr("set anew elsewhere"), key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = dict(other_key_bundle)

    response = client.post(f"{_BASE}/change", json={"password": _NEW_PASSWORD})

    assert (response.status_code, response.get_json()["refusal"]) == (409, "KEY_NOT_CURRENT")
    assert client.get(_BASE).get_json()["state"] == "LOCKED"


def test_a_removal_names_what_stands_in_its_way_and_goes_through_once_nothing_does(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, record_store = _signed_in_device(tmp_path, cli)
    paths = record_store.paths
    dek = protect_account_for_test(cli, paths, _USER_ID, _EMAIL)
    agent_id = AgentId.generate()
    plant_cloud_workspace_record(
        cli,
        _EMAIL,
        agent_id,
        provider_kind="docker",
        display_name="garden",
        state="destroyed",
        encrypted_secrets=encode_encrypted_secrets(dek, b'{"payload_format":1,"restic_env":"x"}'),
    )
    record_store.pull(_USER_ID, _EMAIL)
    blocker = {"kind": "WORKSPACE", "id": str(agent_id), "name": "garden", "is_destroyed": True}
    assert client.get(_BASE).get_json() == {"state": "SET", "removal_blockers": [blocker]}

    refused = client.post(f"{_BASE}/remove")

    assert refused.status_code == 409
    body = refused.get_json()
    assert (body["refusal"], body["removal_blockers"]) == ("REMOVAL_BLOCKED", [blocker])
    assert _EMAIL in cli.sync_bundle_by_email

    # The destroyed workspace's record reaches the end of its retention and is removed.
    del cli.sync_records_by_email[_EMAIL][str(agent_id)]
    removed = client.post(f"{_BASE}/remove")

    assert removed.status_code == 200
    assert removed.get_json() == {"state": "NOT_SET", "removal_blockers": []}
    assert cli.sync_bundle_by_email == {}
    assert load_dek(paths, _USER_ID) == cli.default_key_of(_EMAIL)


def test_the_connector_being_away_is_a_request_that_failed(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)
    cli.is_sync_offline = True

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert (response.status_code, response.get_json()["refusal"]) == (502, "REQUEST_FAILED")


def test_a_connector_with_no_default_key_is_answered_as_default_key_unavailable(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)
    cli.is_default_key_unavailable = True

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert (response.status_code, response.get_json()["refusal"]) == (503, "DEFAULT_KEY_UNAVAILABLE")


def test_a_damaged_stored_bundle_is_told_from_a_wrong_password(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)
    bundle = wrap_dek_to_bundle_json(bytes(range(32)), SecretStr(TEST_MASTER_PASSWORD), key_epoch=1)
    cli.sync_bundle_by_email[_EMAIL] = {**bundle, "wrapped_dek": "****"}

    response = client.post(f"{_BASE}/unlock", json={"password": TEST_MASTER_PASSWORD})

    assert (response.status_code, response.get_json()["refusal"]) == (422, "DAMAGED_KEY_BUNDLE")


def test_every_route_requires_the_windows_session(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=False,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
    )

    assert client.get(_BASE).status_code == 401
    for operation in ("set", "change", "remove", "unlock", "confirm-removal"):
        response = client.post(f"{_BASE}/{operation}", json={"password": _NEW_PASSWORD})
        assert (response.status_code, response.get_json()) == (401, {"error": "Not authenticated"})
    assert cli.sync_bundle_by_email == {}


def test_every_route_refuses_an_agent_on_this_machine_which_calls_over_the_local_socket(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=False,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        minds_config=minds_config,
    )
    over_the_local_socket = {LOCAL_TRUSTED_ENVIRON_KEY: True}

    # The socket is admitted by the other /ui routes, so the refusal is these routes' own.
    assert client.get("/ui/api/settings", environ_base=over_the_local_socket).status_code == 200
    responses = [
        client.get(_BASE, environ_base=over_the_local_socket),
        *(
            client.post(f"{_BASE}/{operation}", json={"password": _NEW_PASSWORD}, environ_base=over_the_local_socket)
            for operation in ("set", "change", "remove", "unlock", "confirm-removal", "decline-local-backups")
        ),
    ]

    assert [response.status_code for response in responses] == [403] * 7
    assert all("in the app's window" in response.get_json()["error"] for response in responses)
    assert cli.sync_bundle_by_email == {}
    assert minds_config.get_is_master_password_declined_for_local_backups(_USER_ID) is False


def test_an_account_that_is_not_signed_in_is_not_found(tmp_path: Path) -> None:
    client, _paths = _signed_in_client(tmp_path, make_fake_imbue_cloud_cli())

    response = client.get("/ui/api/accounts/someone-else/master-password")

    assert (response.status_code, response.get_json()) == (404, {"error": "No signed-in account has that id"})


def test_a_body_with_no_password_is_a_malformed_request(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _paths = _signed_in_client(tmp_path, cli)

    assert client.post(f"{_BASE}/set", json={"new_password": _NEW_PASSWORD}).status_code == 400
    assert client.post(f"{_BASE}/unlock", data="not json", content_type="application/json").status_code == 400
    assert client.post(f"{_BASE}/set", json={"password": 12345678}).status_code == 400
    assert cli.sync_bundle_by_email == {}


def test_an_account_list_that_could_not_be_read_is_not_taken_for_an_account_that_is_signed_out(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    session_store = make_session_store_for_test(tmp_path / "session-store", cli)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, imbue_cloud_cli=cli, session_store=session_store
    )
    session_store.invalidate_identity_cache()
    cli.is_auth_list_failing = True

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert response.status_code == 503
    assert response.get_json() == {"error": "Couldn't check which accounts are signed in. Try again in a moment."}
    assert cli.sync_bundle_by_email == {}


def test_a_set_the_connector_accepted_whose_key_files_could_not_be_written_is_a_request_that_failed(
    tmp_path: Path,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, paths = _signed_in_client(tmp_path, cli)
    # No keys directory can be made where a file stands.
    keys_dir(paths).parent.mkdir(parents=True, exist_ok=True)
    keys_dir(paths).write_text("not a directory")

    response = client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD})

    assert response.status_code == 502
    assert response.get_json()["refusal"] == "REQUEST_FAILED"
    # The connector holds the bundle, so the device's next check locks it and the password just set unlocks it.
    assert unwrap_bundle_json(cli.sync_bundle_by_email[_EMAIL], SecretStr(_NEW_PASSWORD)) is not None


def test_the_routes_the_per_account_ones_replace_are_gone(tmp_path: Path) -> None:
    client, _paths = _signed_in_client(tmp_path, make_fake_imbue_cloud_cli())

    assert (
        client.post("/_chrome/backup-password", json={"new_password": "x", "new_password_confirm": "x"}).status_code
        == 404
    )
    assert client.post("/_chrome/sync-unlock", json={"password": "x"}).status_code == 404
    assert "is_master_password_set" not in client.get("/ui/api/settings").get_json()


def test_no_master_password_route_is_part_of_the_api_agents_can_call(tmp_path: Path) -> None:
    client, _paths = _signed_in_client(tmp_path, make_fake_imbue_cloud_cli())

    assert client.get(f"/api/v1/accounts/{_USER_ID}/master-password").status_code == 404
    assert (
        client.post(f"/api/v1/accounts/{_USER_ID}/master-password/set", json={"password": _NEW_PASSWORD}).status_code
        == 404
    )
    assert client.post(f"/api/v1/accounts/{_USER_ID}/master-password/decline-local-backups").status_code == 404


def test_declining_records_not_now_for_the_account_on_this_device(tmp_path: Path) -> None:
    client, minds_config = build_desktop_client_with_accounts(tmp_path, (_USER_ID,))

    response = client.post(f"{_BASE}/decline-local-backups")

    assert response.status_code == 204
    assert minds_config.get_is_master_password_declined_for_local_backups(_USER_ID) is True
    assert minds_config.get_is_master_password_declined_for_local_backups("another-user") is False
    # The answer changes nothing about the account's master password.
    assert client.get(_BASE).get_json() == {"state": "NOT_SET", "removal_blockers": []}


def test_setting_a_master_password_forgets_a_recorded_not_now(tmp_path: Path) -> None:
    client, minds_config = build_desktop_client_with_accounts(tmp_path, (_USER_ID,))
    assert client.post(f"{_BASE}/decline-local-backups").status_code == 204

    assert client.post(f"{_BASE}/set", json={"password": _NEW_PASSWORD}).status_code == 200

    assert minds_config.get_is_master_password_declined_for_local_backups(_USER_ID) is False


def test_a_refused_set_keeps_a_recorded_not_now(tmp_path: Path) -> None:
    client, minds_config = build_desktop_client_with_accounts(tmp_path, (_USER_ID,))
    assert client.post(f"{_BASE}/decline-local-backups").status_code == 204

    assert client.post(f"{_BASE}/set", json={"password": "short"}).status_code == 400

    assert minds_config.get_is_master_password_declined_for_local_backups(_USER_ID) is True


def test_declining_needs_the_windows_session_a_signed_in_account_and_a_config_store(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    signed_out_window, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "signed-out-window",
        is_authenticated=False,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        minds_config=minds_config,
    )
    window, _paths = _signed_in_client(tmp_path / "no-config", make_fake_imbue_cloud_cli())
    window_with_config, _minds_config = build_desktop_client_with_accounts(
        tmp_path / "config-window", (_USER_ID,), cli
    )

    assert signed_out_window.post(f"{_BASE}/decline-local-backups").status_code == 401
    assert window_with_config.post("/ui/api/accounts/nobody/master-password/decline-local-backups").status_code == 404
    assert window.post(f"{_BASE}/decline-local-backups").status_code == 503
    assert minds_config.get_is_master_password_declined_for_local_backups(_USER_ID) is False
