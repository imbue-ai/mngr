#!/usr/bin/env python3
"""Write the shared encryption cases that Python produces.

``apps/minds/frontend/rekey-cases.json`` holds the cases of the request that
changes an account's data key, which both clients build from a listing of the
account's sealed blobs. This script writes all of it.

``apps/minds/frontend/secrets-encryption-cases.json`` holds the cases by which
the web's account code (``frontend/src/platform/web/account``) and this app's
(``imbue.imbue_common.secret_wrapping``, ``desktop_client/workspace_record_store.py``)
are shown to read what the other wrote: the key the master password derives,
the wrapped data key, a record's encrypted part that carries an OpenSSH
private key, and the master password that wraps the data key.

This script writes everything in that file except the parts named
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
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import derive_kek
from imbue.imbue_common.secret_wrapping import wrap_dek
from imbue.minds.desktop_client.backup_env_store import holds_own_storage_credentials
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.master_password import MIN_MASTER_PASSWORD_CODE_POINTS
from imbue.minds.desktop_client.master_password import REKEY_REBUILD_LIMIT
from imbue.minds.desktop_client.sealed_blob_binding import SEALED_FOR_KEY
from imbue.minds.desktop_client.sealed_blob_binding import provider_kind_sealed_in
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsAction
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import apply_secrets_actions
from imbue.minds.desktop_client.workspace_record_changes import is_imbue_cloud_provider_kind
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.desktop_client.workspace_record_store import serialize_record_secrets

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "frontend" / "secrets-encryption-cases.json"
_REKEY_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "frontend" / "rekey-cases.json"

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
    "'new_password' holds passwords with whether each may be set as a new master password ('is_accepted'): one",
    "of 'minimum_code_points' Unicode code points or more, counted in the form a key is derived from. A character",
    "outside the Basic Multilingual Plane is one code point and two UTF-16 code units.",
    "A key is derived from a password's Unicode NFKC form, so one password unwraps a bundle however its",
    "accented and full-width characters were typed. Nothing is trimmed from it.",
    "'key_check' is the key check value of the data key of 'bundle': HMAC-SHA256 under that key of the ASCII",
    "bytes of 'label'. A bundle a build writes carries it as 'key_check'.",
    "'kept_key' holds the judgement by which a client keeps or drops a key it holds, given the bundle the",
    "connector stores now. In each case 'held_key_b64' is the key held, 'held_wrapped_dek' the wrapped key of the",
    "bundle it came from (null for the account's default key, which is 'default_key_b64'), 'stored_bundle' the",
    "bundle the connector stores (null when it stores none), and 'is_current' whether the held key is the",
    "account's. A stored bundle's key is read from its 'key_check'. One that carries none is taken to wrap the",
    "held key exactly when its wrapped key is 'held_wrapped_dek'. No password is tried in these cases.",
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
# One password in the two forms Unicode has for its accented letters, which are different bytes, and once more
# with letters a full-width keyboard types.
_PASSWORD_COMPOSED: Final[str] = "p\u00e4ssw\u00f6rd-\u53e3\u4ee4-\U0001f511"
_PASSWORD_DECOMPOSED: Final[str] = "pa\u0308sswo\u0308rd-\u53e3\u4ee4-\U0001f511"
_PASSWORD_FULL_WIDTH: Final[str] = "\uff50\u00e4ssw\u00f6rd\uff0d\u53e3\u4ee4-\U0001f511"
_WRONG_PASSWORD: Final[dict[str, str]] = {"failure": "WRONG_PASSWORD"}
_DAMAGED_KEY_BUNDLE: Final[dict[str, str]] = {"failure": "DAMAGED_KEY_BUNDLE"}
_KEY_CHECK_LABEL: Final[str] = "imbue-studio/data-key-check/v1"
# The keys of the kept-key cases: an account's default key, and a data key that is neither it nor the cases' own.
_DEFAULT_KEY: Final[bytes] = bytes(range(128, 160))
_ANOTHER_DEK: Final[bytes] = bytes(range(160, 192))
# A wrapped key is opaque to the kept-key judgement, which unwraps nothing.
_WRAPPED_DEK_BEFORE: Final[str] = base64.b64encode(bytes(range(60))).decode("ascii")
_WRAPPED_DEK_AFTER: Final[str] = base64.b64encode(bytes(range(60, 120))).decode("ascii")
# U+1F511 is outside the Basic Multilingual Plane: one code point, two UTF-16 code units, four UTF-8 bytes.
_KEY_EMOJI: Final[str] = "\U0001f511"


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
    """The bundle of a device that sets the account's first master password, wrapping the cases' data key."""
    return wrap_dek_to_bundle_json(_DEK, SecretStr(_FIRST_MASTER_PASSWORD), key_epoch=1)


def _master_password_changed_by_python(before: dict[str, Any]) -> dict[str, Any]:
    """The bundle of a device that unlocked with ``before`` and then changed the master password."""
    held_key = unwrap_bundle_json(before, SecretStr(_MASTER_PASSWORD_BEFORE))
    return wrap_dek_to_bundle_json(held_key, SecretStr(_MASTER_PASSWORD_AFTER), key_epoch=before["key_epoch"])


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
            "The bundle names costs no build writes today. The key is derived with them, from the UTF-8 bytes of "
            "the password's NFKC form.",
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
            "Nothing is trimmed from a password.",
            light,
            _UNLOCK_PASSWORD + " ",
            _WRONG_PASSWORD,
        ),
        (
            "password_in_the_other_unicode_form",
            "The same letters with their accents as characters of their own are other bytes, and the same password: "
            "each implementation brings a password to its NFKC form before it derives the key.",
            composed,
            _PASSWORD_DECOMPOSED,
            unlocked,
        ),
        (
            "password_typed_with_full_width_characters",
            "A full-width letter and hyphen are the plain ones in NFKC form.",
            composed,
            _PASSWORD_FULL_WIDTH,
            unlocked,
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
        (
            "wrapped_key_with_a_character_outside_the_alphabet",
            "A character base64 does not have is not skipped: the bundle is damaged, though the rest of the text "
            "is the wrapped key.",
            {**light, "wrapped_dek": light["wrapped_dek"][:20] + "-" + light["wrapped_dek"][20:]},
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
        (
            "salt_with_a_character_outside_the_alphabet",
            "",
            {**light, "kdf_salt": light["kdf_salt"][:8] + "_" + light["kdf_salt"][8:]},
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
            "time_cost_as_text",
            "A cost is a whole number. Text that spells the right one is a damaged bundle.",
            {**light, "kdf_time_cost": str(light["kdf_time_cost"])},
            _UNLOCK_PASSWORD,
            _DAMAGED_KEY_BUNDLE,
        ),
        (
            "parallelism_as_a_boolean",
            "The bundle's parallelism is 1, which a boolean must not pass for.",
            {**light, "kdf_parallelism": True},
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


def _new_password_cases() -> dict[str, Any]:
    """Passwords with whether each may be set as a new master password."""
    # Each row is a case's name, what it is about, the password, and whether it is accepted.
    rows: tuple[tuple[str, str, str, bool], ...] = (
        ("seven_ascii_characters", "", "hunter2", False),
        ("eight_ascii_characters", "", "hunter22", True),
        (
            "seven_code_points_one_outside_the_basic_plane",
            "Eight UTF-16 code units and ten UTF-8 bytes, and seven code points: too short.",
            "hunter" + _KEY_EMOJI,
            False,
        ),
        (
            "eight_code_points_one_outside_the_basic_plane",
            "",
            "hunter2" + _KEY_EMOJI,
            True,
        ),
        (
            "four_code_points_outside_the_basic_plane",
            "Eight UTF-16 code units, and four code points.",
            _KEY_EMOJI * 4,
            False,
        ),
        (
            "eight_blanks",
            "Nothing is trimmed from a password, so blanks count as they are typed.",
            " " * 8,
            True,
        ),
        (
            "seven_letters_with_a_combining_accent",
            "An accent typed as a character of its own joins its letter in the form that is counted: seven code "
            "points, and too short.",
            "pa\u0308sswor",
            False,
        ),
        (
            "eight_letters_with_a_combining_accent",
            "",
            "pa\u0308ssword",
            True,
        ),
        ("empty", "A password is never empty.", "", False),
    )
    return {
        "minimum_code_points": MIN_MASTER_PASSWORD_CODE_POINTS,
        "cases": [
            {"name": name, **({"about": about} if about else {}), "password": password, "is_accepted": is_accepted}
            for name, about, password, is_accepted in rows
        ],
    }


def _kept_key_cases() -> dict[str, Any]:
    """Keys a client holds against what the connector stores, with whether each is still the account's."""
    bundle_of_the_dek = {
        **_bundle_at_costs(_UNLOCK_PASSWORD, _LIGHT_COSTS, 1),
        "wrapped_dek": _WRAPPED_DEK_BEFORE,
        "key_check": _b64(compute_key_check(_DEK)),
    }
    bundle_of_the_dek_under_a_new_password = {**bundle_of_the_dek, "wrapped_dek": _WRAPPED_DEK_AFTER}
    bundle_of_another_key = {
        **bundle_of_the_dek,
        "wrapped_dek": _WRAPPED_DEK_AFTER,
        "key_check": _b64(compute_key_check(_ANOTHER_DEK)),
    }
    # Each row is a case's name, what it is about, the key held, the wrapped key of the bundle it came from, the
    # stored bundle, and whether the held key is the account's.
    rows: tuple[tuple[str, str, bytes, str | None, dict[str, Any] | None, bool], ...] = (
        (
            "default_key_against_no_bundle",
            "The account has no master password, and its key is the default key.",
            _DEFAULT_KEY,
            None,
            None,
            True,
        ),
        (
            "default_key_against_a_bundle",
            "A master password was set elsewhere: the key is now the one the bundle wraps.",
            _DEFAULT_KEY,
            None,
            bundle_of_the_dek,
            False,
        ),
        (
            "default_key_against_a_bundle_that_carries_no_check_value",
            "",
            _DEFAULT_KEY,
            None,
            _without(bundle_of_the_dek, "key_check"),
            False,
        ),
        (
            "bundles_key_against_that_bundle",
            "",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            bundle_of_the_dek,
            True,
        ),
        (
            "bundles_key_against_that_bundle_with_a_new_password",
            "A changed password wraps the same key again, so the wrapped key differs and the check value does "
            "not: the client keeps its key and is not asked for the new password.",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            bundle_of_the_dek_under_a_new_password,
            True,
        ),
        (
            "bundles_key_against_a_bundle_of_another_key",
            "The password was set anew, with a new key.",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            bundle_of_another_key,
            False,
        ),
        (
            "bundles_key_against_the_same_bundle_that_carries_no_check_value",
            "A released desktop stored the bundle, and it is the one the key came from.",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            _without(bundle_of_the_dek, "key_check"),
            True,
        ),
        (
            "bundles_key_against_another_bundle_that_carries_no_check_value",
            "A released desktop changed the password: nothing says the key is still wrapped, so it is dropped "
            "and the password asked for once.",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            _without(bundle_of_the_dek_under_a_new_password, "key_check"),
            False,
        ),
        (
            "bundles_key_against_no_bundle",
            "The connector stores no master password, so the key is not the one it answers as the account's. A "
            "client that knew the master password keeps the key all the same, and seals nothing under it, until "
            "the account's owner confirms the removal.",
            _DEK,
            _WRAPPED_DEK_BEFORE,
            None,
            False,
        ),
    )
    return {
        "default_key_b64": _b64(_DEFAULT_KEY),
        "cases": [
            {
                "name": name,
                **({"about": about} if about else {}),
                "held_key_b64": _b64(held_key),
                "held_wrapped_dek": held_wrapped_dek,
                "stored_bundle": stored_bundle,
                "is_current": is_current,
            }
            for name, about, held_key, held_wrapped_dek, stored_bundle, is_current in rows
        ],
    }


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
        "new_password": _new_password_cases(),
    }


