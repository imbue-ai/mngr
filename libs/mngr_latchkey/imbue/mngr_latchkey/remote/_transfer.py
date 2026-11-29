"""Moving credential material between this computer and a machine's own store.

The machine keeps its store under its own key, and the desktop keeps every
machine store under the desktop's, so every transfer re-encrypts at the
boundary -- always here, with the copy of the machine's key this computer
records anyway: a store read back from the machine arrives as the machine holds
it and is re-encrypted for the desktop here, and a bundle heading to the
machine is re-encrypted with the machine's key here. The desktop's own key
never leaves this computer.

Everything this computer *pushes* to a machine -- a connect (with the config
snapshot that registers a custom service the credential needs the gateway to
have), a disconnect (with the config snapshot that deregisters a custom
service whose last account it takes away), a config snapshot alone (which
registers or deregisters a custom service), a permissions snapshot (alone, or
with a desktop egress rules snapshot), or a permission grant (a connect and a
snapshot together) -- is one
:class:`~imbue.mngr_latchkey.remote._machine.RemoteStateUpdate`
applied by the machine's ``mngr-latchkey apply-state`` in a single remote
command, and reading a machine back (:func:`fetch_machine_state`) is one
``mngr-latchkey read-state``. So an exchange costs one round trip, whatever it
is, and opening a host's Permissions tab costs one rather than one per
file.

A push of the policy replaces the machine's whole, so it has to have been
edited from the policy the machine holds. A read, and every push, answers with
the machine's fingerprint of that policy; a push that hands the fingerprint
back is installed only while the machine still holds the same, and raises
:class:`~imbue.mngr_latchkey.remote.errors.MachinePolicyChangedError` when it
does not, so an edit made on a copy the machine has moved on from costs a
refusal rather than what the machine gained.

A push that brings credential material carries the key this computer recorded
for the machine, and the machine refuses it if it is running under another one
(re-keyed from another computer), rather than being handed a store its gateway
could not read.
"""

import tempfile
from collections.abc import Mapping
from pathlib import Path

from pydantic import Field
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import EncryptedCredentialStore
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.core import materialize_bundled_extensions
from imbue.mngr_latchkey.core import registered_services_from_config_text
from imbue.mngr_latchkey.custom_services import readable_custom_service_entries
from imbue.mngr_latchkey.desktop_egress import DesktopEgressError
from imbue.mngr_latchkey.desktop_egress import parse_desktop_egress_rules
from imbue.mngr_latchkey.encryption_key import LatchkeyEncryptionKeyPermissionError
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.primitives import MachinePolicyFingerprint
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._machine import RemoteCredentialClear
from imbue.mngr_latchkey.remote._machine import RemoteCredentialMerge
from imbue.mngr_latchkey.remote._machine import RemoteStateRequest
from imbue.mngr_latchkey.remote._machine import RemoteStateUpdate
from imbue.mngr_latchkey.remote._machine import apply_remote_state
from imbue.mngr_latchkey.remote._machine import read_remote_state
from imbue.mngr_latchkey.remote._mirror import clear_machine_credentials
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote._mirror import write_machine_credentials
from imbue.mngr_latchkey.remote._mirror import write_machine_store_config
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.store import load_permissions_from_text
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import read_permissions_format_version
from imbue.mngr_latchkey.store import write_permissions_format_version


class FetchedMachineState(FrozenModel):
    """Everything a machine holds that this computer shows or edits, as of one read."""

    credentials: bytes | None = Field(
        description="The machine's store as this computer can read it, or ``None`` when it holds nothing yet."
    )
    data_format_version: str = Field(
        default="", description="The format stamp the store came with; empty exactly when there is no store."
    )
    permissions_json: str | None = Field(
        description=(
            "The policy the machine's gateway enforces, or ``None`` when it has none yet, and when its doorway "
            "keeps the policy as the machine's own, which a read is not answered."
        )
    )
    desktop_egress_rules_json: str | None = Field(
        description="The desktop egress rules the machine's router reads, or ``None`` when it has no rules file."
    )
    permissions_format_version: PermissionsFormatVersion = Field(
        description="The format the machine's policy is written in; 0 when never stamped."
    )
    policy_fingerprint: MachinePolicyFingerprint | None = Field(
        description=(
            "What the machine says identifies the policy, the rules and the format it holds, for a push made "
            "from them to hand back; ``None`` when its package does not say."
        ),
    )
    custom_service_registrations: Mapping[str, JsonValue] = Field(
        description=(
            "The custom services registered on the machine, as the ``registeredServices`` entries of its config "
            "that this build can make sense of; empty when it has no config."
        )
    )
    operations: frozenset[str] = Field(
        default_factory=frozenset,
        description="The owner operations the machine named, by name; empty when its software names none.",
    )


