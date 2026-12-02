"""Per-account data key storage for workspace sync.

An account's client-encrypted blobs (its workspace records' encrypted parts
and its account documents' payloads) are sealed under one 32-byte data key.
Two files per account live under ``<data_dir>/keys/``:

* ``<user_id>.dek`` -- the key file: the data key (0600).
* ``<user_id>.bundle.json`` -- the mirror: this device's copy of the key
  bundle the connector stores, which is the data key wrapped under the
  account's master password.

An account is in one of two states (``specs/master-password/spec.md``). In the
default state it has no master password and no bundle, and its data key is the
default key, which the connector derives and hands to the account's signed-in
owner. In the protected state it has a bundle, and its data key is a random
key only the master password unwraps. The mirror exists exactly in the
protected state, and an account is locked on this device when it holds a
mirror and no key file.

A mirror is written only from a bundle the connector has accepted or answered,
so no mirror exists that the connector never saw.

The password files of an install from before workspace sync
(``backup_password_hash`` and ``backup_password``) are renamed aside with a
``.pre-sync`` suffix by :func:`convert_legacy_password_files`, and nothing
reads them.
"""

import base64
import hmac
import json
import os
from collections.abc import Mapping
from pathlib import Path

from argon2.exceptions import Argon2Error
from loguru import logger
from pydantic import SecretStr

from imbue.imbue_common.pure import pure
from imbue.imbue_common.secret_wrapping import KEY_LENGTH_BYTES
from imbue.imbue_common.secret_wrapping import KdfParameters
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import derive_kek
from imbue.imbue_common.secret_wrapping import generate_kdf_parameters
from imbue.imbue_common.secret_wrapping import unwrap_dek
from imbue.imbue_common.secret_wrapping import wrap_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.errors import SyncCryptoError

_KEYS_DIRNAME = "keys"
_LEGACY_PASSWORD_FILENAME = "backup_password"
_LEGACY_PASSWORD_HASH_FILENAME = "backup_password_hash"
_LEGACY_RETIRED_SUFFIX = ".pre-sync"


def keys_dir(paths: InstallationPaths) -> Path:
    """Return the directory holding per-account DEK + bundle-mirror files."""
    return paths.data_dir / _KEYS_DIRNAME


def dek_file_path(paths: InstallationPaths, user_id: str) -> Path:
    return keys_dir(paths) / f"{user_id}.dek"


def bundle_mirror_path(paths: InstallationPaths, user_id: str) -> Path:
    return keys_dir(paths) / f"{user_id}.bundle.json"


def _write_secret_bytes(path: Path, content: bytes) -> None:
    """Atomically write a 0600 secret file (temp file + rename, never world-readable)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        tmp_path.rename(path)
    except OSError as e:
        raise SyncCryptoError(f"Could not write {path}: {e}") from e


def load_dek(paths: InstallationPaths, user_id: str) -> bytes | None:
    """Return the data key this device holds for the account, or None when it holds no key file.

    A key file of the wrong length (a truncated write, a damaged disk) raises
    :class:`SyncCryptoError` and is not read as absent: a caller that reads
    with the key must not mistake a damaged file for an account it has no
    key for.
    """
    path = dek_file_path(paths, user_id)
    if not path.is_file():
        return None
    try:
        dek = path.read_bytes()
    except OSError as e:
        raise SyncCryptoError(f"Could not read the DEK file at {path}: {e}") from e
    if len(dek) != KEY_LENGTH_BYTES:
        raise SyncCryptoError(f"The DEK file at {path} is corrupt ({len(dek)} bytes, expected {KEY_LENGTH_BYTES})")
    return dek


def write_dek(paths: InstallationPaths, user_id: str, dek: bytes) -> None:
    """Make the account's key file hold ``dek``."""
    _write_secret_bytes(dek_file_path(paths, user_id), dek)


def is_account_unlocked(paths: InstallationPaths, user_id: str) -> bool:
    """Whether this device holds a key file for the account."""
    return dek_file_path(paths, user_id).is_file()


def is_account_locked(paths: InstallationPaths, user_id: str) -> bool:
    """Whether the account has a master password that has yet to be entered on this device: a mirror, and no key file."""
    return bundle_mirror_path(paths, user_id).is_file() and not dek_file_path(paths, user_id).is_file()


def delete_dek(paths: InstallationPaths, user_id: str) -> None:
    try:
        dek_file_path(paths, user_id).unlink(missing_ok=True)
    except OSError as e:
        raise SyncCryptoError(f"Could not delete the DEK file for {user_id}: {e}") from e


def wrap_dek_to_bundle_json(dek: bytes, password: SecretStr, key_epoch: int) -> dict[str, object]:
    """Wrap the data key under the master password; returns the wire-shaped bundle, with the key's check value."""
    parameters = generate_kdf_parameters()
    kek = derive_kek(password, parameters)
    wrapped = wrap_dek(kek, dek)
    return {
        "kdf_salt": base64.b64encode(parameters.salt).decode("ascii"),
        "kdf_time_cost": parameters.time_cost,
        "kdf_memory_kib": parameters.memory_kib,
        "kdf_parallelism": parameters.parallelism,
        "wrapped_dek": base64.b64encode(wrapped).decode("ascii"),
        "key_epoch": key_epoch,
        "key_check": base64.b64encode(compute_key_check(dek)).decode("ascii"),
    }


@pure
def _strictly_decoded_base64_member(bundle: Mapping[str, object], member: str) -> bytes:
    """Raises ``SecretWrappingError`` for a member that is absent or is not base64 text."""
    encoded = bundle.get(member)
    if not isinstance(encoded, str):
        raise SecretWrappingError(f"Malformed key bundle: {member} is not text")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as e:
        raise SecretWrappingError(f"Malformed key bundle: {member} is not base64: {e}") from e


