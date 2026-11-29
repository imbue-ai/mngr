#!/usr/bin/env python3
"""Write the half of the shared encryption cases that Python produces.

``apps/minds/frontend/secrets-encryption-cases.json`` holds the cases by which
the web's account code (``frontend/src/platform/web/account``) and this app's
(``imbue.imbue_common.secret_wrapping``, ``desktop_client/workspace_record_store.py``)
are shown to read what the other wrote: the key the master password derives,
the wrapped data key, a record's encrypted part that carries an OpenSSH
private key, and the master password that wraps the data key.

This script writes everything in the file except the parts named
``written_by_typescript``, which it keeps as it finds them. Those are what the
TypeScript writes, and its tests recompute each from the inputs beside it
(``recordSecrets.test.ts`` and ``masterPasswordCases.test.ts`` in
``frontend/src/platform/web/account``), so a failing assertion there shows the
value to put in.

The nonces and the key file's check value are random, so every run changes the
ciphertexts. Run it only when what Python writes has changed, from the repo root:

    uv run --package minds python apps/minds/scripts/generate_secrets_encryption_cases.py
"""

import base64
import json
import tempfile
from pathlib import Path
from typing import Any
from typing import Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from loguru import logger
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_MEMORY_KIB
from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_PARALLELISM
from imbue.imbue_common.secret_wrapping import DEFAULT_KDF_TIME_COST
from imbue.imbue_common.secret_wrapping import KDF_SALT_LENGTH_BYTES
from imbue.imbue_common.secret_wrapping import KdfParameters
from imbue.imbue_common.secret_wrapping import derive_kek
from imbue.imbue_common.secret_wrapping import wrap_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import set_master_password_for_account
from imbue.minds.desktop_client.dek_store import unlock_account_with_bundle
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsAction
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import apply_secrets_actions
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.desktop_client.workspace_record_store import serialize_record_secrets
from imbue.minds.errors import SyncCryptoError

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "frontend" / "secrets-encryption-cases.json"

_ABOUT: Final[tuple[str, ...]] = (
    "The cases by which the two implementations of the account's encryption read what the other wrote:",
    "the web's (frontend/src/platform/web/account) and the desktop's (imbue_common.secret_wrapping and",
    "desktop_client/workspace_record_store.py). 'kdf' is the key the master password derives, 'bundle' the",
    "data key wrapped under it, and 'secrets' an encrypted part of payload format 1, all written by Python.",
    "'ssh_key' is one Ed25519 key, from 'seed_b64', carried by a record's encrypted part in each direction:",
    "'written_by_python' holds the key file mngr writes and the encrypted part the desktop writes around it,",
    "and 'written_by_typescript' the key file and the encrypted part the web writes on a create. In each,",
    "'secrets' is the encrypted part's contents, 'plaintext' the text that is encrypted, and 'blob_b64' the",
    "record's encrypted_secrets under the data key of 'bundle'. The TypeScript half is reproducible from",
    "'comment', 'check_b64' and 'nonce_b64'.",
    "'master_password' is the password that wraps the data key of 'bundle', as the account's stored key bundle.",
    "'costs_of_this_build' are the argon2id costs and the salt length a build writes a bundle with. 'first' is a",
    "first master password set by each implementation. 'changed' is the master password of the bundle 'before'",
    "changed by each: the same data key, at the epoch of the bundle before, under this build's costs and a new",
    "salt, which the password before no longer unwraps. In each, the bundle of 'written_by_typescript' is the",
    "one the web writes with the salt it names and 'nonce_b64'. 'unlock' holds, for each case, a bundle and the",
    "password tried on it, and what unlocking answers: the data key ('dek_b64'), or 'failure', which is",
    "WRONG_PASSWORD where another password could still unwrap the bundle and DAMAGED_KEY_BUNDLE where none can.",
    "Everything but 'written_by_typescript' is written by apps/minds/scripts/generate_secrets_encryption_cases.py.",
)

