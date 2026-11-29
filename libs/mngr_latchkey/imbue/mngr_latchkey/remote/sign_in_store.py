"""A latchkey directory made for one browser sign-in, and the one account it hands on.

A machine that stores its own credentials takes a signed-in account as a
bundle: a credential store that holds the one account, encrypted under a key
made for that one delivery. The sign-in runs on the computer the user sits at,
in a directory of its own that shares this computer's browser session, key and
plugins (as a machine store does, see :mod:`imbue.mngr_latchkey.remote._mirror`)
and names the machine's registered services, so latchkey can sign in to one of
them. Nothing of the machine's own store is read for it, and neither is the
machine's key.
"""

import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import EncryptedCredentialStore
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.remote._mirror import generate_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import materialize_store_sharing_desktop_session

_SIGN_IN_STORES_DIR_NAME: Final[str] = "sign_ins"


def sign_in_stores_dir(data_dir: Path) -> Path:
    """The directory under the plugin data directory that holds each sign-in's own directory while it runs."""
    return data_dir / _SIGN_IN_STORES_DIR_NAME


def materialize_sign_in_store(
    latchkey_directory: Path,
    store_dir: Path,
    # The ``registeredServices`` entries the directory's config names, by service name.
    registered_service_entries: Mapping[str, JsonValue],
) -> None:
    """Make ``store_dir``, which must not exist, a latchkey directory one browser sign-in can run in.

    It shares the browser session, the key and the plugins of
    ``latchkey_directory`` by link, and its config is that directory's with
    ``registered_service_entries`` as its custom services.

    Raises:
        LatchkeyStoreError: when the directory, a link or the config cannot be made.
    """
    materialize_store_sharing_desktop_session(latchkey_directory, store_dir, registered_service_entries)


def remove_sign_in_store(store_dir: Path) -> None:
    """Remove a sign-in's directory and the credential it holds; a directory that cannot be removed is logged."""
    try:
        shutil.rmtree(store_dir)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("Could not remove the sign-in directory at {}: {}", store_dir, e)


def remove_sign_in_stores_left_behind(data_dir: Path) -> None:
    """Remove every sign-in's directory under the plugin data directory, with the credentials they hold.

    For the start of the process that runs the sign-ins of ``data_dir``, before
    it runs one: a directory found then is one a process that ended in the
    middle of a sign-in could not remove.
    """
    try:
        store_dirs = sorted(sign_in_stores_dir(data_dir).iterdir())
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("Could not look for sign-in directories left under {}: {}", data_dir, e)
        return
    for store_dir in store_dirs:
        remove_sign_in_store(store_dir)


def generate_delivery_key() -> SecretStr:
    """Mint the key one account's bundle is encrypted under for one delivery."""
    return generate_machine_encryption_key()


def export_account_bundle(
    latchkey: Latchkey, service_name: str, account: str, delivery_key: SecretStr
) -> EncryptedCredentialStore:
    """The one account of ``service_name`` that ``latchkey``'s directory stores, as a store encrypted under ``delivery_key``.

    Raises:
        LatchkeyError: when the directory stores no such account, or the store cannot be written or read back.
    """
    with tempfile.TemporaryDirectory(prefix="mngr-latchkey-bundle-") as destination:
        latchkey.export_credentials_subset(
            Path(destination), (service_name,), destination_key=delivery_key, account=account
        )
        try:
            content = (Path(destination) / CREDENTIALS_STORE_FILENAME).read_bytes()
            data_format_version = (Path(destination) / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).read_text()
        except OSError as e:
            raise LatchkeyError(f"Failed to read the exported account of {service_name}: {e}") from e
    return EncryptedCredentialStore(content=content, data_format_version=data_format_version)
