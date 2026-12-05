"""Verify this app reads what the web client wrote with the account's keys, and still writes its own half.

``frontend/secrets-encryption-cases.json`` holds one SSH key carried by a
record's encrypted part in each direction, and the account's master password
set and changed in each direction, with what unlocking a stored key bundle
answers, which passwords may be set as a new one, the check value of a key,
whether a client keeps a key it holds given the bundle the connector stores,
and the record a part names itself as sealed for. The front end's tests (``recordSecrets.test.ts`` and
``masterPasswordCases.test.ts`` in ``src/platform/web/account``) hold the
TypeScript to the half it writes and read the half Python wrote; this is the
other side.
"""

import json
from base64 import b64decode
from base64 import b64encode
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_MEMORY_KIB
from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_PARALLELISM
from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_TIME_COST
from imbue.imbue_common.secret_wrapping import KDF_SALT_LENGTH_BYTES
from imbue.imbue_common.secret_wrapping import KEY_LENGTH_BYTES
from imbue.imbue_common.secret_wrapping import KdfParameters
from imbue.imbue_common.secret_wrapping import WrongPasswordOrCorruptDataError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import derive_kek
from imbue.imbue_common.secret_wrapping import unwrap_dek
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_sync_test_device
from imbue.minds.desktop_client.dek_store import is_account_unlocked
from imbue.minds.desktop_client.dek_store import is_held_key_current
from imbue.minds.desktop_client.dek_store import key_check_of_bundle
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.dek_store import read_bundle_mirror
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.host_access_material import HostAccessLayout
from imbue.minds.desktop_client.host_access_material import derive_openssh_public_key_line
from imbue.minds.desktop_client.master_password import MIN_MASTER_PASSWORD_CODE_POINTS
from imbue.minds.desktop_client.master_password import change_master_password
from imbue.minds.desktop_client.master_password import is_new_master_password_long_enough
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.sealed_blob_binding import is_record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.workspace_record_store import WorkspaceSecretsPayload
from imbue.minds.desktop_client.workspace_record_store import host_access_material_from_payload
from imbue.minds.desktop_client.workspace_record_store import serialize_record_secrets
from imbue.minds.errors import DamagedKeyBundleError
from imbue.minds.errors import WrongMasterPasswordError

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "secrets-encryption-cases.json"
_CASES: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())
_DEK: Final[bytes] = b64decode(_CASES["bundle"]["dek_b64"])
_SSH_KEY: Final[dict[str, Any]] = _CASES["ssh_key"]
_MASTER_PASSWORD: Final[dict[str, Any]] = _CASES["master_password"]
_NEW_PASSWORD: Final[dict[str, Any]] = _MASTER_PASSWORD["new_password"]
_KEPT_KEY: Final[dict[str, Any]] = _CASES["kept_key"]
_UNLOCKED: Final[dict[str, str]] = {"dek_b64": _CASES["bundle"]["dek_b64"]}
_WRONG_PASSWORD: Final[dict[str, str]] = {"failure": "WRONG_PASSWORD"}
_EMAIL: Final[str] = "alice@example.com"
_NONCE_LENGTH_BYTES: Final[int] = 12
_TAG_LENGTH_BYTES: Final[int] = 16


def _decrypted_text(written: dict[str, Any]) -> str:
    return decrypt_secrets(_DEK, b64decode(written["blob_b64"])).decode("utf-8")


def _seed_of(private_key_text: str) -> bytes:
    private_key = serialization.load_ssh_private_key(private_key_text.encode("utf-8"), password=None)
    assert isinstance(private_key, ed25519.Ed25519PrivateKey)
    return private_key.private_bytes_raw()


def test_the_data_key_of_the_cases_unwraps_under_the_key_the_password_derives() -> None:
    kdf = _CASES["kdf"]
    parameters = KdfParameters(
        salt=b64decode(kdf["salt_b64"]),
        time_cost=kdf["time_cost"],
        memory_kib=kdf["memory_kib"],
        parallelism=kdf["parallelism"],
    )

    kek = derive_kek(SecretStr(kdf["password"]), parameters)

    assert kek == b64decode(kdf["kek_b64"])
    assert unwrap_dek(kek, b64decode(_CASES["bundle"]["wrapped_dek_b64"])) == _DEK