_PASSWORD: Final[str] = "correct horse battery staple"
_SALT: Final[bytes] = bytes(range(16))
_DEK: Final[bytes] = bytes(range(32))
_SSH_KEY_SEED: Final[bytes] = bytes(range(32, 64))
_FORMAT_1_PLAINTEXT: Final[str] = (
    '{"payload_format":1,'
    '"restic_env":"export RESTIC_REPOSITORY=s3:endpoint/bucket\\n",'
    '"ssh_known_hosts":null,'
    '"ssh_private_key":"-----BEGIN OPENSSH PRIVATE KEY-----\\nfake\\n-----END OPENSSH PRIVATE KEY-----\\n"}'
)
_KNOWN_HOSTS: Final[str] = "[203.0.113.7]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKeyOfTheMachine\n"
# The password holds a character outside ASCII, which the two languages' JSON writers treat differently by default.
_RESTIC_ENV: Final[str] = (
    "export RESTIC_REPOSITORY=rest:https://backups.example/alice/notes\nexport RESTIC_PASSWORD=café\n"
)

_USER_ID: Final[str] = "user-of-the-cases"
_FIRST_MASTER_PASSWORD: Final[str] = "a first master password"
_MASTER_PASSWORD_BEFORE: Final[str] = "the master password before the change"
_MASTER_PASSWORD_AFTER: Final[str] = "the master password after the change"
_KEY_EPOCH_BEFORE: Final[int] = 4
# Costs no build writes, so a case that unlocks shows they were read from the bundle.
_COSTS_OF_ANOTHER_BUILD: Final[KdfParameters] = KdfParameters(
    salt=bytes(range(64, 80)), time_cost=2, memory_kib=19456, parallelism=1
)
# About the least a derivation can cost, for the cases whose point is not the costs.
_LIGHT_COSTS: Final[KdfParameters] = KdfParameters(
    salt=bytes(range(96, 112)), time_cost=1, memory_kib=1024, parallelism=1
)
_UNLOCK_PASSWORD: Final[str] = "hunter22"
# One password in the two forms Unicode has for its accented letters, which are different bytes.
_PASSWORD_COMPOSED: Final[str] = "p\u00e4ssw\u00f6rd-\u53e3\u4ee4-\U0001f511"
_PASSWORD_DECOMPOSED: Final[str] = "pa\u0308sswo\u0308rd-\u53e3\u4ee4-\U0001f511"
_WRONG_PASSWORD: Final[dict[str, str]] = {"failure": "WRONG_PASSWORD"}
_DAMAGED_KEY_BUNDLE: Final[dict[str, str]] = {"failure": "DAMAGED_KEY_BUNDLE"}


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _bundle_at_costs(password: str, parameters: KdfParameters, key_epoch: int) -> dict[str, Any]:
    """The cases' data key in a bundle as a build with these costs and this salt writes it."""
    kek = derive_kek(SecretStr(password), parameters)
    return {
        "kdf_salt": _b64(parameters.salt),
        "kdf_time_cost": parameters.time_cost,
        "kdf_memory_kib": parameters.memory_kib,
        "kdf_parallelism": parameters.parallelism,
        "wrapped_dek": _b64(wrap_dek(kek, _DEK)),
        "key_epoch": key_epoch,
    }


def _first_master_password_set_by_python() -> dict[str, Any]:
    """The bundle of a device that holds the cases' data key and sets the account's first master password."""
    with tempfile.TemporaryDirectory() as directory:
        paths = InstallationPaths(data_dir=Path(directory))
        key_path = dek_file_path(paths, _USER_ID)
        key_path.parent.mkdir(parents=True)
        key_path.write_bytes(_DEK)
        bundle = set_master_password_for_account(paths, _USER_ID, SecretStr(_FIRST_MASTER_PASSWORD))
    if bundle is None:
        raise SyncCryptoError("Setting a master password that is not empty wrote no bundle")
    return bundle


def _master_password_changed_by_python(before: dict[str, Any]) -> dict[str, Any]:
    """The bundle of a device that unlocked with ``before`` and then changed the master password."""
    with tempfile.TemporaryDirectory() as directory:
        paths = InstallationPaths(data_dir=Path(directory))
        unlock_account_with_bundle(paths, _USER_ID, before, SecretStr(_MASTER_PASSWORD_BEFORE))
        bundle = set_master_password_for_account(paths, _USER_ID, SecretStr(_MASTER_PASSWORD_AFTER))
    if bundle is None:
        raise SyncCryptoError("Changing to a master password that is not empty wrote no bundle")
    return bundle


def _with_last_byte_changed(encoded: str) -> str:
    raw = base64.b64decode(encoded)
    return _b64(raw[:-1] + bytes([raw[-1] ^ 0xFF]))