class FetchedMachineConfig(FrozenModel):
    """A machine's config as of one read, with what the same read said of the machine's software."""

    config_json: str | None = Field(description="The machine's ``config.json``, or ``None`` when it has none.")
    operations: frozenset[str] = Field(
        description="The owner operations the machine named, by name; empty when its software names none."
    )


def fetch_machine_state(host: OuterHostInterface, latchkey: Latchkey, host_id: HostId) -> FetchedMachineState:
    """Read what a machine holds -- its credentials, its policy, its desktop egress rules and its custom services -- in one round trip.

    Deliberately does not write anything here: the caller decides what to adopt
    (see :func:`adopt_machine_credentials`), and a read that lands over this
    computer's copies before the caller has looked at them would erase the
    comparison it came to make.

    A machine with no store yet (nothing has ever been connected for it), with
    no policy yet (nothing has provisioned it), or with no desktop egress rules
    file (its gateway has not run since a build that creates one) reports those
    as ``None`` rather than as an error. A policy with no rules is reported as
    it is, but means the same as none (see :func:`is_policy_provisioned`).

    The store arrives as the machine holds it and is re-encrypted for the
    desktop here, under the key the machine reports keeping it under.

    Raises:
        RemoteGatewayError: when the machine cannot produce its store, or what
            it produced cannot be read.
    """
    request = RemoteStateRequest(is_credential_store_included=True)
    with log_span("Reading the latchkey state of host {} from VPS {}", host_id, host.get_name()):
        state = read_remote_state(host, request, host_id)
    store = (
        _reencrypt_machine_store_for_desktop(latchkey, host_id, state.credential_store, state.encryption_key)
        if state.credential_store is not None
        else None
    )
    return FetchedMachineState(
        credentials=store.content if store is not None else None,
        data_format_version=store.data_format_version if store is not None else "",
        permissions_json=state.permissions_json,
        desktop_egress_rules_json=state.desktop_egress_rules_json,
        permissions_format_version=state.permissions_format_version,
        policy_fingerprint=state.policy_fingerprint,
        custom_service_registrations=custom_service_registrations_of_config(state.config_json, host_id),
        operations=state.operations,
    )


def fetch_machine_config(host: OuterHostInterface, host_id: HostId) -> FetchedMachineConfig:
    """Read the machine's ``config.json`` as it stands, in one round trip.

    What a push that changes the machine's custom-service set reads first: the
    snapshot it installs is this file with one entry added or removed, so a
    service another of the user's computers registered since this computer
    last looked is kept. The read brings back no credential store, so it needs
    no key and no re-encryption.

    Raises:
        RemoteGatewayError: when the machine cannot be read.
    """
    with log_span("Reading the latchkey config of host {} from VPS {}", host_id, host.get_name()):
        state = read_remote_state(host, RemoteStateRequest(), host_id)
    return FetchedMachineConfig(config_json=state.config_json, operations=state.operations)


def custom_service_registrations_of_config(config_json: str | None, host_id: HostId) -> dict[str, JsonValue]:
    """The custom services a machine's config registers, as this build reads them; empty for a machine with none."""
    if config_json is None:
        return {}
    return readable_custom_service_entries(
        registered_services_from_config_text(config_json, f"the machine of host {host_id}")
    )