_REKEY_ABOUT: Final[tuple[str, ...]] = (
    "The cases of the request by which a client changes an account's data key (specs/master-password/spec.md,",
    "section 5.4): setting a master password, removing one, and a change of key for an account that keeps one.",
    "The desktop's builder is imbue/minds/desktop_client/master_password.py; the cases are kept as JSON so that",
    "the web client's is tested against the same ones.",
    "A case is a 'listing' of the account's sealed blobs, as the connector's sealed-blobs route answers it, the",
    "keys the client holds, and the request it must build. 'opening_keys_b64' are the keys the client tries on",
    "every blob, in order: the key it holds, for a removal and for a change of key, and for a set the key of a",
    "master password the connector no longer stores, on a device that kept it, and otherwise none.",
    "'default_key_for_imbue_cloud_parts_b64' is the account's default key in a set, and null in every other",
    "request. The connector derives that key, so it could have made any blob that is under it, and a set tries",
    "it only where a client seals under it: on the part of a record the listing names as an Imbue Cloud record,",
    "which is then taken as opened only when it is a JSON object whose 'sealed_for' names no provider that is",
    "not Imbue Cloud. Every other blob under the default key, a document's payload among them, is left as",
    "stored. 'new_key_b64' is the key every blob that opens is sealed under again. 'expected_wrapped_dek' and",
    "'bundle' are sent as they are given.",
    "The request names the key its blobs are sealed under, in 'sealing_key_check': the check value of",
    "'new_key_b64', which is the value a set's bundle carries as 'key_check' and, for a removal, the check",
    "value of the account's default key.",
    "A record's 'state' is no part of the connector's listing and is not read: it says that a destroyed record,",
    "which keeps its encrypted part until its retention ends, is listed and rekeyed like any other.",
    "'removal_blockers' is what, in the listing, only a master password may protect: each record that is not an",
    "Imbue Cloud record (its provider is not imbue_cloud, nor begins with imbue_cloud and an underscore), each",
    "Imbue Cloud record whose part the client opens and finds sealed for a workspace on another provider (the",
    "'provider_kind' of its 'sealed_for', which the listing's own, the connector's to answer, cannot overrule),",
    "each Imbue Cloud record whose part the client opens and finds holding backup credentials for storage of",
    "the user's own ('restic_env', or an entry of 'restic_env_archived', that names a repository Imbue Cloud did",
    "not make), and each document. A part that none of 'opening_keys_b64' opens stands in the way of nothing.",
    "A client that is removing a master password (the case's 'bundle' is null) sends nothing while there is",
    "any, and 'expect.request' is then null.",
    "'expect.request' is otherwise the request: every row of the listing at the revision it was listed at.",
    "Sealing is randomized, so a row's new blob is given as 'plaintext', the text its blob must decrypt to",
    "under 'new_key_b64'. A null 'plaintext' is a blob the client could not open: the request carries null for",
    "it, and the connector leaves that blob as stored.",
    "'rebuild_limit' is how many times a client builds the request again, from a fresh listing, after the",
    "connector answers that the account's sealed blobs changed.",
    "All of it is written by apps/minds/scripts/generate_secrets_encryption_cases.py.",
)

