"""Per-machine latchkey stores: one ``LATCHKEY_DIRECTORY`` per remote host.

A remote host's credentials belong to *its own machine* (the VPS), not to the
user's computer: only the machine that holds a refresh token may rotate it, and
a machine that can rotate its own tokens keeps working while the user's computer
is offline. The VPS's ``~/.latchkey`` is therefore the source of truth for that
host, and the desktop keeps a local **machine store** -- a mirror that is also a
usable ``LATCHKEY_DIRECTORY``, so every read a caller needs (``services info
--offline``, ``auth list --offline``) is answered from disk instead of over the
network.

The machine store is the per-host directory this plugin already owns::

    <latchkey_directory>/mngr_latchkey/hosts/<host_id>/
        credentials.json.enc          mirror of the machine's store  (owned)
        data-format-version           the mirror's own format stamp  (owned)
        latchkey_permissions.json     canonical per-host policy      (owned)
        machine_encryption_key        the machine's own key          (owned)
        machine_newer                 present when the machine runs software
                                      of a newer generation          (owned)
        machine_keeps_gateway         present when the machine cannot be moved
                                      to the doorway                 (owned)
        machine_pass_finished         present once a provisioning pass from
                                      here has finished              (owned)
        config.json                   the desktop's settings, with the
                                      machine's own custom services (owned)
        plugins/                   -> the desktop's latchkey plugins
        permissions.json           -> latchkey_permissions.json
        browser_state.json.enc     -> the desktop's browser state
        encryption_key             -> the desktop's encryption key
        last-daily-count           -> the desktop's usage-ping stamp

What is *shared* with the desktop is shared by symlink, so there is one copy on
disk and no reconciliation. The links are relative, so the tree survives being
moved or copied.

The config is the one file that is neither owned outright nor shared. The
upstream CLI reads it for the browser this computer signs in with and for the
services it can name, and the custom services a machine can name are its own:
registered on it one at a time, by any of the user's computers, and read back
from it (see :func:`~imbue.mngr_latchkey.remote._transfer.adopt_machine_custom_services`).
So the store's copy is rebuilt from the desktop's file with the machine's
custom services in place of this computer's own
(:func:`~imbue.mngr_latchkey.core.build_config_with_custom_services`), whenever
either side changes.

Three things are worth knowing:

* **A mirror is held under the desktop's key, not the mirrored machine's.**
  Upstream encrypts the browser state with the same per-directory key as the
  credential store, so a machine store can only reuse the desktop's browser
  session -- which is what keeps signing a second machine in to a service down
  to a consent click rather than a full re-login -- while it also uses the
  desktop's key. Each machine keeps its own key for its own store; the key
  changes at the transfer boundary instead, by re-encrypting on the way in and
  on the way out.

* **A machine store is not a plugin root.** ``Latchkey.plugin_data_dir`` would
  resolve to a *nested* ``mngr_latchkey/`` underneath it, so a machine store
  must never be handed to :meth:`Latchkey.initialize` (which would merge this
  package's half of the config into the store's copy as though it were the
  desktop's). Only the credential/service-introspection subset of
  :class:`Latchkey` is meaningful against one.

* **Nothing may replace a shared link with a regular file.** Writes must go
  *through* the symlinks (``atomic_write_bytes`` resolves them before
  renaming); a plain write-and-rename would silently fork the shared state.
  The one link deliberately replaced is the config's, by
  :func:`_materialize_config`, because the config is no longer shared: a store
  from a build that linked it to the desktop's file is migrated to a file of
  its own holding what the link resolved to.
"""

import os
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import JsonValue
from pydantic import SecretStr

from imbue.mngr.primitives import HostId
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr.utils.file_utils import atomic_write_bytes
from imbue.mngr_latchkey.core import BROWSER_STATE_FILENAME
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import DAILY_COUNT_STAMP_FILENAME
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.core import build_config_with_custom_services
from imbue.mngr_latchkey.core import custom_service_registration_entries
from imbue.mngr_latchkey.encryption_key import ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.service_plugins import PLUGINS_DIR_NAME
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import permissions_path_for_host