def _reencrypt_machine_store_for_desktop(
    latchkey: Latchkey,
    host_id: HostId,
    machine_store: EncryptedCredentialStore,
    machine_running_key: SecretStr | None,
) -> EncryptedCredentialStore | None:
    """Re-encrypt the store a machine answered with under the desktop's key; ``None`` when it holds nothing.

    Raises:
        RemoteGatewayError: when the machine reported no key to read its store
            under, or the store cannot be re-encrypted.
    """
    if machine_running_key is None:
        raise RemoteGatewayError(
            f"Failed to read the credentials of host {host_id}: the machine answered with its store but not with "
            "the key it is written under"
        )
    desktop_key = _desktop_encryption_key(latchkey)
    with log_span("Re-encrypting the credentials of host {} for this computer", host_id):
        try:
            return latchkey.reencrypt_foreign_store(
                machine_store, store_key=machine_running_key, destination_key=desktop_key
            )
        except LatchkeyError as e:
            raise RemoteGatewayError(f"Failed to re-encrypt the credentials of host {host_id} here: {e}") from e


def is_policy_provisioned(host_id: HostId, permissions_json: str) -> bool:
    """Whether ``permissions_json`` -- a machine's answer, or this computer's copy -- is a policy something has provisioned.

    A policy with no rules is not one, any more than no file is: a managed
    host's policy always carries its baseline rules, so a machine answering
    with none holds the restrictive default a provisioning pass handed it
    before this computer had a policy for it -- a gateway denying every
    request, exactly as a gateway with no file at all should not be left
    permitting every one. Both read as "nothing has provisioned this yet": a
    copy here is seeded over them rather than erased by them.

    Raises:
        RemoteGatewayError: when the policy is not one this build can read.
    """
    try:
        return len(load_permissions_from_text(permissions_json).rules) > 0
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(f"Host {host_id} has a permissions file this build cannot read: {e}") from e


def adopt_machine_credentials(latchkey: Latchkey, host_id: HostId, fetched: FetchedMachineState) -> None:
    """Make the machine store say exactly what the machine holds."""
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    store_dir = machine_store_dir(data_dir, host_id)
    if fetched.credentials is None:
        clear_machine_credentials(store_dir)
    else:
        write_machine_credentials(store_dir, fetched.credentials, fetched.data_format_version)


def adopt_machine_custom_services(
    latchkey: Latchkey, host_id: HostId, custom_service_registrations: Mapping[str, JsonValue]
) -> None:
    """Take the custom services the machine registers as the ones its machine store names.

    How a second computer learns which custom services the first one created
    on a machine, and how this one learns of a service another computer
    deregistered. The machine's set is adopted outright, for the reason its
    policy is (see :func:`adopt_machine_permissions`): any of the user's
    computers may have registered or deregistered one. When the store's config
    changes, the desktop gateway's catalog is refreshed with it, so the
    requests the machine's gateway forwards here validate against the services
    that machine actually has.

    Raises:
        LatchkeyStoreError: when the store's config cannot be rebuilt.
    """
    store_dir = machine_store_dir(plugin_data_dir(latchkey.latchkey_directory), host_id)
    try:
        is_changed = write_machine_store_config(latchkey.latchkey_directory, store_dir, custom_service_registrations)
    except LatchkeyStoreError as e:
        raise LatchkeyStoreError(f"Failed to adopt the custom services of host {host_id}: {e}") from e
    if is_changed:
        materialize_bundled_extensions(latchkey.latchkey_directory)


def adopt_machine_permissions(latchkey_directory: Path, host_id: HostId, permissions_json: str) -> None:
    """Take the machine's policy as this computer's copy of it.

    How a second computer learns what the first one granted, and how this one
    catches up on anything granted while it was not running. Validated before it
    is stored -- a policy this build cannot read must not become this computer's
    copy -- and written only when it actually differs, so an unchanged policy
    costs nothing.

    Raises:
        RemoteGatewayError: when the policy is not one this build understands.
        LatchkeyStoreError: when it cannot be stored here.
    """
    try:
        load_permissions_from_text(permissions_json)
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(
            f"The machine of host {host_id} holds a permissions file this build cannot read: {e}"
        ) from e
    local_path = permissions_path_for_host(plugin_data_dir(latchkey_directory), host_id)
    try:
        if not local_path.is_file() or local_path.read_text() != permissions_json:
            atomic_write(local_path, permissions_json)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to store the permissions of host {host_id} at {local_path}: {e}") from e