_REKEY_BUNDLE: Final[dict[str, Any]] = {
    "kdf_salt": base64.b64encode(bytes(range(16))).decode("ascii"),
    "kdf_time_cost": DEFAULT_KDF_TIME_COST,
    "kdf_memory_kib": DEFAULT_KDF_MEMORY_KIB,
    "kdf_parallelism": DEFAULT_KDF_PARALLELISM,
    "wrapped_dek": _WRAPPED_DEK_AFTER,
    "key_epoch": 1,
    "key_check": base64.b64encode(compute_key_check(_DEK)).decode("ascii"),
}


def _sealed_record(
    workspace_id: str, revision: int, provider_kind: str, state: str, key: bytes, plaintext: str
) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id,
        "revision": revision,
        "provider_kind": provider_kind,
        "state": state,
        "encrypted_secrets": encode_encrypted_secrets(key, plaintext.encode("utf-8")),
    }


def _sealed_document(kind: str, doc_id: str, revision: int, key: bytes, plaintext: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "doc_id": doc_id,
        "revision": revision,
        "encrypted_payload": encode_encrypted_secrets(key, plaintext.encode("utf-8")),
    }


def _is_protected_material(provider_kind: str, plaintext: str | None) -> bool:
    """Whether a listed record's part, as the client opened it, is one only a master password may protect."""
    if not is_imbue_cloud_provider_kind(provider_kind):
        return True
    if plaintext is None:
        return False
    secrets = json.loads(plaintext)
    sealed_provider_kind = provider_kind_sealed_in(secrets)
    if sealed_provider_kind is not None and not is_imbue_cloud_provider_kind(sealed_provider_kind):
        return True
    return holds_own_storage_credentials(secrets.get("restic_env"), secrets.get("restic_env_archived"))