# Files a machine store shares with the desktop's own latchkey directory, by
# relative symlink. See the module docstring: the encryption key is what makes
# the browser state shareable. The daily-count stamp is shared because it
# rate-limits a ping that is about the *user*: left per-directory, an ordinary
# offline read against each machine store would ping once a day per remote
# host. Its link may dangle until the first ping -- upstream writes the stamp
# through it, creating the desktop's copy -- so unlike the encryption key it
# needs nothing created up front. The plugins are shared because every machine
# has the same ones (see :mod:`imbue.mngr_latchkey.service_plugins`), and a
# credential whose type a plugin defines can only be read with the plugin in
# the directory it is read from.
SHARED_WITH_DESKTOP_FILENAMES: Final[tuple[str, ...]] = (
    BROWSER_STATE_FILENAME,
    ENCRYPTION_KEY_FILENAME,
    DAILY_COUNT_STAMP_FILENAME,
    PLUGINS_DIR_NAME,
)

# Owner-only, like every other directory holding credential material.
_MACHINE_STORE_DIR_MODE: Final[int] = stat.S_IRWXU

# Holds the encryption key the *remote machine* keeps its own store under -- not
# the key this directory's own mirror uses, which is the desktop's (see the
# module docstring). The machine's own copy, in its latchkey directory, is the
# truth; this one is what a push to the machine is encrypted with, what a
# machine that lost its own is handed back, and what says a provisioning pass
# from this computer has reached the machine. It sits inside the machine store
# so that dropping the store drops the key with it.
_MACHINE_KEY_FILENAME: Final[str] = "machine_encryption_key"

# CLEANUP: drop this record with the hand-back that reads it (see
# ``provisioning._resolve_machine_gateway_password``). Holds the listen
# password of a machine set up by a build that kept the machine's own copy in
# RAM, recorded by that build to hand back after a reboot.
_MACHINE_GATEWAY_PASSWORD_FILENAME: Final[str] = "machine_gateway_password"

# Marks a host whose machine this process leaves alone: one that runs software
# of a newer generation than this build drives (see
# :data:`~imbue.mngr_latchkey.remote._machine.NEWEST_DRIVEN_MACHINE_GENERATION`),
# or the doorway when this process was given no package of it to install.
# Written by the forward process's discovery when it meets such a machine and
# removed by a provisioning pass that succeeds, so the desktop app, which
# never runs a pass itself, knows not to answer for the host from this
# computer's own store. Empty: its presence is the record.
_MACHINE_NEWER_MARKER_FILENAME: Final[str] = "machine_newer"

# Marks a host whose machine keeps the ``mngr-latchkey`` package's gateway for
# good: its container reaches the gateway over the reverse tunnel, which the
# doorway does not have, so no provisioning pass moves it to the doorway. The
# desktop app, which never runs a pass itself, reads it to say the host needs
# recreating. Empty: its presence is the record.
_MACHINE_KEEPS_GATEWAY_MARKER_FILENAME: Final[str] = "machine_keeps_gateway"

# Marks a host a provisioning pass from this computer has finished, so the
# marker above says as much about the machine as this computer can know. Until
# it is there, a machine that keeps its gateway is not yet recorded as one, and
# the desktop app holds back what depends on the answer. Empty: its presence is
# the record.
_MACHINE_PASS_FINISHED_MARKER_FILENAME: Final[str] = "machine_pass_finished"

# Same 32 random bytes, URL-safe base64, that ``load_or_create_encryption_key``
# mints for the desktop.
_MACHINE_KEY_BYTES: Final[int] = 32


def machine_store_dir(data_dir: Path, host_id: HostId) -> Path:
    """Return the machine store directory for ``host_id``.

    ``data_dir`` is the plugin data dir (see
    :func:`~imbue.mngr_latchkey.store.plugin_data_dir`). The machine store is
    the same per-host directory the canonical permissions file lives in, so the
    two can never drift apart.
    """
    return permissions_path_for_host(data_dir, host_id).parent


def machine_credentials_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the mirrored credential store for ``host_id``."""
    return machine_store_dir(data_dir, host_id) / CREDENTIALS_STORE_FILENAME


def machine_key_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the desktop's copy of ``host_id``'s own encryption key."""
    return machine_store_dir(data_dir, host_id) / _MACHINE_KEY_FILENAME