def adopt_machine_permissions_format_version(
    latchkey_directory: Path, host_id: HostId, permissions_format_version: PermissionsFormatVersion
) -> None:
    """Take the format version the machine stamps its policy with as the stamp on the copy here.

    Adopted right after the policy it describes, so the copy here says which
    format it is in -- which is what decides whether a migration has to run
    on it (see :mod:`imbue.mngr_latchkey.migrations.runner`). Written only
    when it differs, so an unchanged stamp costs nothing.

    Raises:
        LatchkeyStoreError: when the stamp here cannot be read or written.
    """
    data_dir = plugin_data_dir(latchkey_directory)
    try:
        if read_permissions_format_version(data_dir, host_id) != permissions_format_version:
            write_permissions_format_version(data_dir, host_id, permissions_format_version)
    except LatchkeyStoreError as e:
        raise LatchkeyStoreError(f"Failed to adopt the permissions format version of host {host_id}: {e}") from e


def adopt_machine_desktop_egress_rules(
    latchkey_directory: Path, host_id: HostId, desktop_egress_rules_json: str | None
) -> None:
    """Take the machine's desktop egress rules as this computer's copy of them.

    The machine always wins, for the reason its policy does (see
    :func:`adopt_machine_permissions`): another of the user's computers may
    have changed the rules. ``None`` means the machine has no rules file, and
    removes the copy here, so this computer never shows rules the machine does
    not have. Text is validated before it is stored and written only when it
    actually differs, so unchanged rules cost nothing.

    Raises:
        RemoteGatewayError: when the rules are not ones this build
            understands.
        LatchkeyStoreError: when the copy here cannot be stored or removed.
    """
    local_path = desktop_egress_rules_path_for_host(plugin_data_dir(latchkey_directory), host_id)
    if desktop_egress_rules_json is None:
        try:
            local_path.unlink(missing_ok=True)
        except OSError as e:
            raise LatchkeyStoreError(
                f"Failed to remove the desktop egress rules of host {host_id} at {local_path}: {e}"
            ) from e
        return
    try:
        parse_desktop_egress_rules(desktop_egress_rules_json)
    except DesktopEgressError as e:
        raise RemoteGatewayError(
            f"The machine of host {host_id} holds a desktop egress rules file this build cannot read: {e}"
        ) from e
    try:
        if not local_path.is_file() or local_path.read_text() != desktop_egress_rules_json:
            atomic_write(local_path, desktop_egress_rules_json)
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to store the desktop egress rules of host {host_id} at {local_path}: {e}"
        ) from e


def push_credentials(
    host: OuterHostInterface,
    machine_latchkey: Latchkey,
    host_id: HostId,
    service_name: str,
    account: str,
    machine_key: SecretStr,
    config_json: str | None = None,
) -> None:
    """Add one service's credentials -- one account of it, when named -- to the machine's own store, in one round trip.

    Merged rather than written over: the machine's store is its own, and the
    accounts already in it -- with whatever its gateway has refreshed since --
    must survive gaining a new one. The bundle is re-encrypted with the
    machine's key here, so what crosses the wire is readable only by the
    machine it is for, and the merge on the far side reuses that same key.

    What the merge takes is decided by the flags on the merge itself, not by
    what happens to be in the bundle: the ``--services`` the machine is told to
    take is the only one it takes, and with ``--account`` it takes only that
    account of it, leaving the service's other accounts on the machine exactly
    as they were. That matters because the source of a wider merge would be
    this computer's copy, which is only as fresh as the last time it was read
    -- writing a stale copy of a service (or of a sibling account) the machine
    has since refreshed would hand back a refresh token the machine already
    rotated away.

    An empty ``account`` hands over the whole service (every account the
    machine store holds for it), which is what requests recorded before
    account-scoping existed mean -- and there is no other way to say "the
    unnamed default account", which is stored under the empty string.

    ``config_json``, when given, is the machine's ``config.json`` as the
    connect should leave it -- the file the machine was just read to hold, with
    the custom service the credential belongs to registered -- installed ahead
    of the credential: a gateway with no entry for a service cannot route a
    request to it, so a credential for a service the machine's config does not
    name would be one it could never use.

    Raises:
        RemoteGatewayError: when the bundle cannot be built, or the machine
            refuses or fails the update.
    """
    with log_span("Adding {} to the credentials of host {} on VPS {}", service_name, host_id, host.get_name()):
        apply_remote_state(
            host,
            RemoteStateUpdate(
                encryption_key=machine_key,
                config_json=config_json,
                credential_merge=_merge_of(machine_latchkey, host_id, service_name, account, machine_key),
            ),
            host_id,
        )