def test_an_encrypted_part_the_web_wrote_is_read_with_its_ssh_key() -> None:
    written = _SSH_KEY["written_by_typescript"]

    plaintext = _decrypted_text(written)
    payload = WorkspaceSecretsPayload.model_validate_json(plaintext)

    assert plaintext == written["plaintext"]
    assert json.loads(plaintext) == written["secrets"]
    assert payload.payload_format == 1
    assert payload.restic_env == written["secrets"]["restic_env"]
    assert payload.ssh_private_key == written["private_key"]


def test_an_ssh_key_the_web_wrote_is_the_key_of_its_seed() -> None:
    private_key_text = _SSH_KEY["written_by_typescript"]["private_key"]

    assert _seed_of(private_key_text) == b64decode(_SSH_KEY["seed_b64"])
    assert derive_openssh_public_key_line(private_key_text) == _SSH_KEY["public_key_line"]


def test_an_ssh_key_the_web_wrote_becomes_the_key_files_that_reach_the_machine() -> None:
    written = _SSH_KEY["written_by_typescript"]
    payload = WorkspaceSecretsPayload.model_validate_json(_decrypted_text(written))

    material = host_access_material_from_payload(payload)

    assert material is not None
    assert material.layout == HostAccessLayout.IMBUE_CLOUD.value
    assert material.files == {"ssh_key": written["private_key"], "ssh_key.pub": _SSH_KEY["public_key_line"]}


def test_the_web_writes_the_text_of_an_encrypted_part_as_this_app_does() -> None:
    """Both halves hold the text this app encrypts for their contents."""
    for written in (_SSH_KEY["written_by_typescript"], _SSH_KEY["written_by_python"]):
        assert serialize_record_secrets(written["secrets"]) == written["plaintext"]


def test_the_half_this_app_wrote_is_still_what_it_reads() -> None:
    written = _SSH_KEY["written_by_python"]

    plaintext = _decrypted_text(written)
    payload = WorkspaceSecretsPayload.model_validate_json(plaintext)

    assert plaintext == written["plaintext"]
    assert payload.payload_format == 2
    assert payload.ssh_private_key == written["private_key"]
    assert payload.host_access is not None
    assert payload.host_access.files["ssh_key"] == written["private_key"]
    assert _seed_of(written["private_key"]) == b64decode(_SSH_KEY["seed_b64"])
    assert derive_openssh_public_key_line(written["private_key"]) == _SSH_KEY["public_key_line"]


def _unlocking(directory: Path, bundle: Mapping[str, Any], password: str) -> dict[str, str]:
    """What unlocking a device answers where the connector stores ``bundle`` for the account, in the shape of
    a case's ``expect``. A device that was not unlocked holds neither the key nor the bundle."""
    cli = make_fake_imbue_cloud_cli()
    cli.sync_bundle_by_email[_EMAIL] = dict(bundle)
    record_store, _session_store = make_sync_test_device(directory, uuid4().hex, cli)
    paths = record_store.paths
    user_id = uuid4().hex
    try:
        unlock_with_master_password(record_store, user_id, _EMAIL, SecretStr(password))
    except WrongMasterPasswordError:
        failure = "WRONG_PASSWORD"
    except DamagedKeyBundleError:
        failure = "DAMAGED_KEY_BUNDLE"
    else:
        dek = load_dek(paths, user_id)
        mirror = read_bundle_mirror(paths, user_id)
        assert dek is not None and mirror is not None
        # The mirror is the bundle, with the check value an unlock adds to one that carries none.
        assert mirror["wrapped_dek"] == bundle["wrapped_dek"]
        return {"dek_b64": b64encode(dek).decode("ascii")}
    assert not is_account_unlocked(paths, user_id)
    assert read_bundle_mirror(paths, user_id) is None
    return {"failure": failure}