def machine_gateway_password_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the record an earlier build kept of ``host_id``'s own gateway listen password."""
    return machine_store_dir(data_dir, host_id) / _MACHINE_GATEWAY_PASSWORD_FILENAME


def stored_machine_encryption_key(data_dir: Path, host_id: HostId) -> SecretStr | None:
    """Return the key ``host_id``'s machine keeps its own store under, or ``None`` if unknown.

    ``None`` means no provisioning pass from this desktop has reached the
    machine yet (the pass that mints a fresh machine's key, and adopts the key
    of one provisioned from another of the user's computers), so nothing can be
    encrypted *for* it yet -- not that it has no key.

    Raises:
        LatchkeyStoreError: when the key file exists but cannot be read.
    """
    key = _read_machine_secret(machine_key_path(data_dir, host_id), "machine encryption key")
    return SecretStr(key) if key is not None else None


def stored_machine_gateway_password(data_dir: Path, host_id: HostId) -> str | None:
    """Return the listen password an earlier build recorded for ``host_id``'s machine, or ``None`` if it recorded none.

    Raises:
        LatchkeyStoreError: when the password file exists but cannot be read.
    """
    return _read_machine_secret(machine_gateway_password_path(data_dir, host_id), "machine gateway listen password")


def machine_newer_marker_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path of the marker recording ``host_id``'s machine as newer than this build manages."""
    return machine_store_dir(data_dir, host_id) / _MACHINE_NEWER_MARKER_FILENAME


def is_machine_recorded_as_newer(data_dir: Path, host_id: HostId) -> bool:
    """Whether ``host_id``'s machine is recorded as running software of a newer generation than this build's.

    Such a machine is left alone: nothing is installed on it, none of its
    commands is run, and nothing about its host is answered from this
    computer's own store.
    """
    return machine_newer_marker_path(data_dir, host_id).is_file()


def record_machine_as_newer(data_dir: Path, host_id: HostId) -> None:
    """Record that ``host_id``'s machine runs software of a newer generation than this build's.

    Creates the host's directory when this computer has none for it, and puts
    nothing else there.

    Raises:
        LatchkeyStoreError: when the marker cannot be written.
    """
    path = machine_newer_marker_path(data_dir, host_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to record the machine of host {host_id} as newer at {path}: {e}") from e


def forget_machine_recorded_as_newer(data_dir: Path, host_id: HostId) -> None:
    """Drop the record that ``host_id``'s machine is newer, once a provisioning pass has shown it is not.

    Raises:
        LatchkeyStoreError: when the marker exists but cannot be removed.
    """
    path = machine_newer_marker_path(data_dir, host_id)
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to drop the newer-machine record of host {host_id} at {path}: {e}") from e


def machine_keeps_gateway_marker_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path of the marker recording ``host_id``'s machine as one no pass moves to the doorway."""
    return machine_store_dir(data_dir, host_id) / _MACHINE_KEEPS_GATEWAY_MARKER_FILENAME


def is_machine_recorded_as_keeping_gateway(data_dir: Path, host_id: HostId) -> bool:
    """Whether ``host_id``'s machine is recorded as keeping the ``mngr-latchkey`` package's gateway for good.

    Such a machine's container reaches its gateway over the reverse tunnel,
    which the doorway does not have, so its agents take the doorway only by
    being recreated.
    """
    return machine_keeps_gateway_marker_path(data_dir, host_id).is_file()


def record_machine_as_keeping_gateway(data_dir: Path, host_id: HostId) -> None:
    """Record that a provisioning pass refused to move ``host_id``'s machine to the doorway.

    Creates the host's directory when this computer has none for it, and puts
    nothing else there.

    Raises:
        LatchkeyStoreError: when the marker cannot be written.
    """
    path = machine_keeps_gateway_marker_path(data_dir, host_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to record the machine of host {host_id} as keeping its gateway at {path}: {e}"
        ) from e


def forget_machine_recorded_as_keeping_gateway(data_dir: Path, host_id: HostId) -> None:
    """Drop the record that ``host_id``'s machine keeps its gateway, a pass having found it running the doorway.

    Raises:
        LatchkeyStoreError: when the marker exists but cannot be removed.
    """
    path = machine_keeps_gateway_marker_path(data_dir, host_id)
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to drop the record of host {host_id}'s machine as keeping its gateway at {path}: {e}"
        ) from e