def _opened_with(encoded_blob: str, opening_keys: tuple[bytes, ...]) -> str | None:
    """The text a sealed blob holds, or None when none of ``opening_keys`` opens it."""
    for key in opening_keys:
        try:
            return decrypt_secrets(key, base64.b64decode(encoded_blob)).decode("utf-8")
        except SecretWrappingError:
            continue
    return None


def _rekey_case(
    name: str,
    about: str,
    opening_keys: tuple[bytes, ...],
    # The default key a set tries on the part of an Imbue Cloud record alone; None for a request that tries none.
    default_key_for_imbue_cloud_parts: bytes | None,
    new_key: bytes,
    expected_wrapped_dek: str | None,
    bundle: dict[str, Any] | None,
    # Each record or document of the listing with the plaintext its new blob must hold, None for one that does not open.
    records: tuple[tuple[dict[str, Any], str | None], ...],
    documents: tuple[tuple[dict[str, Any], str | None], ...],
) -> dict[str, Any]:
    blocking_records = [
        {"workspace_id": record["workspace_id"]}
        for record, _plaintext in records
        if _is_protected_material(record["provider_kind"], _opened_with(record["encrypted_secrets"], opening_keys))
    ]
    blocking_documents = [
        {"kind": document["kind"], "doc_id": document["doc_id"]} for document, _plaintext in documents
    ]
    is_removal_blocked = bundle is None and bool(blocking_records or blocking_documents)
    request = {
        "expected_wrapped_dek": expected_wrapped_dek,
        "bundle": bundle,
        "records": [
            {"workspace_id": record["workspace_id"], "revision": record["revision"], "plaintext": plaintext}
            for record, plaintext in records
        ],
        "documents": [
            {
                "kind": document["kind"],
                "doc_id": document["doc_id"],
                "revision": document["revision"],
                "plaintext": plaintext,
            }
            for document, plaintext in documents
        ],
        "sealing_key_check": _b64(compute_key_check(new_key)),
    }
    return {
        "name": name,
        "about": about,
        "opening_keys_b64": [_b64(key) for key in opening_keys],
        "default_key_for_imbue_cloud_parts_b64": (
            _b64(default_key_for_imbue_cloud_parts) if default_key_for_imbue_cloud_parts is not None else None
        ),
        "new_key_b64": _b64(new_key),
        "expected_wrapped_dek": expected_wrapped_dek,
        "bundle": bundle,
        "listing": {
            "records": [record for record, _plaintext in records],
            "documents": [document for document, _plaintext in documents],
        },
        "removal_blockers": {"records": blocking_records, "documents": blocking_documents},
        "expect": {"request": None if is_removal_blocked else request},
    }