def _assert_written_at_this_apps_costs(bundle: Mapping[str, Any], written_for_the_web: Mapping[str, Any]) -> None:
    """``bundle`` has the members of the one the cases hold for the web, this app's costs, and a salt and a
    wrapped key of the lengths a build writes."""
    assert set(bundle) == set(written_for_the_web)
    assert (bundle["kdf_time_cost"], bundle["kdf_memory_kib"], bundle["kdf_parallelism"]) == (
        DEFAULT_KDF_TIME_COST,
        DEFAULT_KDF_MEMORY_KIB,
        DEFAULT_KDF_PARALLELISM,
    )
    assert len(b64decode(str(bundle["kdf_salt"]))) == KDF_SALT_LENGTH_BYTES
    assert len(b64decode(str(bundle["wrapped_dek"]))) == _NONCE_LENGTH_BYTES + KEY_LENGTH_BYTES + _TAG_LENGTH_BYTES


def test_the_costs_a_bundle_is_written_with_are_the_ones_the_web_writes_with() -> None:
    assert _MASTER_PASSWORD["costs_of_this_build"] == {
        "time_cost": DEFAULT_KDF_TIME_COST,
        "memory_kib": DEFAULT_KDF_MEMORY_KIB,
        "parallelism": DEFAULT_KDF_PARALLELISM,
        "salt_length_bytes": KDF_SALT_LENGTH_BYTES,
    }


def test_a_first_master_password_the_web_set_unlocks_this_app_with_the_data_key(tmp_path: Path) -> None:
    first = _MASTER_PASSWORD["first"]

    assert _unlocking(tmp_path, first["written_by_typescript"]["bundle"], first["password"]) == _UNLOCKED


def test_a_first_master_password_set_here_wraps_a_new_key_at_this_apps_costs_at_the_first_epoch(
    tmp_path: Path,
) -> None:
    first = _MASTER_PASSWORD["first"]
    written_for_the_web = first["written_by_python"]["bundle"]
    cli = make_fake_imbue_cloud_cli()
    record_store, _session_store = make_sync_test_device(tmp_path, "desktop", cli)
    user_id = uuid4().hex
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))

    set_master_password(record_store, resolver, user_id, _EMAIL, SecretStr(first["password"]))

    bundle = cli.sync_bundle_by_email[_EMAIL]
    _assert_written_at_this_apps_costs(bundle, written_for_the_web)
    assert bundle["key_epoch"] == written_for_the_web["key_epoch"]
    assert bundle["kdf_salt"] != written_for_the_web["kdf_salt"]
    new_key = unwrap_bundle_json(bundle, SecretStr(first["password"]))
    assert new_key == load_dek(record_store.paths, user_id)
    assert key_check_of_bundle(bundle) == compute_key_check(new_key)


def test_the_first_master_password_this_app_wrote_for_the_web_is_still_what_it_reads(tmp_path: Path) -> None:
    first = _MASTER_PASSWORD["first"]

    assert _unlocking(tmp_path, first["written_by_python"]["bundle"], first["password"]) == _UNLOCKED


def test_a_master_password_the_web_changed_unlocks_this_app_with_the_new_password_alone(tmp_path: Path) -> None:
    changed = _MASTER_PASSWORD["changed"]
    bundle = changed["written_by_typescript"]["bundle"]

    assert _unlocking(tmp_path, bundle, changed["password_after"]) == _UNLOCKED
    assert _unlocking(tmp_path, bundle, changed["password_before"]) == _WRONG_PASSWORD