def push_credentials_with_permissions(
    host: OuterHostInterface,
    machine_latchkey: Latchkey,
    host_id: HostId,
    service_name: str,
    account: str,
    machine_key: SecretStr,
    permissions_json: str,
    permissions_format_version: PermissionsFormatVersion,
    # As for :func:`push_permissions_snapshot`.
    expected_policy_fingerprint: MachinePolicyFingerprint | None,
    config_json: str | None = None,
    # the machine's fingerprint of the policy it holds afterwards, or ``None`` when its package gives none
) -> MachinePolicyFingerprint | None:
    """Add one account to the machine's store and make ``permissions_json`` its policy, in one round trip.

    What a permission grant asks for: both halves land under one ``set -e``,
    credential first, so the policy is never enforceable before the credential
    it rides on is there, and neither half is reported done without the other.
    ``config_json`` lands ahead of both (see :func:`push_credentials`), and
    ``permissions_format_version`` -- the format the snapshot is written in --
    after the policy (see :func:`push_permissions_snapshot`).
    ``expected_policy_fingerprint`` makes the whole grant conditional, the
    credential included.

    Raises:
        MachinePolicyChangedError: when the machine's policy no longer has
            ``expected_policy_fingerprint``. Neither half was applied.
        RemoteGatewayError: when the snapshot is not one this build can read,
            the bundle cannot be built, or the machine refuses or fails the
            update.
    """
    _validate_permissions_snapshot(host_id, permissions_json)
    with log_span(
        "Adding {} to the credentials of host {} and applying its permissions on VPS {}",
        service_name,
        host_id,
        host.get_name(),
    ):
        return apply_remote_state(
            host,
            RemoteStateUpdate(
                encryption_key=machine_key,
                config_json=config_json,
                credential_merge=_merge_of(machine_latchkey, host_id, service_name, account, machine_key),
                permissions_json=permissions_json,
                permissions_format_version=permissions_format_version,
                expected_policy_fingerprint=expected_policy_fingerprint,
            ),
            host_id,
        )


def clear_remote_credentials(
    host: OuterHostInterface,
    host_id: HostId,
    service_name: str,
    account: str,
    # The machine's ``config.json`` as the clear should leave it, when the account was a custom service's last;
    # ``None`` leaves the machine's config as it is.
    config_json: str | None,
) -> None:
    """Clear one account of one service from the machine's own credential store, in one round trip.

    How a disconnection reaches a machine: the credential is the machine's, so
    the desktop cannot simply stop shipping it -- it has to be taken away. The
    clear rewrites the machine's store, so it runs under the key the machine
    keeps that store under -- whichever that is. It carries no key of its own:
    refusing a machine re-keyed from another computer would leave a credential
    the user signed out of sitting on it, which is the one outcome a sign-out
    must not have.

    A custom service whose last account this takes away is deregistered in the
    same command, by ``config_json`` -- the machine's config as it was just
    read, without the service -- so the machine's gateway stops naming a
    service nothing is connected to, and the next request for its origin
    creates it afresh.

    Raises:
        RemoteGatewayError: when the machine refuses or fails the update.
    """
    with log_span("Disconnecting {} of host {} from VPS {}", service_name, host_id, host.get_name()):
        apply_remote_state(
            host,
            RemoteStateUpdate(
                config_json=config_json,
                credential_clear=RemoteCredentialClear(service_name=service_name, account=account),
            ),
            host_id,
        )