def _rekey_cases() -> dict[str, Any]:
    """The request each client builds to change an account's data key, for a listing of its sealed blobs."""
    notes = '{"payload_format":1,"ssh_private_key":"the key of notes"}'
    drafts = '{"payload_format":1,"ssh_private_key":"the key of drafts"}'
    garden = '{"payload_format":1,"restic_env":"export RESTIC_PASSWORD=café\\n"}'
    attic = '{"payload_format":1,"restic_env":"export RESTIC_PASSWORD=attic\\n"}'
    connection = '{"payload_format":1,"token_id":"ak","token_secret":"as"}'
    cloud = "imbue_cloud_alice-example-com"
    imbue_cloud_env = (
        f"RESTIC_REPOSITORY=rest:https://backups.example/{'0123456789abcdef' * 2}/agent-{'7' * 32}/\n"
        f"RESTIC_REST_USERNAME=agent-{'7' * 32}\nRESTIC_REST_PASSWORD=token\nRESTIC_PASSWORD=basement\n"
    )
    own_storage_env = (
        "RESTIC_REPOSITORY=s3:https://s3.example/alice-backups\nAWS_ACCESS_KEY_ID=ak\n"
        "AWS_SECRET_ACCESS_KEY=as\nRESTIC_PASSWORD=cellar\n"
    )
    basement = serialize_record_secrets({"payload_format": 1, "restic_env": imbue_cloud_env})
    cellar = serialize_record_secrets({"payload_format": 1, "restic_env": own_storage_env})
    loft = serialize_record_secrets(
        {
            "payload_format": 1,
            "restic_env": imbue_cloud_env,
            "restic_env_archived": {"s3:https://s3.example/alice-backups": own_storage_env},
        }
    )
    sealed_on_imbue_cloud = serialize_record_secrets(
        record_part_sealed_for(
            {"payload_format": 1, "ssh_private_key": "the key of notes"},
            _SEALED_FOR_USER_ID,
            "agent-" + "1" * 32,
            cloud,
        )
    )
    sealed_on_the_users_computer = serialize_record_secrets(
        record_part_sealed_for(
            {"payload_format": 1, "ssh_private_key": "the key of the shed"},
            _SEALED_FOR_USER_ID,
            "agent-" + "3" * 32,
            "docker",
        )
    )
    cases = [
        _rekey_case(
            "set_seals_every_part_under_the_new_key",
            "An account with no master password holds only the parts of Imbue Cloud records, under its default "
            "key. A destroyed record is rekeyed like an active one.",
            opening_keys=(),
            default_key_for_imbue_cloud_parts=_DEFAULT_KEY,
            new_key=_DEK,
            expected_wrapped_dek=None,
            bundle=_REKEY_BUNDLE,
            records=(
                (_sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEFAULT_KEY, notes), notes),
                (_sealed_record("agent-" + "2" * 32, 9, "imbue_cloud", "destroyed", _DEFAULT_KEY, drafts), drafts),
            ),
            documents=(),
        ),
        _rekey_case(
            "set_for_an_account_that_holds_nothing_sealed",
            "The request still names the bundle, and lists nothing.",
            opening_keys=(),
            default_key_for_imbue_cloud_parts=_DEFAULT_KEY,
            new_key=_DEK,
            expected_wrapped_dek=None,
            bundle=_REKEY_BUNDLE,
            records=(),
            documents=(),
        ),
        _rekey_case(
            "a_blob_that_does_not_open_is_listed_with_no_new_blob",
            "The second record's part is under a key the client does not hold. It is listed at its revision, "
            "since the connector refuses a request that leaves a sealed row out, and left as stored.",
            opening_keys=(),
            default_key_for_imbue_cloud_parts=_DEFAULT_KEY,
            new_key=_DEK,
            expected_wrapped_dek=None,
            bundle=_REKEY_BUNDLE,
            records=(
                (_sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEFAULT_KEY, notes), notes),
                (_sealed_record("agent-" + "2" * 32, 2, cloud, "active", _ANOTHER_DEK, drafts), None),
            ),
            documents=(),
        ),
        _rekey_case(
            "set_again_opens_what_the_key_kept_from_before_opens",
            "The connector stores no master password for an account this device knows to have had one, and the "
            "device kept that password's key. Setting one again tries the kept key on every blob, so what the "
            "account had sealed under the password before is sealed under the new key, a document's payload "
            "included. Only the user's devices ever held that key. The default key is tried on the part of the "
            "Imbue Cloud record, as in any set.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=_DEFAULT_KEY,
            new_key=_ANOTHER_DEK,
            expected_wrapped_dek=None,
            bundle={**_REKEY_BUNDLE, "key_check": _b64(compute_key_check(_ANOTHER_DEK))},
            records=(
                (_sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEFAULT_KEY, notes), notes),
                (_sealed_record("agent-" + "3" * 32, 6, "docker", "active", _DEK, garden), garden),
            ),
            documents=((_sealed_document("connection", "conn-" + "5" * 32, 3, _DEK, connection), connection),),
        ),
        _rekey_case(
            "set_opens_with_the_default_key_only_the_part_of_an_imbue_cloud_record",
            "Every blob is under the account's default key, which the connector derives. A client seals only "
            "the part of an Imbue Cloud record under it, so the first two parts are sealed under the new key. "
            "The others are the connector's making and are left as stored, where no key the account uses opens "
            "them: the part of a workspace on the user's own computer, a part the listing names as an Imbue "
            "Cloud record's that says it was sealed for a workspace on the user's own computer, one that is "
            "not a JSON object, and a cloud connection's payload.",
            opening_keys=(),
            default_key_for_imbue_cloud_parts=_DEFAULT_KEY,
            new_key=_DEK,
            expected_wrapped_dek=None,
            bundle=_REKEY_BUNDLE,
            records=(
                (
                    _sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEFAULT_KEY, sealed_on_imbue_cloud),
                    sealed_on_imbue_cloud,
                ),
                (_sealed_record("agent-" + "2" * 32, 9, "imbue_cloud", "active", _DEFAULT_KEY, drafts), drafts),
                (_sealed_record("agent-" + "3" * 32, 6, "docker", "active", _DEFAULT_KEY, garden), None),
                (
                    _sealed_record(
                        "agent-" + "4" * 32, 2, cloud, "active", _DEFAULT_KEY, sealed_on_the_users_computer
                    ),
                    None,
                ),
                (_sealed_record("agent-" + "6" * 32, 1, cloud, "active", _DEFAULT_KEY, '"not a part"'), None),
            ),
            documents=((_sealed_document("connection", "conn-" + "5" * 32, 3, _DEFAULT_KEY, connection), None),),
        ),
        _rekey_case(
            "remove_seals_every_part_under_the_default_key",
            "The account holds only the parts of Imbue Cloud records, so nothing stands in the way. The bundle "
            "the client's key came from is named, and no bundle is left. A part that names the row it was "
            "sealed for is sealed again as it is.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_DEFAULT_KEY,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle=None,
            records=(
                (
                    _sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEK, sealed_on_imbue_cloud),
                    sealed_on_imbue_cloud,
                ),
                (_sealed_record("agent-" + "2" * 32, 9, cloud, "destroyed", _DEK, drafts), drafts),
            ),
            documents=(),
        ),
        _rekey_case(
            "remove_is_blocked_by_what_only_a_master_password_may_protect",
            "A workspace on the user's own computer, one that was destroyed and whose record still holds its "
            "backup credentials, and a cloud connection each stand in the way. The Imbue Cloud record does not.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_DEFAULT_KEY,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle=None,
            records=(
                (_sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEK, notes), notes),
                (_sealed_record("agent-" + "3" * 32, 6, "docker", "active", _DEK, garden), garden),
                (_sealed_record("agent-" + "4" * 32, 8, "lima", "destroyed", _DEK, attic), attic),
            ),
            documents=((_sealed_document("connection", "conn-" + "5" * 32, 3, _DEK, connection), connection),),
        ),
        _rekey_case(
            "remove_is_blocked_by_a_part_sealed_for_a_workspace_on_another_provider",
            "The listing names both records as Imbue Cloud records. The second one's part says, inside what is "
            "encrypted, that it was sealed for a workspace on the user's own computer. The listing's field is "
            "the connector's to answer, so the part stands in the way.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_DEFAULT_KEY,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle=None,
            records=(
                (
                    _sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEK, sealed_on_imbue_cloud),
                    sealed_on_imbue_cloud,
                ),
                (
                    _sealed_record("agent-" + "3" * 32, 6, cloud, "active", _DEK, sealed_on_the_users_computer),
                    sealed_on_the_users_computer,
                ),
            ),
            documents=(),
        ),
        _rekey_case(
            "remove_is_blocked_by_an_imbue_cloud_record_that_holds_the_keys_of_the_users_own_storage",
            "Each record is an Imbue Cloud record. The first backs up to Imbue Cloud's own storage and does "
            "not stand in the way. The second backs up to storage of the user's own, and the third did before "
            "it moved to Imbue Cloud's and still holds those credentials, so each of them does.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_DEFAULT_KEY,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle=None,
            records=(
                (_sealed_record("agent-" + "7" * 32, 4, cloud, "active", _DEK, basement), basement),
                (_sealed_record("agent-" + "8" * 32, 2, cloud, "active", _DEK, cellar), cellar),
                (_sealed_record("agent-" + "9" * 32, 5, cloud, "destroyed", _DEK, loft), loft),
            ),
            documents=(),
        ),
        _rekey_case(
            "remove_is_not_blocked_by_an_imbue_cloud_part_the_client_cannot_open",
            "The second record's part holds the keys of the user's own storage under a key the client does not "
            "hold. The client cannot tell what it holds, so it does not stand in the way: it is listed with no "
            "new blob and left as stored, under a key that is not the default key.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_DEFAULT_KEY,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle=None,
            records=(
                (_sealed_record("agent-" + "7" * 32, 4, cloud, "active", _DEK, basement), basement),
                (_sealed_record("agent-" + "8" * 32, 2, cloud, "active", _ANOTHER_DEK, cellar), None),
            ),
            documents=(),
        ),
        _rekey_case(
            "a_new_key_for_an_account_that_keeps_its_master_password",
            "Every blob the held key opens is sealed under the new key. No other key is tried: the part of an "
            "Imbue Cloud record and a document's payload that are under the account's default key are left as "
            "stored.",
            opening_keys=(_DEK,),
            default_key_for_imbue_cloud_parts=None,
            new_key=_ANOTHER_DEK,
            expected_wrapped_dek=_WRAPPED_DEK_BEFORE,
            bundle={**_REKEY_BUNDLE, "key_check": _b64(compute_key_check(_ANOTHER_DEK))},
            records=(
                (_sealed_record("agent-" + "1" * 32, 4, cloud, "active", _DEFAULT_KEY, notes), None),
                (_sealed_record("agent-" + "3" * 32, 6, "docker", "active", _DEK, garden), garden),
            ),
            documents=(
                (_sealed_document("connection", "conn-" + "5" * 32, 3, _DEK, connection), connection),
                (_sealed_document("connection", "conn-" + "6" * 32, 1, _DEFAULT_KEY, connection), None),
            ),
        ),
    ]
    return {"about": list(_REKEY_ABOUT), "rebuild_limit": REKEY_REBUILD_LIMIT, "cases": cases}


