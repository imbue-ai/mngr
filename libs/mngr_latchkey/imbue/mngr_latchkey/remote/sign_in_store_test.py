import json
from pathlib import Path

import pytest
from pydantic import JsonValue

from imbue.mngr_latchkey.core import BROWSER_STATE_FILENAME
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.encryption_key import ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_latchkey_binary
from imbue.mngr_latchkey.remote.mock_outer_host_test import store_document
from imbue.mngr_latchkey.remote.sign_in_store import export_account_bundle
from imbue.mngr_latchkey.remote.sign_in_store import generate_delivery_key
from imbue.mngr_latchkey.remote.sign_in_store import materialize_sign_in_store
from imbue.mngr_latchkey.remote.sign_in_store import remove_sign_in_store
from imbue.mngr_latchkey.remote.sign_in_store import remove_sign_in_stores_left_behind
from imbue.mngr_latchkey.remote.sign_in_store import sign_in_stores_dir
from imbue.mngr_latchkey.service_plugins import PLUGINS_DIR_NAME
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import plugin_data_dir

_REGISTERED: dict[str, JsonValue] = {"custom_https_api_example_com": {"baseApiUrl": "https://api.example.com/"}}


def _desktop_directory(tmp_path: Path) -> Path:
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    (latchkey_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).write_text("2")
    (latchkey_directory / CONFIG_FILENAME).write_text(
        json.dumps({"browser": "chrome", "registeredServices": {"custom_https_own_example_com": {"baseApiUrl": "x"}}})
    )
    return latchkey_directory


def test_a_sign_in_store_shares_this_computers_session_and_names_the_services_it_is_given(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    store_dir = sign_in_stores_dir(plugin_data_dir(latchkey_directory)) / "one-sign-in"

    materialize_sign_in_store(latchkey_directory, store_dir, _REGISTERED)

    for shared in (BROWSER_STATE_FILENAME, ENCRYPTION_KEY_FILENAME, PLUGINS_DIR_NAME):
        assert (store_dir / shared).is_symlink()
        assert (store_dir / shared).resolve() == (latchkey_directory / shared).resolve()
    config = json.loads((store_dir / CONFIG_FILENAME).read_text())
    # This computer's settings come along; the services are the machine's, not this computer's own.
    assert config["browser"] == "chrome"
    assert set(config["registeredServices"]) >= set(_REGISTERED)
    assert "custom_https_own_example_com" not in config["registeredServices"]
    assert (store_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).read_text() == "2"
    assert not (store_dir / CREDENTIALS_STORE_FILENAME).exists()
    assert (store_dir.stat().st_mode & 0o777) == 0o700


def test_a_sign_in_store_is_never_made_over_a_directory_that_exists(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    store_dir = tmp_path / "already-there"
    store_dir.mkdir()

    with pytest.raises(LatchkeyStoreError):
        materialize_sign_in_store(latchkey_directory, store_dir, {})


def test_removing_a_sign_in_store_takes_its_credential_and_leaves_what_it_shared(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    store_dir = tmp_path / "one-sign-in"
    materialize_sign_in_store(latchkey_directory, store_dir, {})
    (store_dir / CREDENTIALS_STORE_FILENAME).write_bytes(store_document({"slack": ["a@example.com"]}))

    remove_sign_in_store(store_dir)
    remove_sign_in_store(store_dir)

    assert not store_dir.exists()
    assert (latchkey_directory / ENCRYPTION_KEY_FILENAME).is_file()
    assert (latchkey_directory / PLUGINS_DIR_NAME).is_dir()


def test_one_account_is_exported_under_the_key_made_for_its_delivery(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    store_dir = tmp_path / "one-sign-in"
    materialize_sign_in_store(latchkey_directory, store_dir, {})
    (store_dir / CREDENTIALS_STORE_FILENAME).write_bytes(
        store_document({"slack": ["a@example.com", "b@example.com"], "github": ["octocat"]})
    )
    latchkey = Latchkey(latchkey_directory=store_dir, latchkey_binary=str(fake_latchkey_binary(tmp_path)))
    delivery_key = generate_delivery_key()

    bundle = export_account_bundle(latchkey, "slack", "a@example.com", delivery_key)

    exported = json.loads(bundle.content)
    assert exported == {"accounts": {"slack": ["a@example.com"]}, "key": delivery_key.get_secret_value()}
    assert bundle.data_format_version == "2"


def test_every_delivery_gets_a_key_of_its_own() -> None:
    assert generate_delivery_key().get_secret_value() != generate_delivery_key().get_secret_value()


def test_exporting_an_account_the_store_does_not_hold_fails(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    store_dir = tmp_path / "one-sign-in"
    materialize_sign_in_store(latchkey_directory, store_dir, {})
    (store_dir / CREDENTIALS_STORE_FILENAME).write_bytes(store_document({"slack": ["b@example.com"]}))
    latchkey = Latchkey(latchkey_directory=store_dir, latchkey_binary=str(fake_latchkey_binary(tmp_path)))

    with pytest.raises(LatchkeyError, match="No stored credentials for account: a@example.com"):
        export_account_bundle(latchkey, "slack", "a@example.com", generate_delivery_key())


def test_the_sign_in_stores_a_process_left_behind_are_removed_with_their_credentials(tmp_path: Path) -> None:
    latchkey_directory = _desktop_directory(tmp_path)
    data_dir = plugin_data_dir(latchkey_directory)
    left_behind = [sign_in_stores_dir(data_dir) / name for name in ("first-sign-in", "second-sign-in")]
    for store_dir in left_behind:
        materialize_sign_in_store(latchkey_directory, store_dir, {})
        (store_dir / CREDENTIALS_STORE_FILENAME).write_bytes(store_document({"slack": ["a@example.com"]}))

    remove_sign_in_stores_left_behind(data_dir)

    assert list(sign_in_stores_dir(data_dir).iterdir()) == []
    # What the directories shared with this computer by link is this computer's still.
    assert (latchkey_directory / ENCRYPTION_KEY_FILENAME).is_file()
    assert (latchkey_directory / PLUGINS_DIR_NAME).is_dir()


def test_a_data_directory_that_never_ran_a_sign_in_has_nothing_to_remove(tmp_path: Path) -> None:
    remove_sign_in_stores_left_behind(tmp_path / "no-such-data-dir")

    assert not (tmp_path / "no-such-data-dir").exists()