@pure
def _whole_number_member(bundle: Mapping[str, object], member: str) -> int:
    """Raises ``SecretWrappingError`` for a member that is absent or is not a whole number.

    A number written with a fraction of zero is one, as it is to the web
    client, whose JSON reader does not tell the two apart. Text and booleans
    are not.
    """
    value = bundle.get(member)
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_number or (isinstance(value, float) and not value.is_integer()):
        raise SecretWrappingError(f"Malformed key bundle: {member} is not a whole number")
    return int(value)


def unwrap_bundle_json(bundle: Mapping[str, object], password: SecretStr) -> bytes:
    """Recover the data key from a wire-shaped bundle.

    Raises ``WrongPasswordOrCorruptDataError`` when the password does not
    unwrap the bundle, and another ``SecretWrappingError`` for a damaged
    bundle, which no password can unwrap: a member left out, base64 with a
    character outside the alphabet, a cost that is not a whole number, or a
    salt or cost argon2id does not take. A cost outside the 32 bits argon2id
    takes one in is an ``OverflowError`` of the binding's, raised before
    argon2id sees it.
    """
    parameters = KdfParameters(
        salt=_strictly_decoded_base64_member(bundle, "kdf_salt"),
        time_cost=_whole_number_member(bundle, "kdf_time_cost"),
        memory_kib=_whole_number_member(bundle, "kdf_memory_kib"),
        parallelism=_whole_number_member(bundle, "kdf_parallelism"),
    )
    wrapped = _strictly_decoded_base64_member(bundle, "wrapped_dek")
    try:
        kek = derive_kek(password, parameters)
    except (ValueError, OverflowError, Argon2Error) as e:
        raise SecretWrappingError(f"Malformed key bundle: {e}") from e
    return unwrap_dek(kek, wrapped)


@pure
def key_check_of_bundle(bundle: Mapping[str, object]) -> bytes | None:
    """The key check value a bundle carries, or None for a bundle that carries none it can be judged by."""
    encoded = bundle.get("key_check")
    if not isinstance(encoded, str):
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        return None


@pure
def bundle_with_key_check(bundle: Mapping[str, object], dek: bytes) -> dict[str, object]:
    """``bundle`` carrying the check value of ``dek``, the key it was just unwrapped to."""
    return {**bundle, "key_check": base64.b64encode(compute_key_check(dek)).decode("ascii")}


@pure
def is_held_key_current(
    held_key: bytes,
    # The wrapped key of the bundle the held key came from (this device's mirror); None for a key that came from none.
    held_wrapped_dek: str | None,
    # The bundle the connector stores now; None when it stores none.
    stored_bundle: Mapping[str, object] | None,
    # The account's default key; None when it has not been fetched.
    default_key: bytes | None,
) -> bool:
    """Whether a key a client holds is the account's data key, given the bundle the connector stores.

    With no bundle stored, the account's key is the default key. With one, it
    is the key the bundle wraps, which is read from the bundle's key check
    value. A bundle that carries none (one a released desktop stored) is taken
    to wrap the held key exactly when it is the bundle that key came from. A
    key that came from no bundle is never a stored bundle's.
    """
    if stored_bundle is None:
        return held_wrapped_dek is None and default_key is not None and hmac.compare_digest(held_key, default_key)
    if held_wrapped_dek is None:
        return False
    stored_key_check = key_check_of_bundle(stored_bundle)
    if stored_key_check is not None:
        return hmac.compare_digest(compute_key_check(held_key), stored_key_check)
    return held_wrapped_dek == stored_bundle.get("wrapped_dek")


def read_bundle_mirror(paths: InstallationPaths, user_id: str) -> dict[str, object] | None:
    """Return this device's mirror of the account's key bundle, or None when it holds none."""
    path = bundle_mirror_path(paths, user_id)
    if not path.is_file():
        return None
    try:
        raw = path.read_text()
    except OSError as e:
        raise SyncCryptoError(f"Could not read the bundle mirror at {path}: {e}") from e
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        # The next check of the account's key writes the stored bundle over it.
        logger.warning("Ignoring corrupt bundle mirror at {}: {}", path, e)
        return None
    return parsed if isinstance(parsed, dict) else None


def write_bundle_mirror(paths: InstallationPaths, user_id: str, bundle: Mapping[str, object]) -> None:
    _write_secret_bytes(bundle_mirror_path(paths, user_id), json.dumps(dict(bundle), indent=2).encode("utf-8"))


def delete_bundle_mirror(paths: InstallationPaths, user_id: str) -> None:
    try:
        bundle_mirror_path(paths, user_id).unlink(missing_ok=True)
    except OSError as e:
        raise SyncCryptoError(f"Could not delete the bundle mirror for {user_id}: {e}") from e


def is_master_password_set_for_account(paths: InstallationPaths, user_id: str) -> bool:
    """Whether the account is in the protected state as far as this device knows: it holds a mirror exactly then."""
    return bundle_mirror_path(paths, user_id).is_file()


def _retire_legacy_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        path.rename(path.with_name(path.name + _LEGACY_RETIRED_SUFFIX))
    except OSError as e:
        logger.warning("Could not retire the legacy password file {}: {}", path, e)


def convert_legacy_password_files(paths: InstallationPaths) -> None:
    """Retire the password files of an install from before workspace sync, renaming each aside (``.pre-sync``).

    No bundle is made from them: such an install's account starts with no
    master password. A second run finds no such files and does nothing.
    """
    _retire_legacy_file(paths.data_dir / _LEGACY_PASSWORD_FILENAME)
    _retire_legacy_file(paths.data_dir / _LEGACY_PASSWORD_HASH_FILENAME)