_SEALED_FOR_ABOUT: Final[tuple[str, ...]] = (
    "A record's encrypted part names, inside what is encrypted, the record it was sealed for, in the member",
    "'sealed_for': the account ('user_id'), the workspace ('workspace_id') and the provider the workspace was on",
    "when the part was first sealed ('provider_kind'). The connector stores a part and cannot read one that is",
    "under a master password's key, but it could answer one on another record than its own, so a client that",
    "opens a part on any other record takes it as unreadable.",
    "'written' holds, for each case, the contents a client is about to seal ('secrets'), the record it seals",
    "them for, and the contents it encrypts ('expect'). The provider a part already names is kept: the record's",
    "own field is the connector's to answer. 'workspace_id' is null for a part the web seals for a workspace it",
    "is creating, which has no id yet.",
    "'read' holds, for each case, the contents of a part a client opened and the record it found the part on,",
    "and whether the part is that record's ('is_sealed_for_the_record'). A part that names an account and no",
    "workspace is any record's of that account. A part that names nothing was sealed before parts named their",
    "records, and is still read.",
)
_SEALED_FOR_USER_ID: Final[str] = "8f2f1c0e-5a3b-4d7c-9e61-2b7d4c0a9f13"
_SEALED_FOR_ANOTHER_USER_ID: Final[str] = "0d9b6a41-7c2e-4f58-b3a0-6e1f5d8c2a77"


