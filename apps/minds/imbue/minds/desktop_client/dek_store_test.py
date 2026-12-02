import stat
from base64 import b64encode
from pathlib import Path
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import WrongPasswordOrCorruptDataError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.dek_store import bundle_mirror_path
from imbue.minds.desktop_client.dek_store import bundle_with_key_check
from imbue.minds.desktop_client.dek_store import convert_legacy_password_files
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import is_account_locked
from imbue.minds.desktop_client.dek_store import is_account_unlocked
from imbue.minds.desktop_client.dek_store import is_held_key_current
from imbue.minds.desktop_client.dek_store import is_master_password_set_for_account
from imbue.minds.desktop_client.dek_store import key_check_of_bundle
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import read_bundle_mirror
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_bundle_mirror
from imbue.minds.desktop_client.dek_store import write_dek
from imbue.minds.errors import SyncCryptoError

_PASSWORD = SecretStr("hunter22")


@pytest.fixture
def paths(tmp_path: Path) -> InstallationPaths:
    return InstallationPaths(data_dir=tmp_path)


def _user_id() -> str:
    return uuid4().hex


def test_write_dek_writes_a_0600_file_that_load_dek_reads(paths: InstallationPaths) -> None:
    user_id = _user_id()
    dek = generate_dek()

    write_dek(paths, user_id, dek)

    assert load_dek(paths, user_id) == dek
    assert stat.S_IMODE(dek_file_path(paths, user_id).stat().st_mode) == 0o600
    assert is_account_unlocked(paths, user_id)


def test_write_dek_replaces_the_key_a_file_holds(paths: InstallationPaths) -> None:
    user_id = _user_id()
    write_dek(paths, user_id, generate_dek())
    replacement = generate_dek()

    write_dek(paths, user_id, replacement)

    assert load_dek(paths, user_id) == replacement


def test_load_dek_returns_none_with_no_key_file(paths: InstallationPaths) -> None:
    assert load_dek(paths, _user_id()) is None
    assert not is_account_unlocked(paths, _user_id())


def test_load_dek_raises_a_typed_error_for_a_corrupt_file(paths: InstallationPaths) -> None:
    """A truncated key file is not read as an absent one: a reader must not take it for no key at all."""
    user_id = _user_id()
    write_dek(paths, user_id, generate_dek())
    dek_file_path(paths, user_id).write_bytes(b"truncated")

    with pytest.raises(SyncCryptoError):
        load_dek(paths, user_id)


def test_an_account_is_locked_exactly_when_the_device_holds_a_mirror_and_no_key_file(paths: InstallationPaths) -> None:
    user_id = _user_id()
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=1)

    # Neither file: no master password as far as this device knows.
    assert not is_account_locked(paths, user_id)
    assert not is_master_password_set_for_account(paths, user_id)

    # A key file alone: the account's default key.
    write_dek(paths, user_id, dek)
    assert not is_account_locked(paths, user_id)

    # Both files: a master password that was entered here.
    write_bundle_mirror(paths, user_id, bundle)
    assert not is_account_locked(paths, user_id)
    assert is_master_password_set_for_account(paths, user_id)

    # A mirror alone: a master password that has yet to be entered here.
    delete_dek(paths, user_id)
    assert is_account_locked(paths, user_id)


def test_a_wrapped_bundle_carries_the_check_value_of_the_key_it_wraps() -> None:
    dek = generate_dek()

    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=3)

    assert bundle["key_epoch"] == 3
    assert bundle["key_check"] == b64encode(compute_key_check(dek)).decode("ascii")
    assert key_check_of_bundle(bundle) == compute_key_check(dek)
    assert unwrap_bundle_json(bundle, _PASSWORD) == dek


def test_a_bundle_with_no_readable_check_value_is_read_as_carrying_none() -> None:
    bundle = wrap_dek_to_bundle_json(generate_dek(), _PASSWORD, key_epoch=1)
    without_check = {name: value for name, value in bundle.items() if name != "key_check"}

    assert key_check_of_bundle(without_check) is None
    assert key_check_of_bundle({**bundle, "key_check": None}) is None
    assert key_check_of_bundle({**bundle, "key_check": "not base64!"}) is None


def test_a_check_value_is_added_to_a_bundle_without_changing_what_it_wraps() -> None:
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=1)
    stored_by_a_released_desktop = {name: value for name, value in bundle.items() if name != "key_check"}

    with_check = bundle_with_key_check(stored_by_a_released_desktop, dek)

    assert with_check == bundle


def test_wrapping_the_same_key_under_a_new_password_keeps_the_key_and_drops_the_old_password() -> None:
    dek = generate_dek()
    first_bundle = wrap_dek_to_bundle_json(dek, SecretStr("the old password"), key_epoch=1)

    second_bundle = wrap_dek_to_bundle_json(dek, SecretStr("the new password"), key_epoch=1)

    assert unwrap_bundle_json(second_bundle, SecretStr("the new password")) == dek
    assert second_bundle["key_check"] == first_bundle["key_check"]
    assert second_bundle["wrapped_dek"] != first_bundle["wrapped_dek"]
    with pytest.raises(WrongPasswordOrCorruptDataError):
        unwrap_bundle_json(second_bundle, SecretStr("the old password"))