def machine_pass_finished_marker_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path of the marker recording a finished provisioning pass on ``host_id``'s machine."""
    return machine_store_dir(data_dir, host_id) / _MACHINE_PASS_FINISHED_MARKER_FILENAME


def is_machine_pass_recorded_as_finished(data_dir: Path, host_id: HostId) -> bool:
    """Whether a provisioning pass from this computer has finished on ``host_id``'s machine.

    Once one has, :func:`is_machine_recorded_as_keeping_gateway` answers for
    the machine; before, a machine that keeps its gateway reads as one that
    does not.
    """
    return machine_pass_finished_marker_path(data_dir, host_id).is_file()


def record_machine_pass_as_finished(data_dir: Path, host_id: HostId) -> None:
    """Record that a provisioning pass from this computer has finished on ``host_id``'s machine.

    Raises:
        LatchkeyStoreError: when the marker cannot be written.
    """
    path = machine_pass_finished_marker_path(data_dir, host_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to record a finished provisioning pass of host {host_id} at {path}: {e}"
        ) from e


def generate_machine_encryption_key() -> SecretStr:
    """Mint a fresh key for a machine's own credential store."""
    return SecretStr(secrets.token_urlsafe(_MACHINE_KEY_BYTES))


def store_machine_encryption_key(data_dir: Path, host_id: HostId, key: SecretStr) -> None:
    """Record the key ``host_id``'s machine keeps its own store under.

    A mirror of the machine's own copy, and what a machine that lost its own
    is handed back. It follows the machine, not the other way around --
    provisioning rewrites it whenever the machine turns out to hold a key
    another of the user's computers gave it.

    Raises:
        LatchkeyStoreError: when the key cannot be written.
    """
    _write_machine_secret(machine_key_path(data_dir, host_id), key.get_secret_value(), "machine encryption key")


def _read_machine_secret(path: Path, description: str) -> str | None:
    """Return the stripped content of one recorded machine secret, or ``None`` when it is not recorded.

    An empty file reads as not recorded: a truncated record is no more usable
    than an absent one, and answering with an empty secret would hand it to a
    gateway (or encrypt a transfer under it) as though it were real.
    """
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to read the {description} at {path}: {e}") from e