def test_a_master_password_changed_here_wraps_the_same_key_at_this_apps_costs_under_a_new_salt(tmp_path: Path) -> None:
    """The bundle before names other costs and an epoch of its own: the costs are left behind and the epoch kept."""
    changed = _MASTER_PASSWORD["changed"]
    before = changed["before"]
    cli = make_fake_imbue_cloud_cli()
    cli.sync_bundle_by_email[_EMAIL] = dict(before)
    record_store, _session_store = make_sync_test_device(tmp_path, "desktop", cli)
    user_id = uuid4().hex
    unlock_with_master_password(record_store, user_id, _EMAIL, SecretStr(changed["password_before"]))

    change_master_password(record_store, user_id, _EMAIL, SecretStr(changed["password_after"]))

    bundle = cli.sync_bundle_by_email[_EMAIL]
    _assert_written_at_this_apps_costs(bundle, changed["written_by_python"]["bundle"])
    assert bundle["key_epoch"] == before["key_epoch"]
    assert bundle["kdf_salt"] != before["kdf_salt"]
    assert unwrap_bundle_json(bundle, SecretStr(changed["password_after"])) == _DEK
    with pytest.raises(WrongPasswordOrCorruptDataError):
        unwrap_bundle_json(bundle, SecretStr(changed["password_before"]))


def test_the_changed_master_password_this_app_wrote_for_the_web_is_still_what_it_reads(tmp_path: Path) -> None:
    changed = _MASTER_PASSWORD["changed"]
    bundle = changed["written_by_python"]["bundle"]

    assert bundle["key_epoch"] == changed["before"]["key_epoch"]
    assert _unlocking(tmp_path, bundle, changed["password_after"]) == _UNLOCKED
    assert _unlocking(tmp_path, bundle, changed["password_before"]) == _WRONG_PASSWORD


@pytest.mark.parametrize("case", _MASTER_PASSWORD["unlock"], ids=[case["name"] for case in _MASTER_PASSWORD["unlock"]])
def test_unlocking_answers_what_its_shared_case_expects(case: Mapping[str, Any], tmp_path: Path) -> None:
    assert _unlocking(tmp_path, case["bundle"], case["password"]) == case["expect"]


def test_the_shared_cases_were_written_for_the_shortest_new_password_this_app_takes() -> None:
    assert _NEW_PASSWORD["minimum_code_points"] == MIN_MASTER_PASSWORD_CODE_POINTS


@pytest.mark.parametrize("case", _NEW_PASSWORD["cases"], ids=[case["name"] for case in _NEW_PASSWORD["cases"]])
def test_a_new_master_password_is_accepted_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    assert is_new_master_password_long_enough(case["password"]) is case["is_accepted"]


def test_the_key_check_value_of_the_cases_key_is_the_one_the_web_computes() -> None:
    key_check = _CASES["key_check"]

    assert compute_key_check(b64decode(key_check["dek_b64"])) == b64decode(key_check["key_check_b64"])


@pytest.mark.parametrize("case", _KEPT_KEY["cases"], ids=[case["name"] for case in _KEPT_KEY["cases"]])
def test_a_held_key_is_kept_or_dropped_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    is_current = is_held_key_current(
        b64decode(case["held_key_b64"]),
        held_wrapped_dek=case["held_wrapped_dek"],
        stored_bundle=case["stored_bundle"],
        default_key=b64decode(_KEPT_KEY["default_key_b64"]),
    )

    assert is_current is case["is_current"]


@pytest.mark.parametrize(
    "case", _CASES["sealed_for"]["written"], ids=[case["name"] for case in _CASES["sealed_for"]["written"]]
)
def test_a_part_names_the_record_it_is_sealed_for_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    sealed = record_part_sealed_for(case["secrets"], case["user_id"], case["workspace_id"], case["provider_kind"])

    assert sealed == case["expect"]


@pytest.mark.parametrize(
    "case", _CASES["sealed_for"]["read"], ids=[case["name"] for case in _CASES["sealed_for"]["read"]]
)
def test_a_part_is_its_records_or_another_records_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    is_sealed_for_the_record = is_record_part_sealed_for(case["secrets"], case["user_id"], case["workspace_id"])

    assert is_sealed_for_the_record is case["is_sealed_for_the_record"]