def push_config(host: OuterHostInterface, host_id: HostId, config_json: str) -> None:
    """Make ``config_json`` the ``config.json`` of ``host_id``'s machine, in one round trip, and change nothing else.

    How a custom service is registered or deregistered on a machine apart
    from any credential: ``config_json`` is the machine's config as it was
    just read, with the one entry added or removed. It carries no key,
    because a config is not encrypted.

    Raises:
        RemoteGatewayError: when the machine refuses or fails the update.
    """
    with log_span("Installing the latchkey config of host {} on VPS {}", host_id, host.get_name()):
        apply_remote_state(host, RemoteStateUpdate(config_json=config_json), host_id)


def push_permissions_snapshot(
    host: OuterHostInterface,
    host_id: HostId,
    permissions_json: str,
    permissions_format_version: PermissionsFormatVersion,
    # The machine's fingerprint of the policy the snapshot was edited from; ``None`` installs it over whatever
    # the machine holds.
    expected_policy_fingerprint: MachinePolicyFingerprint | None,
    # the machine's fingerprint of the policy it holds afterwards, or ``None`` when its package gives none
) -> MachinePolicyFingerprint | None:
    """Make ``permissions_json`` the policy ``host_id``'s machine enforces, in one round trip.

    How a permissions edit made on this computer reaches the machine: as a full
    snapshot of the canonical per-host file, pushed the moment the edit is
    made. Validated before it is written -- a snapshot this build cannot parse
    must not become a machine's policy -- and installed atomically, so the
    gateway never reads a half-written file.

    ``permissions_format_version`` is the format the snapshot is written in --
    the stamp on the copy it was taken from -- and lands on the machine after
    the policy, so the machine's stamp never runs ahead of its data (see
    :mod:`imbue.mngr_latchkey.migrations.runner`).

    It carries no key: a policy is not encrypted, so it is applied to a
    machine whatever key that machine is running under.

    A snapshot replaces the machine's policy whole, so it must have been
    edited from the policy the machine holds. ``expected_policy_fingerprint``
    has the machine check that in the same command, in place of a read before
    the edit: a machine holding another policy installs nothing.

    Raises:
        MachinePolicyChangedError: when the machine's policy no longer has
            ``expected_policy_fingerprint``. Nothing was installed.
        RemoteGatewayError: when the snapshot is not a policy this build can
            read, or the machine refuses or fails the update.
    """
    _validate_permissions_snapshot(host_id, permissions_json)
    with log_span("Applying a permissions snapshot for host {} to VPS {}", host_id, host.get_name()):
        return apply_remote_state(
            host,
            RemoteStateUpdate(
                permissions_json=permissions_json,
                permissions_format_version=permissions_format_version,
                expected_policy_fingerprint=expected_policy_fingerprint,
            ),
            host_id,
        )


def push_permissions_and_desktop_egress_rules(
    host: OuterHostInterface,
    host_id: HostId,
    permissions_json: str,
    desktop_egress_rules_json: str,
    permissions_format_version: PermissionsFormatVersion,
    # As for :func:`push_permissions_snapshot`.
    expected_policy_fingerprint: MachinePolicyFingerprint | None,
    # the machine's fingerprint of the policy it holds afterwards, or ``None`` when its package gives none
) -> MachinePolicyFingerprint | None:
    """Make both snapshots what ``host_id``'s machine holds -- its policy and its desktop egress rules -- in one round trip.

    How turning desktop egress on or off for a service reaches the machine: the
    policy carries the device-gated rule and the rules file carries the routing,
    and they change together. Both are validated before anything is sent, and
    each is installed atomically, with ``permissions_format_version`` -- the
    format the policy is written in -- after them. Like
    :func:`push_permissions_snapshot`, this carries no key, because neither
    file is encrypted, and ``expected_policy_fingerprint`` makes it conditional
    the same way.

    Raises:
        MachinePolicyChangedError: when the machine's policy no longer has
            ``expected_policy_fingerprint``. Nothing was installed.
        RemoteGatewayError: when either snapshot is not one this build can
            read, or the machine refuses or fails the update.
    """
    _validate_permissions_snapshot(host_id, permissions_json)
    _validate_desktop_egress_rules_snapshot(host_id, desktop_egress_rules_json)
    with log_span(
        "Applying a permissions snapshot and desktop egress rules for host {} to VPS {}", host_id, host.get_name()
    ):
        return apply_remote_state(
            host,
            RemoteStateUpdate(
                permissions_json=permissions_json,
                desktop_egress_rules_json=desktop_egress_rules_json,
                permissions_format_version=permissions_format_version,
                expected_policy_fingerprint=expected_policy_fingerprint,
            ),
            host_id,
        )