def _write_machine_secret(path: Path, value: str, description: str) -> None:
    """Record one machine secret, owner-readable only."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, value)
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to store the {description} at {path}: {e}") from e


def materialize_machine_store(latchkey_directory: Path, data_dir: Path, host_id: HostId) -> Path:
    """Create (or repair) ``host_id``'s machine store and return its directory.

    Idempotent: an already-materialized store is left as it is, a link that
    points somewhere else is re-pointed, and the store's config is rebuilt
    around the custom services it names (see :func:`_materialize_config`).
    Materializing does *not* create the credential store -- a machine store
    with no credentials yet is the ordinary state of a machine nobody has
    connected anything to -- but it does give the directory a format stamp, so
    which format a store here would be read as is settled before there is one.

    The desktop's encryption key is created if it does not exist yet, so the
    link never dangles: a dangling key link would make the upstream CLI mint a
    *second* key inside the machine store and quietly encrypt its credentials
    with a key nothing else uses. The desktop's plugins directory is created
    for the same reason, so latchkey finds a directory behind the link before
    the first plugin is installed into it.

    Raises:
        LatchkeyStoreError: when a shared name is occupied by something other
            than a link (which would mean an independent copy of state that is
            supposed to be shared, so it is reported rather than deleted), or when the
            directory or a link cannot be created.
    """
    load_or_create_encryption_key(latchkey_directory)
    store_dir = machine_store_dir(data_dir, host_id)
    try:
        store_dir.mkdir(parents=True, exist_ok=True)
        store_dir.chmod(_MACHINE_STORE_DIR_MODE)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to create the machine store at {store_dir}: {e}") from e
    try:
        plugins_dir(latchkey_directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to create the desktop's plugins directory at {plugins_dir(latchkey_directory)}: {e}"
        ) from e

    for filename in SHARED_WITH_DESKTOP_FILENAMES:
        _link(store_dir / filename, latchkey_directory / filename)
    _materialize_config(latchkey_directory, store_dir)
    _seed_data_format_stamp(latchkey_directory, store_dir)
    # The upstream CLI reads a directory's policy from ``permissions.json``,
    # while this plugin's canonical per-host file keeps its own name; linking
    # them means a bare ``latchkey`` run against a machine store enforces
    # exactly what that host's agents are held to.
    _link(store_dir / PERMISSIONS_CONFIG_FILENAME, permissions_path_for_host(data_dir, host_id))
    return store_dir


def materialize_store_sharing_desktop_session(
    latchkey_directory: Path, store_dir: Path, custom_service_entries: Mapping[str, JsonValue]
) -> None:
    """Create ``store_dir`` as a latchkey directory that shares the desktop's browser session, key and plugins.

    What a machine store shares with the desktop, without anything of a host:
    no policy, no credential store, and a config that is the desktop's with
    ``custom_service_entries`` as its custom services. For a directory that
    lives as long as one browser sign-in (see
    :mod:`imbue.mngr_latchkey.remote.sign_in_store`).

    Raises:
        LatchkeyStoreError: when ``store_dir`` exists already, or the
            directory, a link or the config cannot be made.
    """
    load_or_create_encryption_key(latchkey_directory)
    try:
        store_dir.mkdir(parents=True, exist_ok=False)
        store_dir.chmod(_MACHINE_STORE_DIR_MODE)
        plugins_dir(latchkey_directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to create the latchkey directory at {store_dir}: {e}") from e
    for filename in SHARED_WITH_DESKTOP_FILENAMES:
        _link(store_dir / filename, latchkey_directory / filename)
    write_machine_store_config(latchkey_directory, store_dir, custom_service_entries)
    _seed_data_format_stamp(latchkey_directory, store_dir)


def latchkey_for_machine(latchkey: Latchkey, data_dir: Path, host_id: HostId) -> Latchkey:
    """Return a :class:`Latchkey` bound to ``host_id``'s machine store.

    The narrow use of a machine store: reading and writing *that machine's*
    credentials, and reading the custom services registered on it. Never hand
    the result to :meth:`Latchkey.initialize` or to anything that reads
    :attr:`Latchkey.plugin_data_dir` -- under a machine store that resolves to
    a nested ``mngr_latchkey/`` of its own. Pass the desktop's
    :class:`Latchkey` for those.

    Raises:
        LatchkeyStoreError: when the machine store cannot be materialized.
    """
    store_dir = materialize_machine_store(latchkey.latchkey_directory, data_dir, host_id)
    return Latchkey(latchkey_directory=store_dir, latchkey_binary=latchkey.latchkey_binary)


def write_machine_credentials(store_dir: Path, content: bytes, data_format_version: str) -> None:
    """Replace the machine store's credential mirror and its format stamp.

    The stamp is written first, for the same reason the VPS sync writes it
    first: a stamp older than the store it describes makes the upstream CLI
    "migrate" an already-current store and corrupt it, while the reverse
    ordering only leaves the mirror unreadable until the next write.

    Raises:
        LatchkeyStoreError: when either write fails.
    """
    try:
        atomic_write(store_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME, data_format_version)
        atomic_write_bytes(store_dir / CREDENTIALS_STORE_FILENAME, content)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to write the credential mirror in {store_dir}: {e}") from e


def clear_machine_credentials(store_dir: Path) -> None:
    """Remove the machine store's credential mirror, leaving the store itself.

    Used when the machine holds nothing at all, so that "no credentials" is
    represented the same way locally as it is on the machine itself, rather than
    by a mirror nobody updated.

    Raises:
        LatchkeyStoreError: when the mirror exists but cannot be removed.
    """
    try:
        (store_dir / CREDENTIALS_STORE_FILENAME).unlink(missing_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to clear the credential mirror in {store_dir}: {e}") from e


def write_machine_store_config(
    latchkey_directory: Path, store_dir: Path, custom_service_entries: Mapping[str, JsonValue]
) -> bool:
    """Make the machine store's ``config.json`` the desktop's settings plus ``custom_service_entries``.

    What a registration, a deregistration, and an adopt of what the machine
    holds all come down to (see :func:`~imbue.mngr_latchkey.core.build_config_with_custom_services`).
    Written only when it differs, so an unchanged set costs nothing; returns
    whether it was written, which is what tells a caller the catalog the
    desktop gateway validates against has to be refreshed.

    Raises:
        LatchkeyStoreError: when the desktop's config is not one the store's
            can be built from, or the store's cannot be written.
    """
    desktop_config_path = latchkey_directory / CONFIG_FILENAME
    config_path = store_dir / CONFIG_FILENAME
    try:
        desktop_config = desktop_config_path.read_text(encoding="utf-8") if desktop_config_path.is_file() else None
        content = build_config_with_custom_services(desktop_config, custom_service_entries)
        if config_path.is_file() and config_path.read_text(encoding="utf-8") == content:
            return False
        atomic_write(config_path, content)
    except (OSError, LatchkeyError) as e:
        raise LatchkeyStoreError(
            f"Failed to write the latchkey config of the machine store at {store_dir}: {e}"
        ) from e
    return True


def _materialize_config(latchkey_directory: Path, store_dir: Path) -> None:
    """Give the machine store a ``config.json`` of its own, kept current with the desktop's settings.

    Rebuilt on every materialization around the custom services the store
    already names, so a browser or keyring setting that changed in the
    desktop's file reaches the store, and a service registered on the machine
    is kept. A store that has none yet starts with none: what the machine
    holds is adopted on the next read of it.

    CLEANUP: drop the symlink branch once no machine store from a build that
    shared the desktop's config by link remains. Such a link resolves to the
    desktop's file, so the store starts with the custom services this computer
    registered -- which the machine was handed as a snapshot by every connect
    those builds made, so it is what the machine holds too.

    Raises:
        LatchkeyStoreError: when the config cannot be built or written.
    """
    config_path = store_dir / CONFIG_FILENAME
    entries = custom_service_registration_entries(store_dir) if config_path.is_file() else {}
    if config_path.is_symlink():
        try:
            config_path.unlink()
        except OSError as e:
            raise LatchkeyStoreError(f"Failed to replace the shared config link at {config_path}: {e}") from e
    write_machine_store_config(latchkey_directory, store_dir, entries)


def _seed_data_format_stamp(latchkey_directory: Path, store_dir: Path) -> None:
    """Give a stampless machine store the desktop's format stamp.

    The stamp records which format the store in this directory is in, so it
    belongs to the store and travels with it (a transfer writes both). A
    directory that has never held one starts from the format the desktop CLI
    writes, which is what produces anything that lands here.

    Raises:
        LatchkeyStoreError: when the stamp cannot be copied.
    """
    stamp_path = store_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME
    desktop_stamp_path = latchkey_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME
    if stamp_path.exists() or not desktop_stamp_path.is_file():
        return
    try:
        atomic_write(stamp_path, desktop_stamp_path.read_text())
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to seed the data-format stamp in {store_dir}: {e}") from e


def _link(link_path: Path, target_path: Path) -> None:
    """Point ``link_path`` at ``target_path`` with a relative symlink, idempotently."""
    relative_target = os.path.relpath(target_path, link_path.parent)
    is_existing_link = link_path.is_symlink()
    if not is_existing_link and link_path.exists():
        raise LatchkeyStoreError(
            f"Refusing to share {link_path} with {target_path}: something other than a link is already there. "
            "It holds state that is meant to be shared with the desktop's latchkey directory; "
            "move it aside to adopt the shared copy."
        )
    if is_existing_link:
        if os.readlink(link_path) == relative_target:
            return
        # Pointed somewhere else: re-point it rather than leave a machine store
        # reading state that is not the desktop's.
        link_path.unlink()
    try:
        link_path.symlink_to(relative_target)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to link {link_path} to {target_path}: {e}") from e