def test_the_legacy_conversion_only_retires_the_password_files(paths: InstallationPaths) -> None:
    """An install from before workspace sync starts with no master password: no key and no bundle is made."""
    user_id = _user_id()
    (paths.data_dir / "backup_password").write_text("legacy-pass\n")
    (paths.data_dir / "backup_password_hash").write_text(PasswordHasher().hash("legacy-pass"))

    convert_legacy_password_files(paths)

    assert not (paths.data_dir / "backup_password").exists()
    assert not (paths.data_dir / "backup_password_hash").exists()
    assert (paths.data_dir / "backup_password.pre-sync").read_text() == "legacy-pass\n"
    assert (paths.data_dir / "backup_password_hash.pre-sync").exists()
    assert not is_master_password_set_for_account(paths, user_id)
    assert not is_account_unlocked(paths, user_id)
    assert not (paths.data_dir / "keys").exists()


def test_the_legacy_conversion_retires_a_plaintext_file_with_no_hash(paths: InstallationPaths) -> None:
    (paths.data_dir / "backup_password").write_text("pre-hash-pass\n")

    convert_legacy_password_files(paths)

    assert not (paths.data_dir / "backup_password").exists()
    assert (paths.data_dir / "backup_password.pre-sync").exists()


def test_the_legacy_conversion_does_nothing_once_the_files_are_retired(paths: InstallationPaths) -> None:
    (paths.data_dir / "backup_password_hash").write_text(PasswordHasher().hash("legacy-pass"))
    convert_legacy_password_files(paths)
    retired_before = (paths.data_dir / "backup_password_hash.pre-sync").read_text()

    convert_legacy_password_files(paths)

    assert (paths.data_dir / "backup_password_hash.pre-sync").read_text() == retired_before
    assert not (paths.data_dir / "backup_password_hash").exists()
    assert not (paths.data_dir / "backup_password_hash.pre-sync.pre-sync").exists()


def test_unwrap_bundle_json_raises_a_typed_error_for_a_damaged_bundle() -> None:
    """A damaged bundle surfaces as SecretWrappingError, never as KeyError or ValueError, and never as a wrong password."""
    bundle = wrap_dek_to_bundle_json(generate_dek(), _PASSWORD, key_epoch=1)
    damaged_bundles = (
        {key: value for key, value in bundle.items() if key != "kdf_salt"},
        {**bundle, "wrapped_dek": "not base64!!!"},
        {**bundle, "wrapped_dek": 12345},
        {**bundle, "kdf_time_cost": "not-a-number"},
    )

    for damaged in damaged_bundles:
        with pytest.raises(SecretWrappingError) as raised:
            unwrap_bundle_json(damaged, _PASSWORD)
        assert not isinstance(raised.value, WrongPasswordOrCorruptDataError)


def test_unwrap_bundle_json_does_not_skip_a_character_outside_the_base64_alphabet() -> None:
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=1)
    wrapped_dek = str(bundle["wrapped_dek"])

    with pytest.raises(SecretWrappingError):
        unwrap_bundle_json({**bundle, "wrapped_dek": wrapped_dek[:10] + "-" + wrapped_dek[10:]}, _PASSWORD)


def test_unwrap_bundle_json_takes_a_cost_only_as_a_whole_number() -> None:
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=1)

    # Text that spells the right cost, and a boolean, are a damaged bundle.
    with pytest.raises(SecretWrappingError):
        unwrap_bundle_json({**bundle, "kdf_time_cost": str(bundle["kdf_time_cost"])}, _PASSWORD)
    with pytest.raises(SecretWrappingError):
        unwrap_bundle_json({**bundle, "kdf_time_cost": True}, _PASSWORD)
    with pytest.raises(SecretWrappingError):
        unwrap_bundle_json({**bundle, "kdf_time_cost": 3.5}, _PASSWORD)
    # A JSON writer that spells a whole number with a fraction of zero wrote the same number.
    assert unwrap_bundle_json({**bundle, "kdf_time_cost": float(str(bundle["kdf_time_cost"]))}, _PASSWORD) == dek


def test_a_default_key_is_current_only_against_no_bundle_and_only_when_it_is_the_one_fetched() -> None:
    default_key = generate_dek()
    bundle = wrap_dek_to_bundle_json(generate_dek(), _PASSWORD, key_epoch=1)

    assert is_held_key_current(default_key, held_wrapped_dek=None, stored_bundle=None, default_key=default_key)
    # The default key has not been fetched in this run, so nothing says the held key is it.
    assert not is_held_key_current(default_key, held_wrapped_dek=None, stored_bundle=None, default_key=None)
    assert not is_held_key_current(generate_dek(), held_wrapped_dek=None, stored_bundle=None, default_key=default_key)
    assert not is_held_key_current(default_key, held_wrapped_dek=None, stored_bundle=bundle, default_key=default_key)


def test_a_key_that_came_from_no_bundle_is_never_a_stored_bundles_key() -> None:
    """Even the very key the bundle wraps: a device with no mirror is locked when a bundle appears."""
    dek = generate_dek()
    bundle = wrap_dek_to_bundle_json(dek, _PASSWORD, key_epoch=1)

    assert not is_held_key_current(dek, held_wrapped_dek=None, stored_bundle=bundle, default_key=None)


def test_corrupt_bundle_mirror_is_read_as_no_mirror(paths: InstallationPaths) -> None:
    user_id = _user_id()
    bundle_mirror_path(paths, user_id).parent.mkdir(parents=True, exist_ok=True)
    bundle_mirror_path(paths, user_id).write_text("{not json")

    assert read_bundle_mirror(paths, user_id) is None