def _without(bundle: dict[str, Any], member: str) -> dict[str, Any]:
    return {name: value for name, value in bundle.items() if name != member}


def _unlock_cases() -> list[dict[str, Any]]:
    """Bundles with the password tried on each, and what unlocking answers."""
    unlocked = {"dek_b64": _b64(_DEK)}
    light = _bundle_at_costs(_UNLOCK_PASSWORD, _LIGHT_COSTS, 1)
    composed = _bundle_at_costs(_PASSWORD_COMPOSED, _COSTS_OF_ANOTHER_BUILD, 1)
    # Each row is a case's name, what it is about, its bundle, the password tried, and what unlocking answers.
    rows: tuple[tuple[str, str, dict[str, Any], str, dict[str, str]], ...] = (
        (
            "costs_and_salt_are_read_from_the_bundle",
            "The bundle names costs no build writes today. The key is derived with them, from the password's "
            "UTF-8 bytes.",
            composed,
            _PASSWORD_COMPOSED,
            unlocked,
        ),
        (
            "members_no_build_knows_are_left_alone",
            "A bundle has no format number. The connector answers it with a stamp of its own, and a later build "
            "may add a member: the members this build knows are read as they are.",
            {**light, "updated_at": "2026-11-25T10:00:00+00:00", "added_by_a_later_build": {"kept": True}},
            _UNLOCK_PASSWORD,
            unlocked,
        ),
        ("another_password", "", light, "not the password", _WRONG_PASSWORD),
        ("empty_password", "No bundle is wrapped under the empty password.", light, "", _WRONG_PASSWORD),
        (
            "password_with_a_blank_added",
            "The password is taken as typed, and nothing is trimmed from it.",
            light,
            _UNLOCK_PASSWORD + " ",
            _WRONG_PASSWORD,
        ),
        (
            "password_in_the_other_unicode_form",
            "The same letters with their accents as characters of their own are other bytes. Neither "
            "implementation brings a password to one form before it derives the key.",
            composed,
            _PASSWORD_DECOMPOSED,
            _WRONG_PASSWORD,
        ),
        (
            "wrapped_key_with_a_changed_byte",
            "A wrapped key of the right shape that was changed cannot be told from a wrong password.",
            {**light, "wrapped_dek": _with_last_byte_changed(light["wrapped_dek"])},
            _UNLOCK_PASSWORD,
            _WRONG_PASSWORD,
        ),
        (
            "salt_with_a_changed_byte",
            "",
            {**light, "kdf_salt": _with_last_byte_changed(light["kdf_salt"])},
            _UNLOCK_PASSWORD,
            _WRONG_PASSWORD,
        ),
        (
            "wrapped_key_that_is_not_base64",
            "",
            {**light, "wrapped_dek": "****"},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        (
            "wrapped_key_shorter_than_a_nonce",
            "",
            {**light, "wrapped_dek": _b64(bytes(8))},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        ("wrapped_key_left_out", "", _without(light, "wrapped_dek"), _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
        ("salt_that_is_not_base64", "", {**light, "kdf_salt": "not base64!"}, _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
        (
            "salt_shorter_than_argon2id_takes",
            "argon2id takes a salt of 8 bytes or more.",
            {**light, "kdf_salt": _b64(bytes(4))},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        ("salt_left_out", "", _without(light, "kdf_salt"), _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
        ("time_cost_of_zero", "", {**light, "kdf_time_cost": 0}, _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
        ("time_cost_left_out", "", _without(light, "kdf_time_cost"), _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
        (
            "time_cost_that_is_no_whole_number",
            "",
            {**light, "kdf_time_cost": 1.5},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        (
            "time_cost_beyond_32_bits",
            "argon2id takes each cost in 32 bits, and the connector stores any cost above zero.",
            {**light, "kdf_time_cost": 2**32},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        (
            "memory_below_eight_kib_a_lane",
            "argon2id takes 8 KiB of memory or more for each lane.",
            {**light, "kdf_memory_kib": 8, "kdf_parallelism": 2},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        ("parallelism_of_zero", "", {**light, "kdf_parallelism": 0}, _UNLOCK_PASSWORD, _DAMAGED_KEY_BUNDLE),
    )
    return [
        {"name": name, **({"about": about} if about else {}), "bundle": bundle, "password": password, "expect": expect}
        for name, about, bundle, password, expect in rows
    ]


def _master_password_cases(existing: dict[str, Any]) -> dict[str, Any]:
    """The master password's cases, with the halves the TypeScript wrote kept as ``existing`` holds them."""
    before = _bundle_at_costs(_MASTER_PASSWORD_BEFORE, _COSTS_OF_ANOTHER_BUILD, _KEY_EPOCH_BEFORE)
    return {
        "costs_of_this_build": {
            "time_cost": DEFAULT_KDF_TIME_COST,
            "memory_kib": DEFAULT_KDF_MEMORY_KIB,
            "parallelism": DEFAULT_KDF_PARALLELISM,
            "salt_length_bytes": KDF_SALT_LENGTH_BYTES,
        },
        "first": {
            "password": _FIRST_MASTER_PASSWORD,
            "written_by_python": {"bundle": _first_master_password_set_by_python()},
            "written_by_typescript": existing.get("first", {}).get("written_by_typescript"),
        },
        "changed": {
            "password_before": _MASTER_PASSWORD_BEFORE,
            "password_after": _MASTER_PASSWORD_AFTER,
            "before": before,
            "written_by_python": {"bundle": _master_password_changed_by_python(before)},
            "written_by_typescript": existing.get("changed", {}).get("written_by_typescript"),
        },
        "unlock": _unlock_cases(),
    }


def _ssh_key_written_by_python() -> dict[str, Any]:
    """The key file mngr writes for the seed, and the encrypted part the desktop writes for an adopted machine."""
    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(_SSH_KEY_SEED)
    private_key_text = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    secrets = apply_secrets_actions(
        None,
        (
            RecordSecretsAction(
                action=RecordSecretsActionKind.SET_HOST_ACCESS,
                host_access={
                    "layout": "imbue_cloud",
                    "files": {"ssh_key": private_key_text, "ssh_key.pub": _public_key_line(private_key)},
                    "pins": {"known_hosts": _KNOWN_HOSTS},
                },
                ssh_private_key=private_key_text,
                ssh_known_hosts=_KNOWN_HOSTS,
            ),
            RecordSecretsAction(action=RecordSecretsActionKind.SET_BACKUP_CREDENTIALS, restic_env=_RESTIC_ENV),
        ),
    )
    plaintext = serialize_record_secrets(secrets)
    return {
        "private_key": private_key_text,
        "secrets": secrets,
        "plaintext": plaintext,
        "blob_b64": encode_encrypted_secrets(_DEK, plaintext.encode("utf-8")),
    }


def _public_key_line(private_key: ed25519.Ed25519PrivateKey) -> str:
    return (
        private_key.public_key()
        .public_bytes(encoding=serialization.Encoding.OpenSSH, format=serialization.PublicFormat.OpenSSH)
        .decode("utf-8")
    )


def main() -> None:
    parameters = KdfParameters(salt=_SALT, time_cost=3, memory_kib=65536, parallelism=4)
    kek = derive_kek(SecretStr(_PASSWORD), parameters)
    existing = json.loads(_CASES_PATH.read_text()) if _CASES_PATH.exists() else {}
    cases = {
        "about": list(_ABOUT),
        "kdf": {
            "password": _PASSWORD,
            "salt_b64": _b64(_SALT),
            "time_cost": parameters.time_cost,
            "memory_kib": parameters.memory_kib,
            "parallelism": parameters.parallelism,
            "kek_b64": _b64(kek),
        },
        "bundle": {
            "dek_b64": _b64(_DEK),
            "wrapped_dek_b64": _b64(wrap_dek(kek, _DEK)),
        },
        "secrets": {
            "plaintext": _FORMAT_1_PLAINTEXT,
            "blob_b64": encode_encrypted_secrets(_DEK, _FORMAT_1_PLAINTEXT.encode("utf-8")),
        },
        "ssh_key": {
            "seed_b64": _b64(_SSH_KEY_SEED),
            "public_key_line": _public_key_line(ed25519.Ed25519PrivateKey.from_private_bytes(_SSH_KEY_SEED)),
            "written_by_python": _ssh_key_written_by_python(),
            "written_by_typescript": existing.get("ssh_key", {}).get("written_by_typescript"),
        },
        "master_password": _master_password_cases(existing.get("master_password", {})),
    }
    _CASES_PATH.write_text(json.dumps(cases, indent=2) + "\n")
    logger.info("Wrote {}", _CASES_PATH)


if __name__ == "__main__":
    main()