def _sealed_for_cases() -> dict[str, Any]:
    """What a record's part says of the record it is sealed for, as written and as read."""
    workspace_id = "agent-" + "1" * 32
    another_workspace_id = "agent-" + "2" * 32
    cloud = "imbue_cloud_alice-example-com"
    contents = {"payload_format": 1, "ssh_private_key": "the key of notes"}
    sealed = record_part_sealed_for(contents, _SEALED_FOR_USER_ID, workspace_id, cloud)
    # Each row is a case's name, what it is about, the contents, the workspace and the provider sealed for.
    written_rows: tuple[tuple[str, str, dict[str, Any], str | None, str], ...] = (
        ("a_part_that_names_nothing_yet", "", contents, workspace_id, cloud),
        (
            "a_part_sealed_before_its_workspace_has_an_id",
            "The web seals the part a create's claim carries before the connector has answered the workspace's id.",
            contents,
            None,
            "imbue_cloud",
        ),
        (
            "a_part_written_again_keeps_the_provider_it_names",
            "The record now names another provider, which the connector answered. The part goes on naming the "
            "one it was first sealed for.",
            record_part_sealed_for(contents, _SEALED_FOR_USER_ID, workspace_id, "docker"),
            workspace_id,
            cloud,
        ),
        (
            "a_part_sealed_before_its_workspace_had_an_id_is_given_it",
            "",
            record_part_sealed_for(contents, _SEALED_FOR_USER_ID, None, "imbue_cloud"),
            workspace_id,
            cloud,
        ),
        (
            "a_part_written_again_keeps_an_empty_provider_it_names",
            "The part was first sealed for a record that named no provider, which is written as the empty "
            "one. It is a provider like any other the part names, and is not Imbue Cloud.",
            record_part_sealed_for(contents, _SEALED_FOR_USER_ID, workspace_id, ""),
            workspace_id,
            cloud,
        ),
    )
    # Each row is a case's name, what it is about, the contents opened, the account and the workspace of the
    # record they were found on, and whether they are that record's.
    read_rows: tuple[tuple[str, str, dict[str, Any], str, str, bool], ...] = (
        ("the_record_it_names", "", sealed, _SEALED_FOR_USER_ID, workspace_id, True),
        (
            "another_workspaces_record",
            "The connector answered one workspace's part on another's record.",
            sealed,
            _SEALED_FOR_USER_ID,
            another_workspace_id,
            False,
        ),
        ("another_accounts_record", "", sealed, _SEALED_FOR_ANOTHER_USER_ID, workspace_id, False),
        (
            "a_part_that_names_no_workspace",
            "Sealed by the web for a workspace it was creating: any record's of the account it names.",
            record_part_sealed_for(contents, _SEALED_FOR_USER_ID, None, "imbue_cloud"),
            _SEALED_FOR_USER_ID,
            another_workspace_id,
            True,
        ),
        (
            "a_part_that_names_no_workspace_and_another_account",
            "",
            record_part_sealed_for(contents, _SEALED_FOR_ANOTHER_USER_ID, None, "imbue_cloud"),
            _SEALED_FOR_USER_ID,
            workspace_id,
            False,
        ),
        ("a_part_from_before_parts_named_their_records", "", contents, _SEALED_FOR_USER_ID, workspace_id, True),
        (
            "a_part_whose_sealed_for_is_no_object",
            "",
            {**contents, SEALED_FOR_KEY: workspace_id},
            _SEALED_FOR_USER_ID,
            workspace_id,
            False,
        ),
    )
    return {
        "about": list(_SEALED_FOR_ABOUT),
        "written": [
            {
                "name": name,
                **({"about": about} if about else {}),
                "secrets": secrets,
                "user_id": _SEALED_FOR_USER_ID,
                "workspace_id": sealed_workspace_id,
                "provider_kind": provider_kind,
                "expect": record_part_sealed_for(secrets, _SEALED_FOR_USER_ID, sealed_workspace_id, provider_kind),
            }
            for name, about, secrets, sealed_workspace_id, provider_kind in written_rows
        ],
        "read": [
            {
                "name": name,
                **({"about": about} if about else {}),
                "secrets": secrets,
                "user_id": user_id,
                "workspace_id": found_workspace_id,
                "is_sealed_for_the_record": is_sealed_for_the_record,
            }
            for name, about, secrets, user_id, found_workspace_id, is_sealed_for_the_record in read_rows
        ],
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
        "key_check": {
            "label": _KEY_CHECK_LABEL,
            "dek_b64": _b64(_DEK),
            "key_check_b64": _b64(compute_key_check(_DEK)),
        },
        "kept_key": _kept_key_cases(),
        "sealed_for": _sealed_for_cases(),
    }
    _CASES_PATH.write_text(json.dumps(cases, indent=2) + "\n")
    logger.info("Wrote {}", _CASES_PATH)
    _REKEY_CASES_PATH.write_text(json.dumps(_rekey_cases(), indent=2) + "\n")
    logger.info("Wrote {}", _REKEY_CASES_PATH)


if __name__ == "__main__":
    main()