def _merge_of(
    machine_latchkey: Latchkey,
    host_id: HostId,
    service_name: str,
    account: str,
    machine_key: SecretStr,
) -> RemoteCredentialMerge:
    """Build the merge a connect carries: the machine's own store, filtered and re-encrypted for it."""
    return RemoteCredentialMerge(
        service_name=service_name,
        account=account,
        bundle=_export_credentials(
            machine_latchkey, host_id, service_name, destination_key=machine_key, account=account or None
        ),
        data_format_version=_read_upstream_data_format_stamp(machine_latchkey.latchkey_directory),
    )


def _validate_permissions_snapshot(host_id: HostId, permissions_json: str) -> None:
    try:
        load_permissions_from_text(permissions_json)
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(f"Refusing to apply an unreadable permissions snapshot to host {host_id}: {e}") from e


def _validate_desktop_egress_rules_snapshot(host_id: HostId, desktop_egress_rules_json: str) -> None:
    try:
        parse_desktop_egress_rules(desktop_egress_rules_json)
    except DesktopEgressError as e:
        raise RemoteGatewayError(f"Refusing to apply unreadable desktop egress rules to host {host_id}: {e}") from e


def _desktop_encryption_key(latchkey: Latchkey) -> SecretStr:
    try:
        return load_or_create_encryption_key(latchkey.latchkey_directory)
    except LatchkeyEncryptionKeyPermissionError as e:
        raise RemoteGatewayError(str(e)) from e


def _read_upstream_data_format_stamp(latchkey_directory: Path) -> str:
    """Return the desktop's upstream latchkey ``data-format-version`` stamp.

    The stamp is guaranteed to exist by the time a transfer reads it: the
    ``latchkey auth re-encrypt`` invocation that produces the bundle runs the
    upstream migrations (and stamps) before doing anything else. A missing or
    unreadable stamp therefore indicates a real problem and raises
    :class:`RemoteGatewayError`.
    """
    stamp_path = latchkey_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME
    try:
        return stamp_path.read_text()
    except OSError as e:
        raise RemoteGatewayError(f"Failed to read the local latchkey data-format stamp at {stamp_path}: {e}") from e


def _export_credentials(
    latchkey: Latchkey,
    host_id: HostId,
    service_name: str,
    *,
    destination_key: SecretStr | None,
    account: str | None,
) -> bytes:
    """Return a credential store holding only ``service_name`` (one account of it, when named).

    Exported into a scratch directory and read back rather than written where it
    is going: ``auth re-encrypt`` refuses a destination that already holds a
    store, and a caller that deleted the old one first would lose it to a failed
    export.

    Raises:
        RemoteGatewayError: when the export or the read-back fails.
    """
    with tempfile.TemporaryDirectory(prefix="mngr-latchkey-creds-") as tmpdir:
        try:
            latchkey.export_credentials_subset(
                Path(tmpdir), {service_name}, destination_key=destination_key, account=account
            )
        except LatchkeyError as e:
            raise RemoteGatewayError(f"Failed to export filtered latchkey credentials for host {host_id}: {e}") from e
        subset_path = Path(tmpdir) / CREDENTIALS_STORE_FILENAME
        try:
            return subset_path.read_bytes()
        except OSError as e:
            raise RemoteGatewayError(f"Failed to read filtered latchkey credentials at {subset_path}: {e}") from e
