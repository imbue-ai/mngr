"""Local replica + sync engine for per-account workspace records.

The connector holds one record per (account, workspace): plaintext metadata (name,
color, provider, location, lifecycle state) plus an opaque secrets blob
encrypted under the account's DEK (see ``dek_store``). This module owns the
Imbue Studio side of that: a per-account on-disk replica (the offline cache and
dirty-queue), record assembly from discovery + the canonical restic env +
best-effort SSH key material, CAS push/pull through the ``mngr imbue_cloud
sync`` CLI, and the post-discovery reconcile (one-shot legacy-association
migration, dirty pushes, metadata refresh, definitively-absent tombstoning).

Association IS record existence: a workspace belongs to the account whose
replica holds an ACTIVE record for it; private workspaces have no record and
nothing about them ever leaves the machine. The settings-page associate /
disassociate operations push synchronously (they require connectivity);
everything else queues via dirty replica rows for the reconcile to push.

A record has other writers than this device (the account's other desktops and
the web client), so nothing here sends this device's copy of a record. Every
write is a change applied to the record as the connector holds it, by the
rules of ``workspace_record_changes``. A dirty row remembers which fields it
changed (``dirty_fields``) and which actions on the encrypted part it owes
(``pending_secrets_actions``), and a push sends those alone.
``apps/minds/frontend/record-rewrite-cases.json`` holds the exchanges with the
connector that this store and the web client's record code are both tested
against.

A change to a workspace's backup credentials is told to the store by the code
that made it (``set_backup_credentials`` after a setup or a change of
destination, ``archive_backup_credentials`` after backups are turned off), and
is never inferred from the env files on this device. The periodic sync only
fills what the record lacks from them.

``mngr`` rotates a host's keys when it adopts the machine and tells nobody, so
for the key and access material alone the periodic sync compares this device's
files with the record. It reads a difference as a change made here only when
the device last agreed with the record on that material and the record has not
changed it since (``access_material_parity_hash``). A file that is missing here
is never read as a change.

Whether a record's encrypted part is written at all follows the account's
key state (``specs/master-password/spec.md``). An account with a master
password seals every record's part under the key that password unwraps. An
account with none seals under its default key, which the connector can
derive, so only the part of an Imbue Cloud record is written for it, and only
once this device has fetched that key in this run of the app. Every write that
carries a part names the key it was sealed under, and the device checks on
every pass that the key it holds is still the account's
(:meth:`WorkspaceRecordStore.reconcile_key_bundle`).

The connector is the one party a master password keeps out, and three rules
keep its own answers from undoing that. A device that knows an account to
have a master password does not follow the connector's answer that it has
none: it keeps its key and seals nothing for the account until the account's
owner has said which it is to be. A part names, inside what is encrypted, the
record it was sealed for (``sealed_blob_binding.py``), and one found on
another record is unreadable. And whether a workspace is on Imbue Cloud is
judged by this device's own discovery where it knows the workspace, since the
record's own field is the connector's to answer; with no master password a
part the sealing rule excludes is not read, and with one no key but the
account's own is tried on a part.

A default key stops being the account's when the connector's secret is
rotated. The connector then seals each part again itself, so this device's
only part is to fetch the key again: when a write is refused for naming the
key it holds, and when a part does not open under it.

An action this device owes to an encrypted part it cannot change (the part
does not open with the account's key, is in a newer format, or is refused by
the connector) stays owed, and is tried again once the record's revision or
the account's key has moved. A write that keeps failing is reported for the
workspace's tile (:meth:`WorkspaceRecordStore.record_write_failures`).

The key a workspace's doorway signs its answers with has two sources. This
computer's doorway's, for a workspace that doorway serves to the web, is asked
for at each write and compared with the record on every pass
(``local_doorway_answer_key_for``). A machine's doorway's is written only as
that doorway reports it (``set_reported_doorway_answer_key``), and never from
a copy kept on this device.

The record is the truth for a workspace's display name and colour. A rename
or a recolour made here writes the record's field (``set_display_name``,
``set_color``), the periodic refresh fills a name or colour only where the
record has none, and ``label_correction_for`` names the labels inside a
machine that have to follow their record.
"""

import hashlib
import json
import shutil
import socket
import threading
import tomllib
from base64 import b64decode
from base64 import b64encode
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from typing import TypeVar
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import encrypt_secrets
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client import dek_store
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env_after_earlier_archives
from imbue.minds.desktop_client.backup_env_store import backup_location_from_env
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import read_archived_envs_by_repository
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import replace_canonical_env
from imbue.minds.desktop_client.backup_env_store import repository_of_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import ConnectionAvailability
from imbue.minds.desktop_client.connections.primitives import IMBUE_CLOUD_PROVIDER_NAME_PREFIX
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import is_connection_instance_name
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_synced_row
from imbue.minds.desktop_client.destroying import has_destroying_marker
from imbue.minds.desktop_client.host_access_material import HostAccessLayout
from imbue.minds.desktop_client.host_access_material import HostAccessMaterial
from imbue.minds.desktop_client.host_access_material import HostAccessPaths
from imbue.minds.desktop_client.host_access_material import collect_host_access_material
from imbue.minds.desktop_client.host_access_material import derive_openssh_public_key_line
from imbue.minds.desktop_client.host_access_material import host_access_paths
from imbue.minds.desktop_client.host_access_material import is_host_access_material_missing_locally
from imbue.minds.desktop_client.host_access_material import materialize_host_access_material
from imbue.minds.desktop_client.host_access_material import read_optional_text
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyNotCurrentCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudLeaseActiveCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudMasterPasswordRequiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudRecordFormatTooNewCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSyncConflictCliError
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeMatchCliInfo
from imbue.minds.desktop_client.sealed_blob_binding import is_record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.workspace_color import normalize_workspace_color
from imbue.minds.desktop_client.workspace_record_changes import AccountKeyState
from imbue.minds.desktop_client.workspace_record_changes import RECORD_TOO_NEW_MESSAGE
from imbue.minds.desktop_client.workspace_record_changes import RecordChange
from imbue.minds.desktop_client.workspace_record_changes import RecordFieldsChange
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsAction
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import RecordWrite
from imbue.minds.desktop_client.workspace_record_changes import RecordWriteOutcome
from imbue.minds.desktop_client.workspace_record_changes import RecordWriteRefusal
from imbue.minds.desktop_client.workspace_record_changes import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_changes import apply_record_change
from imbue.minds.desktop_client.workspace_record_changes import apply_secrets_actions
from imbue.minds.desktop_client.workspace_record_changes import is_record_part_sealable
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import MindError
from imbue.minds.errors import SyncCryptoError
from imbue.minds.errors import WorkspaceRecordLeaseActiveError
from imbue.minds.errors import WorkspaceRecordPayloadTooNewError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.primitives import DeviceId
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import PROVIDER_AUTHORIZATION_ERROR_TYPE_NAMES
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.host_key_store import load_current_host_key_pins
from imbue.mngr.providers.host_key_store import render_pins_as_known_hosts_text
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

_RemovalResultT = TypeVar("_RemovalResultT")

_RECORDS_DIRNAME = "workspace_records"
_LEGACY_ASSOCIATIONS_FILENAME = "workspace_associations.json"
# The pre-associations-file layout: full identity records keyed by user_id,
# each carrying a "workspace_ids" list. Only consulted when the newer
# associations file does not exist (mirroring the retired fallback reader).
_LEGACY_SESSIONS_FILENAME = "sessions.json"
_LEGACY_RETIRED_SUFFIX = ".pre-sync"

RECORD_STATE_ACTIVE = "active"
RECORD_STATE_DESTROYED = "destroyed"

# The revision of the record the connector writes with a machine's lease.
_LEASE_RECORD_REVISION: Final[int] = 1


def is_account_synced_provider(provider_kind: str, connection_store: ConnectionStore | None) -> bool:
    """True for provider instances every device that unlocks the account can reach: the account
    instance (either spelling) and the account-owned connections; false for docker, lima, vultr,
    and the local profile's connections, whose rows stay attributed to their hosting device."""
    if provider_kind.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX):
        return True
    if connection_store is None or not is_connection_instance_name(provider_kind):
        return False
    found = connection_store.find_active_connection_by_instance_name(provider_kind)
    return found is not None and found[0] != LOCAL_PROFILE_USER_ID


# File names inside an imbue_cloud provider instance's per-host state dir
# (``providers/imbue_cloud/<instance>/hosts/<host_id>/``). Mirrored from the
# plugin's layout by convention -- Imbue Studio deliberately talks to the plugin only
# via the CLI, so these names are duplicated rather than imported.
_SSH_KEY_FILENAME = "ssh_key"
_SSH_PUBLIC_KEY_FILENAME = "ssh_key.pub"
_KNOWN_HOSTS_FILENAME = "known_hosts"
_LEASE_META_FILENAME = "lease.json"


class WorkspaceSecretsPayload(FrozenModel):
    """Decrypted contents of a record's encrypted_secrets blob."""

    # Unknown fields are tolerated (unlike FrozenModel's extra="forbid") so a
    # future Imbue Studio version can add payload fields without making THIS version
    # reject the whole blob -- which would cost an old install not just the new
    # fields but everything, including the DR-critical restic env.
    model_config = ConfigDict(extra="ignore")

    payload_format: int = Field(
        default=1,
        description=(
            "Semantic format of this payload (missing = 1). A client whose SUPPORTED_PAYLOAD_FORMAT "
            "is below this never rewrites the blob (a rewrite could drop meaning it cannot see)."
        ),
    )
    restic_env: str | None = Field(default=None, description="Canonical restic.env text (when backups configured)")
    restic_env_archived: dict[str, str] | None = Field(
        default=None,
        description=(
            "The restic.env text of each repository the workspace used before, by the repository's address; "
            "each holds the only password that opens its repository"
        ),
    )
    # The two imbue_cloud-only fields predate host_access and keep being written
    # for imbue_cloud rows so a pre-format-2 client can still reach those hosts.
    ssh_private_key: str | None = Field(default=None, description="Private key that grants SSH access to the host")
    ssh_known_hosts: str | None = Field(default=None, description="known_hosts entries pinning the host's public key")
    host_access: HostAccessMaterial | None = Field(
        default=None, description="The per-host files and pins that grant access to the host, in its backend's layout"
    )
    doorway_answer_key: str | None = Field(
        default=None,
        description=(
            "The public half of the key the workspace's doorway signs its answers with, as an ssh-ed25519 line "
            "with no comment. A web client checks the answers of the workspace's doorway against it"
        ),
    )


_NAMEABLE_RECORD_FIELDS: Final[tuple[str, ...]] = tuple(RecordFieldsChange.model_fields)

# The actions on each part of the encrypted part that this device also keeps
# in files of its own. While one is owed, the device's files are the newer
# ones for that part, and the record's are not applied over them.
_BACKUP_CREDENTIALS_ACTIONS: Final[frozenset[RecordSecretsActionKind]] = frozenset(
    {RecordSecretsActionKind.SET_BACKUP_CREDENTIALS, RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS}
)
_ACCESS_MATERIAL_ACTIONS: Final[frozenset[RecordSecretsActionKind]] = frozenset(
    {RecordSecretsActionKind.SET_SSH_KEY, RecordSecretsActionKind.SET_HOST_ACCESS}
)

# What writing one row can fail with and leave the row owed: the connector
# refuses or cannot be reached, or this device's own key or backup env cannot
# be read for the values an owed action carries.
_PUSH_FAILURES: Final[tuple[type[MindError], ...]] = (
    ImbueCloudCliError,
    WorkspaceSyncError,
    SyncCryptoError,
    BackupProvisioningError,
)


RECORD_WRITE_FAILURE_NOTICE_PERIOD: Final[timedelta] = timedelta(minutes=5)

_UNREADABLE_PART_REASON: Final[str] = (
    "The keys and backup credentials saved with this workspace's record could not be read with this account's key, "
    "so this device's changes to them are not synced."
)
_PART_TOO_NEW_REASON: Final[str] = (
    "The keys and backup credentials saved with this workspace's record were written by a newer version of the "
    "app, so this device's changes to them are not synced. Update the app to sync them."
)
_MASTER_PASSWORD_REQUIRED_REASON: Final[str] = (
    "This workspace's keys and backup credentials stay on this device: syncing them needs the account to have a "
    "master password."
)


class _UnreadableRecordSecretsError(WorkspaceSyncError):
    """A record's encrypted part cannot be read with this device's key, so no action can be applied to it."""


class _AccountSealing(FrozenModel):
    """Which key an account's blobs are sealed under, and that key where this device may seal under it now."""

    key_state: AccountKeyState = Field(description="Whether the account has a master password")
    key: bytes | None = Field(
        description=(
            "The account's data key; None while the account is locked on this device, or while its default key "
            "has not been fetched and compared with the key file in this run of the app"
        )
    )

    def is_part_sealable(self, provider_kind: str) -> bool:
        """Whether the sealing rule lets the encrypted part of a record on ``provider_kind`` be written."""
        return is_record_part_sealable(self.key_state, provider_kind)

    def key_for(self, provider_kind: str) -> bytes | None:
        """The key to seal the part of a record on ``provider_kind`` under now, or None when it is not to be sealed."""
        return self.key if self.is_part_sealable(provider_kind) else None


class _OwedWriteFailure(FrozenModel):
    """Why a workspace's owed write to its record is failing, and since when."""

    reason: str = Field(description="A sentence for the workspace's tile")
    failing_since: datetime = Field(description="When the first of the failures still standing was met")
    blocked_at_revision: int | None = Field(
        default=None,
        description=(
            "The revision of the record whose encrypted part the owed actions could not be applied to; None for "
            "a failure that is tried again on every pass"
        ),
    )
    blocked_under_key_check: bytes | None = Field(
        default=None, description="The check value of the key the actions could not be applied with"
    )


def _validation_error_without_inputs(error: ValidationError) -> str:
    """Where a secrets payload is malformed and how, without the values it holds.

    The text of a ``ValidationError`` quotes each offending input, which here
    is a backup password or a private key.
    """
    errors = error.errors(include_url=False, include_context=False, include_input=False)
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or '<payload>'}: {item['type']}" for item in errors
    )


def is_record_too_new(record: "ReplicaRecord") -> bool:
    """Whether this app must treat the record as read-only (written by a newer app version)."""
    return record.record_format > SUPPORTED_RECORD_FORMAT


def secrets_payload_content_hash(payload: WorkspaceSecretsPayload) -> str:
    """Stable digest of a secrets payload's plaintext.

    Encryption is randomized (the same plaintext yields a fresh ciphertext
    every time), so ciphertext comparison can never answer "did the material
    change?" -- this plaintext digest is what tells a payload this device
    already holds from one it has yet to apply.
    """
    # payload_format is versioning plumbing, not material: excluding it (and an
    # absent host_access, a field that arrived after those hashes were stamped)
    # keeps the stamped hash of a row without per-host material stable, so only
    # a record that gains material is applied again. The archived backup
    # credentials are left out because a device and a record can hold different
    # entries for one repository for good, which must not read as material
    # this device has yet to apply. The key a workspace's doorway signs with is
    # left out because no device applies it: it is written for the web to read.
    excluded = {"payload_format", "restic_env_archived", "doorway_answer_key"} | (
        {"host_access"} if payload.host_access is None else set()
    )
    canonical = payload
    if payload.host_access is not None:
        # The blob is written with sorted keys, so a decrypted payload carries
        # its per-host files and pins sorted while a collected one carries them
        # in layout order; the digest has to read the same either way.
        canonical = payload.model_copy_update(
            to_update(
                payload.field_ref().host_access,
                payload.host_access.model_copy_update(
                    to_update(payload.host_access.field_ref().files, dict(sorted(payload.host_access.files.items()))),
                    to_update(payload.host_access.field_ref().pins, dict(sorted(payload.host_access.pins.items()))),
                ),
            )
        )
    return hashlib.sha256(canonical.model_dump_json(exclude=excluded).encode("utf-8")).hexdigest()


def _digest_of(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _access_material_of(payload: WorkspaceSecretsPayload | None) -> dict[str, Any]:
    """A payload's key and access material, by payload key, without the keys it lacks."""
    if payload is None:
        return {}
    material: dict[str, Any] = {
        "ssh_private_key": payload.ssh_private_key,
        "ssh_known_hosts": payload.ssh_known_hosts,
        "host_access": json.loads(payload.host_access.model_dump_json()) if payload.host_access is not None else None,
    }
    return {name: value for name, value in material.items() if value is not None}


def _access_material_digest(payload: WorkspaceSecretsPayload | None) -> str | None:
    """Digest of a payload's key and access material, or None when it holds none."""
    material = _access_material_of(payload)
    return _digest_of(material) if material else None


def _union_in_order(existing: Sequence[Any], added: Sequence[Any]) -> tuple[Any, ...]:
    return (*existing, *(item for item in added if item not in existing))


def _owed_actions_with(
    owed: Sequence[RecordSecretsActionKind], added: Sequence[RecordSecretsActionKind]
) -> tuple[RecordSecretsActionKind, ...]:
    """The actions a row owes once ``added`` are owed too, in the order they are to be applied.

    An action on the backup credentials replaces an earlier one that is still
    owed. The latest says what the workspace uses now, and an owed action
    carries no value of its own: it is given this device's credentials when
    the write is made, so two of them in the order they were made would end
    on the earlier one's meaning.
    """
    result = tuple(owed)
    for kind in added:
        if kind in _BACKUP_CREDENTIALS_ACTIONS:
            result = tuple(item for item in result if item not in _BACKUP_CREDENTIALS_ACTIONS)
        result = _union_in_order(result, (kind,))
    return result


def _fields_differing(before: "ReplicaRecord | None", after: "ReplicaRecord") -> tuple[str, ...]:
    """The fields outside the encrypted part that ``after`` changes: against ``before``, or for a
    record this device has no row of, against a record that says nothing but its machine.

    The second always names the state: the connector may hold a record this device has not read
    yet, a tombstone among them, and the state is then what the device means to write over it.
    """
    reference = before if before is not None else ReplicaRecord(host_id="", agent_id=after.agent_id)
    values_before = reference.model_dump(include=set(_NAMEABLE_RECORD_FIELDS))
    values_after = after.model_dump(include=set(_NAMEABLE_RECORD_FIELDS))
    return tuple(
        name
        for name in _NAMEABLE_RECORD_FIELDS
        if values_after[name] != values_before[name] or (before is None and name == "state")
    )


def serialize_record_secrets(secrets: Mapping[str, Any]) -> str:
    """The text that is encrypted for a record's encrypted part: its keys sorted at every depth, and no spaces.

    The web writes the same text for the same contents (``serializeRecordSecrets`` in the front end's
    ``recordSecrets.ts``), and ``frontend/secrets-encryption-cases.json`` holds both to it.
    """
    return json.dumps(secrets, sort_keys=True, separators=(",", ":"))


def encode_encrypted_secrets(dek: bytes, plaintext: bytes) -> str:
    """The base64 AEAD blob a record's ``encrypted_secrets`` carries for ``plaintext`` under the account DEK."""
    return b64encode(encrypt_secrets(dek, plaintext)).decode("ascii")


class ReplicaRecord(FrozenModel):
    """One workspace record as held in the local replica (wire fields + the dirty flag)."""

    host_id: str = Field(description="The workspace's current machine (mutable attribute)")
    agent_id: str = Field(description="Workspace id (the record's key with the account)")
    display_name: str = Field(default="", description="Workspace display name")
    color: str | None = Field(default=None, description="Workspace accent color")
    provider_kind: str = Field(default="", description="mngr provider instance name")
    hosting_device_id: str | None = Field(
        default=None,
        description=(
            "Hosting install; None for an account-synced row (the account's Imbue Cloud instance or an "
            "account-owned connection), which any device that unlocks the account may modify"
        ),
    )
    device_label: str = Field(default="", description="Human-readable device name")
    state: str = Field(default=RECORD_STATE_ACTIVE, description="'active' or 'destroyed'")
    destroyed_at: str | None = Field(
        default=None,
        description=(
            "When the record was tombstoned (ISO timestamp). Server-stamped on push; "
            "stamped locally at tombstone time so offline rows still age toward the backup reaper"
        ),
    )
    restored_from_host_id: str | None = Field(default=None, description="Machine-lineage link for restorations")
    backup_bucket: str | None = Field(
        default=None,
        description=(
            "Where this workspace's backups live (from the canonical env): the backup-store repository path "
            "<user>/<workspace>, or a legacy bucket's full R2 name; consumed server-side by the retention reaper"
        ),
    )
    encrypted_secrets: str | None = Field(default=None, description="Base64 AEAD blob under the account DEK")
    revision: int = Field(default=0, description="Last server-acknowledged revision (0 = never pushed)")
    record_format: int = Field(
        default=1,
        description=(
            "Semantic format of the record (missing = 1). Above SUPPORTED_RECORD_FORMAT the record "
            "is read-only on this device: no pushes, no tombstone/destroy, no release, no removal."
        ),
    )
    is_dirty: bool = Field(default=False, description="Local changes not yet pushed")
    dirty_fields: tuple[str, ...] = Field(
        default=(),
        description=(
            "Local-only: the fields outside the encrypted part whose values here were changed on this "
            "device and are not yet written to the connector; a push names these and no others"
        ),
    )
    pending_secrets_actions: tuple[RecordSecretsActionKind, ...] = Field(
        default=(),
        description=(
            "Local-only: actions on the encrypted part this device owes the record; the values they "
            "carry are read from this device's files when the write is made"
        ),
    )
    secrets_content_hash: str | None = Field(
        default=None,
        description=(
            "Local-only: digest of the record's plaintext secrets as this device last held all of them "
            "(never synced; closes the importer's gate on a payload already applied here)"
        ),
    )
    access_material_parity_hash: str | None = Field(
        default=None,
        description=(
            "Local-only: digest of the host's key and access material as this device and the record last "
            "agreed on them (never synced; tells a change made here from one made elsewhere)"
        ),
    )
    last_applied_secrets_revision: int | None = Field(
        default=None,
        description=(
            "Local-only: the record revision whose synced host access material (per-host files and "
            "pins) this device last applied (never synced; gates the importer so a record that has "
            "not advanced can never clobber or re-stamp newer local material)"
        ),
    )

    def to_wire(self, push_revision: int) -> dict[str, object]:
        """The whole record as the connector stores it, at the given revision."""
        return {
            "host_id": self.host_id,
            "agent_id": self.agent_id,
            "display_name": self.display_name,
            "color": self.color,
            "provider_kind": self.provider_kind,
            "hosting_device_id": self.hosting_device_id,
            "device_label": self.device_label,
            "state": self.state,
            "restored_from_host_id": self.restored_from_host_id,
            "backup_bucket": self.backup_bucket,
            "encrypted_secrets": self.encrypted_secrets,
            "revision": push_revision,
            "record_format": self.record_format,
        }


def replica_record_from_wire(wire: dict[str, object]) -> ReplicaRecord:
    """Build a clean (non-dirty) replica row from a server wire record."""
    return ReplicaRecord(
        host_id=str(wire.get("host_id", "")),
        agent_id=str(wire.get("agent_id", "")),
        display_name=str(wire.get("display_name", "")),
        color=str(wire["color"]) if wire.get("color") is not None else None,
        provider_kind=str(wire.get("provider_kind", "")),
        hosting_device_id=(str(wire["hosting_device_id"]) if wire.get("hosting_device_id") is not None else None),
        device_label=str(wire.get("device_label", "")),
        state=str(wire.get("state", RECORD_STATE_ACTIVE)),
        destroyed_at=(str(wire["destroyed_at"]) if wire.get("destroyed_at") is not None else None),
        restored_from_host_id=(
            str(wire["restored_from_host_id"]) if wire.get("restored_from_host_id") is not None else None
        ),
        backup_bucket=(str(wire["backup_bucket"]) if wire.get("backup_bucket") is not None else None),
        encrypted_secrets=(str(wire["encrypted_secrets"]) if wire.get("encrypted_secrets") is not None else None),
        revision=int(str(wire.get("revision", 0))),
        record_format=int(str(wire.get("record_format", 1))),
        is_dirty=False,
    )


def _record_as_last_answered(record: ReplicaRecord) -> dict[str, object] | None:
    """The record as the connector last answered it to this device, or None when it never has.

    The fields this device has changed since are left out, because their
    stored values are no longer known here. So is an unknown backup location:
    no answer carries that field, and the row holds only what this device
    last wrote to it.
    """
    if record.revision == 0:
        return None
    answered = record.to_wire(record.revision)
    for name in record.dirty_fields:
        answered.pop(name, None)
    if record.backup_bucket is None:
        answered.pop("backup_bucket", None)
    return answered


def _row_from_answer(answered_record: Mapping[str, Any], row: ReplicaRecord) -> ReplicaRecord:
    """The replica row for a record the connector answered, keeping what only this device knows about it."""
    answered = replica_record_from_wire(dict(answered_record))
    # A tombstone the connector has no stamp for keeps the one made here, so it still ages toward the backup reaper.
    is_local_stamp_kept = answered.state == RECORD_STATE_DESTROYED and answered.destroyed_at is None
    return answered.model_copy_update(
        to_update(
            answered.field_ref().destroyed_at, row.destroyed_at if is_local_stamp_kept else answered.destroyed_at
        ),
        to_update(answered.field_ref().backup_bucket, answered.backup_bucket or row.backup_bucket),
        to_update(answered.field_ref().secrets_content_hash, row.secrets_content_hash),
        to_update(answered.field_ref().last_applied_secrets_revision, row.last_applied_secrets_revision),
        to_update(answered.field_ref().access_material_parity_hash, row.access_material_parity_hash),
        to_update(answered.field_ref().pending_secrets_actions, row.pending_secrets_actions),
    )


def _row_with_local_change(
    previous: ReplicaRecord | None,
    record: ReplicaRecord,
    secrets_actions: Sequence[RecordSecretsActionKind],
) -> ReplicaRecord:
    """The replica row after a change made on this device, with the fields it changed and the actions it owes marked.

    What the connector answered (the revision, the format and the encrypted
    part) and what only this device knows stay as the row had them: a write
    is what moves the first, and the sync the second.
    """
    changed_fields = _fields_differing(previous, record)
    if previous is None:
        return record.model_copy_update(
            to_update(record.field_ref().dirty_fields, changed_fields),
            to_update(record.field_ref().pending_secrets_actions, tuple(secrets_actions)),
            to_update(record.field_ref().is_dirty, True),
        )
    pending = _owed_actions_with(previous.pending_secrets_actions, secrets_actions)
    if not changed_fields and pending == previous.pending_secrets_actions:
        return previous
    return record.model_copy_update(
        to_update(record.field_ref().revision, previous.revision),
        to_update(record.field_ref().record_format, previous.record_format),
        to_update(record.field_ref().encrypted_secrets, previous.encrypted_secrets),
        to_update(record.field_ref().secrets_content_hash, previous.secrets_content_hash),
        to_update(record.field_ref().last_applied_secrets_revision, previous.last_applied_secrets_revision),
        to_update(record.field_ref().access_material_parity_hash, previous.access_material_parity_hash),
        to_update(record.field_ref().dirty_fields, _union_in_order(previous.dirty_fields, changed_fields)),
        to_update(record.field_ref().pending_secrets_actions, pending),
        to_update(record.field_ref().is_dirty, bool(changed_fields) or bool(pending) or previous.is_dirty),
    )


def _with_changed_fields(record: ReplicaRecord, *updates: tuple[str, Any]) -> ReplicaRecord:
    """``record`` with ``updates`` applied on this device, the fields among them marked dirty."""
    names = tuple(name for name, _value in updates if name in _NAMEABLE_RECORD_FIELDS)
    return record.model_copy_update(
        *updates,
        to_update(record.field_ref().dirty_fields, _union_in_order(record.dirty_fields, names)),
        to_update(record.field_ref().is_dirty, True),
    )


def _still_owing(acked: ReplicaRecord, current: ReplicaRecord) -> ReplicaRecord:
    """``acked`` still owing all that ``current`` owes.

    For a row that was changed on this device while an earlier state of it was
    being written: the write answered for that earlier state, so what the row
    has come to owe since is kept, and written by the next push.
    """
    owed_values = current.model_dump(include=set(current.dirty_fields))
    owing = _with_changed_fields(
        acked, *owed_values.items(), to_update(acked.field_ref().destroyed_at, current.destroyed_at)
    )
    return owing.model_copy_update(
        to_update(owing.field_ref().pending_secrets_actions, current.pending_secrets_actions)
    )


def _send_record_write(
    cli: ImbueCloudCli,
    account_email: str,
    user_id: str,
    dek: bytes | None,
    # The provider this device's own discovery places the workspace on, or None for one it does not know.
    discovered_provider_kind: str | None,
    write: RecordWrite,
) -> Mapping[str, Any] | RecordWriteRefusal:
    """Send one request for a record, encrypting the part of it that is secret and naming the key it is sealed under.

    The part names the record it is sealed for, inside what is encrypted (``sealed_blob_binding.py``).
    A part that names no provider yet takes the one discovery places the
    workspace on, and the record's own field, which the connector answers,
    only for a workspace this device does not know.
    """
    wire = dict(write.record)
    if write.is_secrets_named and write.secrets is not None and dek is not None:
        sealed_secrets = record_part_sealed_for(
            write.secrets,
            user_id,
            str(write.record["agent_id"]),
            discovered_provider_kind or str(write.record.get("provider_kind", "")),
        )
        plaintext = serialize_record_secrets(sealed_secrets).encode("utf-8")
        wire["encrypted_secrets"] = encode_encrypted_secrets(dek, plaintext)
        wire["sealing_key_check"] = b64encode(compute_key_check(dek)).decode("ascii")
    try:
        return cli.sync_record_push(account_email, wire)
    except ImbueCloudSyncConflictCliError as conflict:
        if conflict.stored_record is None:
            raise
        return RecordWriteRefusal(stored_record=conflict.stored_record)


def _with_dirty_fields_of_an_earlier_build(record: ReplicaRecord) -> ReplicaRecord:
    """A dirty row that names no change is one an earlier build queued, and meant every field it holds.

    The encrypted part such a row holds is not named here: what of it that
    build changed and never wrote is found once the row's write is answered
    (``_secrets_actions_an_earlier_build_left_unwritten``).

    CLEANUP: remove once no supported desktop build predates ``dirty_fields``
    (the first release with it is the one after ``minds-v0.10.7``).
    """
    if not record.is_dirty or record.dirty_fields or record.pending_secrets_actions:
        return record
    names = tuple(
        name for name in _NAMEABLE_RECORD_FIELDS if name != "backup_bucket" or record.backup_bucket is not None
    )
    return record.model_copy_update(to_update(record.field_ref().dirty_fields, names))


def _open_record_part(key: bytes, encrypted: str) -> bytes:
    """The plaintext of an encrypted part. Raises ``SecretWrappingError`` or ``ValueError`` when ``key`` does not open it."""
    return decrypt_secrets(key, b64decode(encrypted))


def _is_part_opened_by(key: bytes, encrypted: str) -> bool:
    try:
        _open_record_part(key, encrypted)
    except (SecretWrappingError, ValueError) as e:
        logger.trace("An encrypted part did not open with the key tried: {}", e)
        return False
    return True


def _counted_write_failure_reason(error: MindError) -> str | None:
    """The sentence a workspace's tile gives for a failed write of its record, or None for a failure it does not count.

    A write the connector refused, or one this device could not build, is the
    workspace's own. A connector that could not be reached is a state of the
    whole app, a record a newer app wrote has a notice of its own, and a key
    that is no longer the account's is settled by the check that follows it.
    """
    if isinstance(error, (WorkspaceRecordTooNewError, ImbueCloudKeyNotCurrentCliError)):
        return None
    if isinstance(error, ImbueCloudCliError) and not isinstance(
        error, (ImbueCloudQuotaExceededCliError, ImbueCloudSyncConflictCliError)
    ):
        return None
    return f"This workspace's record could not be saved to your account: {error}"


def _action_from_local_material(
    kind: RecordSecretsActionKind, local: WorkspaceSecretsPayload | None
) -> RecordSecretsAction | None:
    """The action of ``kind`` carrying this device's material, or None when the device holds nothing it would set."""
    restic_env = local.restic_env if local is not None else None
    restic_env_archived = local.restic_env_archived if local is not None else None
    access = _access_material_of(local)
    match kind:
        case RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS:
            return RecordSecretsAction(action=kind)
        case RecordSecretsActionKind.SET_BACKUP_CREDENTIALS:
            return RecordSecretsAction(action=kind, restic_env=restic_env) if restic_env is not None else None
        case RecordSecretsActionKind.SET_SSH_KEY | RecordSecretsActionKind.SET_HOST_ACCESS:
            if "host_access" in access:
                return RecordSecretsAction(action=RecordSecretsActionKind.SET_HOST_ACCESS, **access)
            if "ssh_private_key" in access:
                return RecordSecretsAction(action=RecordSecretsActionKind.SET_SSH_KEY, **access)
            return None
        case RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY:
            doorway_answer_key = local.doorway_answer_key if local is not None else None
            if doorway_answer_key is None:
                return None
            return RecordSecretsAction(action=kind, doorway_answer_key=doorway_answer_key)
        case RecordSecretsActionKind.FILL_MISSING:
            if restic_env is None and not restic_env_archived and not access:
                return None
            return RecordSecretsAction(
                action=kind, restic_env=restic_env, restic_env_archived=restic_env_archived, **access
            )
        case _ as unreachable:
            assert_never(unreachable)


def read_device_label() -> str:
    """Return a human-readable label for this device (the hostname)."""
    return socket.gethostname()


def resolve_mngr_profile_dir(mngr_host_dir: Path) -> Path | None:
    """Resolve ``<host_dir>/profiles/<active-profile>``, or None when mngr is uninitialized.

    Mirrors the plugin's ``get_active_profile_dir`` without importing the
    plugin (Imbue Studio deliberately talks to it only via the CLI).
    """
    config_path = mngr_host_dir / "config.toml"
    if not config_path.is_file():
        return None
    try:
        root_config = tomllib.loads(config_path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        logger.warning("Could not read the mngr root config at {}: {}", config_path, e)
        return None
    profile_id = root_config.get("profile")
    if not isinstance(profile_id, str) or not profile_id:
        return None
    return mngr_host_dir / "profiles" / profile_id


def collect_ssh_key_material(mngr_host_dir: Path, host_id: str) -> tuple[str | None, str | None]:
    """Best-effort collection of the (private key, known_hosts pins) that grant access to a host.

    Looks for a per-host keypair under any provider instance's state dir
    (``providers/*/*/hosts/<host_id>/ssh_key``, the imbue_cloud layout). The
    known_hosts half is rendered from the host-key pin store next to the key --
    the store's clean current pins, one per (endpoint, keytype) -- never
    slurped from the file, so stale or duplicated lines an old append-only
    writer left behind cannot enter the record. Only per-host material is ever
    collected (a synced record must never carry a provider-wide key that opens
    all of the user's hosts); hosts without a per-host key layout sync without
    SSH material -- the record still carries the backup env, which is the
    DR-critical part.
    """
    profile_dir = resolve_mngr_profile_dir(mngr_host_dir)
    if profile_dir is None:
        return None, None
    providers_dir = profile_dir / "providers"
    if not providers_dir.is_dir():
        return None, None
    for key_path in sorted(providers_dir.glob(f"*/*/hosts/{host_id}/ssh_key")):
        private_key = read_optional_text(key_path)
        if private_key is None:
            continue
        pins = load_current_host_key_pins(key_path.parent / _KNOWN_HOSTS_FILENAME)
        known_hosts = render_pins_as_known_hosts_text(pins) if pins else None
        return private_key, known_hosts
    return None, None


def host_access_material_from_payload(payload: WorkspaceSecretsPayload) -> HostAccessMaterial | None:
    """The host access material a payload carries, converting a format-1 imbue_cloud payload's key fields.

    A ``host_access`` whose layout this app does not know is left alone (never
    guessed at); the imbue_cloud key fields, which a newer client keeps writing
    for imbue_cloud rows, still apply then. Returns None when nothing applicable
    remains. The derived ``ssh_key.pub`` is included because mngr regenerates
    the whole pair when either half is missing, which would clobber a
    materialized key.
    """
    if payload.host_access is not None:
        if payload.host_access.layout in {layout.value for layout in HostAccessLayout}:
            return payload.host_access
        logger.warning("Leaving host access material of unknown layout {!r} alone", payload.host_access.layout)
    if payload.ssh_private_key is None:
        return None
    public_key_line = derive_openssh_public_key_line(payload.ssh_private_key)
    if public_key_line is None:
        return None
    pins = {_KNOWN_HOSTS_FILENAME: payload.ssh_known_hosts} if payload.ssh_known_hosts is not None else {}
    return HostAccessMaterial(
        layout=HostAccessLayout.IMBUE_CLOUD.value,
        files={_SSH_KEY_FILENAME: payload.ssh_private_key, _SSH_PUBLIC_KEY_FILENAME: public_key_line},
        pins=pins,
    )


def _record_host_id_or_none(record_host_id: str) -> HostId | None:
    """The record's host id as a typed HostId, or None (unattributed) when it does not parse."""
    try:
        return HostId(record_host_id)
    except InvalidRandomIdError:
        logger.warning(
            "Synced record host id {!r} is not a valid mngr host id; its host access material is skipped",
            record_host_id,
        )
        return None


def _is_untouched_lease_record(record: ReplicaRecord) -> bool:
    """Whether the record is still the one the connector made when the machine was leased.

    The connector names such a record after the machine's host name. No
    client has written it, so the label inside the machine is still the truth
    for the workspace's name.
    """
    return (
        record.revision == _LEASE_RECORD_REVISION
        and record.encrypted_secrets is None
        and not record.device_label
        and not record.is_dirty
    )


def _row_with_discovery(record: ReplicaRecord, rebuilt: ReplicaRecord) -> ReplicaRecord:
    """``record`` with what this device's discovery (``rebuilt``) says folded in.

    The record is the truth for the name and the colour, so discovery gives
    them only where the record has none: an empty name, the name of a record
    nobody has written since its machine was leased, and a colour never set.
    """
    is_name_from_label = not record.display_name or _is_untouched_lease_record(record)
    return record.model_copy_update(
        to_update(
            record.field_ref().display_name, rebuilt.display_name if is_name_from_label else record.display_name
        ),
        to_update(record.field_ref().color, rebuilt.color if record.color is None else record.color),
        to_update(record.field_ref().provider_kind, rebuilt.provider_kind),
        to_update(record.field_ref().hosting_device_id, rebuilt.hosting_device_id),
        # Where the backups live follows the canonical env (a destination
        # change or the backup-store migration rewrites it). Only a device
        # holding that env knows the location, so a rebuilt None means
        # "unknown here" and never clears what another device recorded.
        to_update(
            record.field_ref().backup_bucket,
            rebuilt.backup_bucket if rebuilt.backup_bucket is not None else record.backup_bucket,
        ),
    )


class WorkspaceLabelCorrection(FrozenModel):
    """The labels inside a workspace's machine that differ from its record, with the values the record holds."""

    agent_id: str = Field(description="The workspace")
    display_name: str | None = Field(description="The record's display name, when the label differs from it")
    color: str | None = Field(description="The record's colour, normalized, when the label differs from it")


class SyncPullOutcome(FrozenModel):
    """What a records pull that reached the connector reported besides the merged records."""

    shared_agent_ids: tuple[str, ...] = Field(description="The account's actively shared workspaces, by agent id")
    shared_with_me_matches: tuple[SharedWithMeMatchCliInfo, ...] | None = Field(
        description="The account's shared-with-me match set; None from an older connector"
    )


class ReconcileOutcome(FrozenModel):
    """The per-account results of one sync pass the scheduler acts on."""

    is_pull_ok_by_user_id: dict[str, bool] = Field(
        description="user_id -> whether the connector was reached (False also for an unconfigured sync)"
    )
    shared_agent_ids_by_user_id: dict[str, tuple[str, ...]] = Field(
        description="user_id -> the account's shared workspaces; only accounts whose pull reached the connector"
    )
    shared_with_me_matches_by_user_id: dict[str, tuple[SharedWithMeMatchCliInfo, ...] | None] = Field(
        default_factory=dict,
        description=(
            "user_id -> the shared-with-me match set the pull carried (None from an older connector); only "
            "accounts whose pull reached the connector"
        ),
    )


class WorkspaceRecordStore(MutableModel):
    """Owns the per-account replica files and every record push/pull.

    Thread-safe via one internal lock (the SSE list-build path, mutation
    handlers, and the reconcile all touch the replica). CLI calls happen
    outside the lock so a slow connector round-trip never blocks readers.
    """

    paths: InstallationPaths = Field(frozen=True, description="Imbue Studio data dir (replica + keys live under it)")
    mngr_host_dir: Path | None = Field(
        default=None,
        frozen=True,
        description=(
            "The minds env's mngr host dir (SSH key material lives under it). "
            "None falls back to paths.mngr_host_dir (the default-env convention)."
        ),
    )
    cli: ImbueCloudCli | None = Field(default=None, frozen=True, description="Transport; None disables pushes/pulls")
    device_id: DeviceId = Field(
        frozen=True, description="This install's stable device id (record provenance; see device_identity)"
    )
    device_label: str = Field(frozen=True, description="This device's human-readable name")
    connection_store: ConnectionStore | None = Field(
        default=None,
        frozen=True,
        description=(
            "Decides which connection instances are account-synced (their rows carry no hosting device) "
            "and which have usable credentials here (their hosts' material is materialized); None treats "
            "every connection instance as device-hosted"
        ),
    )
    local_doorway_answer_key_for: Callable[[str], str | None] | None = Field(
        default=None,
        description=(
            "Given a workspace's agent id, the key this computer's doorway signs its answers with, as an "
            "ssh-ed25519 line with no comment, when that doorway is the one that serves the workspace to the "
            "web; None for every other workspace. It is read at each write, and is what the record of such a "
            "workspace names as its doorway's answer key. The key of a machine's doorway is never asked for "
            "here: it is written as the doorway reports it (set_reported_doorway_answer_key). Wired "
            "post-construction, once this computer's doorway exists; None names no key for any workspace"
        ),
    )
    discovered_provider_kind_of: Callable[[str], str | None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Given a workspace's agent id, the provider instance this device's own discovery places it on; None "
            "for a workspace it does not know. It is what says whether a record's encrypted part may be sealed "
            "or read with no master password, in place of the record's own field, which the connector answers. "
            "None judges every record by its own field"
        ),
    )
    record_write_failure_notice_period: timedelta = Field(
        default=RECORD_WRITE_FAILURE_NOTICE_PERIOD,
        frozen=True,
        description="How long a workspace's owed write has to have been failing before its tile says so",
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _records_by_user_id: dict[str, dict[str, ReplicaRecord]] = PrivateAttr(default_factory=dict)
    # The account email each replica was last synced under, kept in the replica
    # file so a signed-out account's section can still be labeled.
    _email_by_user_id: dict[str, str] = PrivateAttr(default_factory=dict)
    _is_loaded: bool = PrivateAttr(default=False)
    # Guards each account's key files and mirror, and what this run remembers of its keys.
    _key_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Each account's default key as the connector answered it in this run of
    # the app. In memory on purpose: a key file is trusted to hold the default
    # key only once it has been compared with one fetched in the same run.
    _default_key_by_user_id: dict[str, bytes] = PrivateAttr(default_factory=dict)
    # The accounts this device knows to have a master password while the
    # connector answers that they have none. Following that answer is the
    # account's owner's to decide, so until then this device keeps its key
    # files and seals nothing for the account. In memory on purpose: every
    # check of the key reads the connector's answer again.
    _unconfirmed_removal_user_ids: set[str] = PrivateAttr(default_factory=set)
    # For each account with no master password, the parts that did not open
    # under the default key when it was last fetched again for them: each as
    # its workspace, its record's revision and that key's check value. None of
    # them is a reason to fetch the key again.
    _unopened_parts_by_user_id: dict[str, frozenset[tuple[str, int, bytes]]] = PrivateAttr(default_factory=dict)
    # How many times this device has itself replaced each account's key
    # files, this process run. The per-pass check reads it before it asks for
    # the stored bundle and before it acts, to tell an answer that is older
    # than such a change.
    _key_change_count_by_user_id: dict[str, int] = PrivateAttr(default_factory=dict)
    # Why each workspace's owed write to its record is failing, and since
    # when. In memory on purpose: a restart tries every write again.
    _owed_write_failure_by_agent_id: dict[str, _OwedWriteFailure] = PrivateAttr(default_factory=dict)
    # Last SSH-materialization failure per workspace agent id, surfaced as a
    # tile chip. In-memory on purpose: it is recomputed by every pass, and a
    # restart naturally retries.
    _ssh_material_error_by_agent_id: dict[str, str] = PrivateAttr(default_factory=dict)
    # How many times each row has come to owe the connector something on this
    # device, this process run. A push reads it before and after its write to
    # tell whether the row changed underneath it.
    _owed_change_count_by_agent_id: dict[str, int] = PrivateAttr(default_factory=dict)
    # How many times each row has been stored or removed by this device, this
    # process run. A pull reads it before it asks for the connector's listing
    # and when it merges that listing, to tell which rows the listing may be
    # older than.
    _replica_write_count_by_agent_id: dict[str, int] = PrivateAttr(default_factory=dict)

    # Replica persistence
    def _effective_mngr_host_dir(self) -> Path:
        return self.mngr_host_dir if self.mngr_host_dir is not None else self.paths.mngr_host_dir

    def _records_dir(self) -> Path:
        return self.paths.data_dir / _RECORDS_DIRNAME

    def _replica_path(self, user_id: str) -> Path:
        return self._records_dir() / f"{user_id}.json"

    def _load_unlocked(self) -> None:
        if self._is_loaded:
            return
        self._records_by_user_id = {}
        records_dir = self._records_dir()
        if records_dir.is_dir():
            for path in sorted(records_dir.glob("*.json")):
                user_id = path.stem
                try:
                    raw = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError) as e:
                    logger.warning("Ignoring unreadable workspace-record replica {}: {}", path, e)
                    continue
                entries = raw.get("records", []) if isinstance(raw, dict) else []
                email = raw.get("email") if isinstance(raw, dict) else None
                if isinstance(email, str) and email:
                    self._email_by_user_id[user_id] = email
                # Replica files persist a plain record list, so re-keying on
                # load is what migrates host-keyed replicas from older builds.
                by_workspace: dict[str, ReplicaRecord] = {}
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    try:
                        record = ReplicaRecord.model_validate(entry)
                    except ValueError as e:
                        logger.warning("Skipping malformed replica record in {}: {}", path, e)
                        continue
                    # A legacy host-keyed replica can carry two rows for one
                    # workspace (a machine move leaves a tombstoned old-host
                    # row); keep the ACTIVE row, as the server-side dedup does.
                    existing = by_workspace.get(record.agent_id)
                    if (
                        existing is not None
                        and existing.state == RECORD_STATE_ACTIVE
                        and record.state != RECORD_STATE_ACTIVE
                    ):
                        continue
                    by_workspace[record.agent_id] = _with_dirty_fields_of_an_earlier_build(record)
                self._records_by_user_id[user_id] = by_workspace
        self._is_loaded = True

    def _save_unlocked(self, user_id: str) -> None:
        records_dir = self._records_dir()
        records_dir.mkdir(parents=True, exist_ok=True)
        path = self._replica_path(user_id)
        by_workspace = self._records_by_user_id.get(user_id, {})
        payload: dict[str, object] = {"records": [record.model_dump(mode="json") for record in by_workspace.values()]}
        email = self._email_by_user_id.get(user_id)
        if email is not None:
            payload["email"] = email
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2))
        tmp_path.chmod(0o600)
        tmp_path.rename(path)

    def account_email_for(self, user_id: str) -> str | None:
        """The email the account's replica was last synced under, or None when it never synced here."""
        with self._lock:
            self._load_unlocked()
            return self._email_by_user_id.get(user_id)

    def _count_replica_write_unlocked(self, agent_id: str) -> None:
        self._replica_write_count_by_agent_id[agent_id] = self._replica_write_count_by_agent_id.get(agent_id, 0) + 1

    def _set_record_unlocked(self, user_id: str, record: ReplicaRecord) -> None:
        self._load_unlocked()
        self._count_replica_write_unlocked(record.agent_id)
        self._records_by_user_id.setdefault(user_id, {})[record.agent_id] = record
        self._save_unlocked(user_id)

    def _set_owed_record_unlocked(self, user_id: str, record: ReplicaRecord) -> None:
        """Keep a row that a change made on this device has left owing the connector something."""
        self._owed_change_count_by_agent_id[record.agent_id] = (
            self._owed_change_count_by_agent_id.get(record.agent_id, 0) + 1
        )
        self._set_record_unlocked(user_id, record)

    def _drop_record_unlocked(self, user_id: str, workspace_id: str) -> None:
        self._load_unlocked()
        by_workspace = self._records_by_user_id.get(user_id, {})
        if workspace_id in by_workspace:
            self._count_replica_write_unlocked(workspace_id)
            del by_workspace[workspace_id]
            self._owed_write_failure_by_agent_id.pop(workspace_id, None)
            self._save_unlocked(user_id)

    # Read API
    def list_records(self, user_id: str) -> list[ReplicaRecord]:
        with self._lock:
            self._load_unlocked()
            return list(self._records_by_user_id.get(user_id, {}).values())

    def list_all_records(self) -> dict[str, list[ReplicaRecord]]:
        """All replica records keyed by user_id (every account ever synced on this device)."""
        with self._lock:
            self._load_unlocked()
            return {user_id: list(by_host.values()) for user_id, by_host in self._records_by_user_id.items()}

    def associations_view(self) -> dict[str, list[str]]:
        """``user_id -> [agent_id, ...]`` for ACTIVE records (the association source of truth)."""
        result: dict[str, list[str]] = {}
        for user_id, records in self.list_all_records().items():
            active = [record.agent_id for record in records if record.state == RECORD_STATE_ACTIVE]
            if active:
                result[user_id] = active
        return result

    def active_agent_id_for_host(self, host_id: str) -> str | None:
        """The agent id of the ACTIVE record on ``host_id``, whichever account holds it, or None."""
        for records in self.list_all_records().values():
            for record in records:
                if record.host_id == host_id and record.state == RECORD_STATE_ACTIVE and record.agent_id:
                    return record.agent_id
        return None

    def find_active_record(self, agent_id: str) -> tuple[str, ReplicaRecord] | None:
        """Return ``(user_id, record)`` for the ACTIVE record of ``agent_id``, or None."""
        for user_id, records in self.list_all_records().items():
            for record in records:
                if record.agent_id == str(agent_id) and record.state == RECORD_STATE_ACTIVE:
                    return user_id, record
        return None

    # Secrets
    def _collect_secrets_payload(
        self, user_id: str, agent_id: str, host_id: str, provider_kind: str
    ) -> WorkspaceSecretsPayload | None:
        """Assemble the workspace's plaintext secrets from their local sources, or None when empty.

        The host access material is collected for every provider with a layout,
        docker and lima included, so a machine's per-host material rides its
        record from the start; the imbue_cloud-only key fields are kept beside
        it for pre-format-2 readers.
        """
        restic_env = read_canonical_env(self.paths, AgentId(agent_id))
        restic_env_archived = read_archived_envs_by_repository(self.paths, AgentId(agent_id)) or None
        ssh_private_key, ssh_known_hosts = collect_ssh_key_material(self._effective_mngr_host_dir(), host_id)
        host_access: HostAccessMaterial | None = None
        access_paths = self._host_access_paths(user_id, provider_kind, host_id)
        if access_paths is not None:
            host_access = collect_host_access_material(access_paths)
        doorway_answer_key = (
            self.local_doorway_answer_key_for(agent_id) if self.local_doorway_answer_key_for is not None else None
        )
        if (
            restic_env is None
            and restic_env_archived is None
            and ssh_private_key is None
            and host_access is None
            and doorway_answer_key is None
        ):
            return None
        return WorkspaceSecretsPayload(
            payload_format=SUPPORTED_PAYLOAD_FORMAT if host_access is not None else 1,
            restic_env=restic_env,
            restic_env_archived=restic_env_archived,
            ssh_private_key=ssh_private_key,
            ssh_known_hosts=ssh_known_hosts,
            host_access=host_access,
            doorway_answer_key=doorway_answer_key,
        )

    def key_state_of_account(self, user_id: str) -> AccountKeyState:
        """Whether the account has a master password, as far as this device knows: it holds a mirror exactly then."""
        if dek_store.is_master_password_set_for_account(self.paths, user_id):
            return AccountKeyState.PROTECTED
        return AccountKeyState.DEFAULT

    def _secrets_sync_key(self, user_id: str, key_state: AccountKeyState) -> bytes | None:
        """The account's data key when this device may seal under it now, else None.

        With a master password that is the key file's key, which a locked
        device lacks, and under which nothing is sealed while the connector
        answers that the account has none (:meth:`reconcile_key_bundle`).
        With none it is the default key, and only once this
        device has fetched it in this run of the app and its key file holds
        it: until then the key file may hold a key an earlier release left
        there.

        The caller holds the key lock, and read ``key_state`` under that hold.
        """
        held_key = dek_store.load_dek(self.paths, user_id)
        if held_key is None:
            return None
        match key_state:
            case AccountKeyState.PROTECTED:
                return None if user_id in self._unconfirmed_removal_user_ids else held_key
            case AccountKeyState.DEFAULT:
                is_default_key_held = dek_store.is_held_key_current(
                    held_key,
                    held_wrapped_dek=None,
                    stored_bundle=None,
                    default_key=self._default_key_by_user_id.get(user_id),
                )
                return held_key if is_default_key_held else None
            case _ as unreachable:
                assert_never(unreachable)

    def _account_sealing(self, user_id: str) -> _AccountSealing:
        """The account's key state and the key to seal under now, read as one.

        A change of key replaces the mirror and the key file one after the
        other. Read apart, the state from before a removal could be paired
        with the default key from after it, and the sealing rule would then
        let a part only a master password may protect be sealed under that key.
        """
        with self._key_lock:
            key_state = self.key_state_of_account(user_id)
            return _AccountSealing(key_state=key_state, key=self._secrets_sync_key(user_id, key_state))

    def provider_kind_a_part_is_judged_by(self, record: ReplicaRecord) -> str:
        """The provider that says whether a record's part may be sealed or read with no master password.

        That is the provider this device's own discovery places the workspace
        on, where it knows one. The record's own field is the connector's to
        answer, and a workspace it named as on Imbue Cloud would otherwise
        have its secrets sealed, and a part of the connector's making read,
        under a key the connector derives.
        """
        return self.discovered_provider_kind(record.agent_id) or record.provider_kind

    def discovered_provider_kind(self, agent_id: str) -> str | None:
        """The provider this device's own discovery places a workspace on, or None for one it does not know."""
        if self.discovered_provider_kind_of is None:
            return None
        return self.discovered_provider_kind_of(agent_id) or None

    def _read_record_secrets(
        self, user_id: str, account_key: bytes, encrypted: str | None, agent_id: str
    ) -> dict[str, Any] | None:
        """A record's encrypted part as its raw JSON object (unknown keys intact), or None for a record with none.

        Raises ``_UnreadableRecordSecretsError`` for a part this device's key
        does not open, that is not a JSON object, or that was sealed for
        another record: applying an action to it would replace what another
        client stored.
        """
        if encrypted is None:
            return None
        try:
            plaintext = _open_record_part(account_key, encrypted)
        except (SecretWrappingError, ValueError) as e:
            raise _UnreadableRecordSecretsError(f"could not decrypt the secrets of {agent_id}: {e}") from e
        try:
            raw = json.loads(plaintext)
        except ValueError as e:
            raise _UnreadableRecordSecretsError(f"the secrets of {agent_id} are not JSON: {e}") from e
        if not isinstance(raw, dict):
            raise _UnreadableRecordSecretsError(
                f"the secrets of {agent_id} are not a JSON object (got {type(raw).__name__})"
            )
        if not is_record_part_sealed_for(raw, user_id, agent_id):
            raise _UnreadableRecordSecretsError(f"the secrets stored for {agent_id} were sealed for another record")
        return raw

    def decrypt_record_secrets(self, user_id: str, record: ReplicaRecord) -> WorkspaceSecretsPayload | None:
        """Decrypt a record's secrets with the key this device holds for the account.

        None when it holds none, or the part is absent, does not read, was
        sealed for another record, or is one the sealing rule excludes: with
        no master password only the part of an Imbue Cloud record is ever
        sealed, so no other is read.
        """
        if record.encrypted_secrets is None:
            return None
        dek = dek_store.load_dek(self.paths, user_id)
        if dek is None:
            return None
        if not self._is_part_sealable(user_id, record):
            return None
        try:
            raw = self._read_record_secrets(user_id, dek, record.encrypted_secrets, record.agent_id)
        except _UnreadableRecordSecretsError as e:
            logger.warning("Could not read the secrets for machine {}: {}", record.agent_id, e)
            return None
        try:
            return WorkspaceSecretsPayload.model_validate(raw)
        except ValidationError as e:
            logger.warning(
                "Malformed decrypted secrets payload for machine {}: {}",
                record.agent_id,
                _validation_error_without_inputs(e),
            )
            return None

    # Record building
    def build_record_from_resolver(
        self,
        user_id: str,
        agent_id: str,
        resolver: BackendResolverInterface,
        state: str = RECORD_STATE_ACTIVE,
    ) -> ReplicaRecord | None:
        """The fields outside the encrypted part that this device's discovery gives a workspace's record."""
        info = resolver.get_agent_display_info(AgentId(agent_id))
        if info is None:
            return None
        provider_kind = info.provider_name or ""
        display_name = resolver.get_workspace_name(AgentId(agent_id)) or info.agent_name
        color = resolver.get_workspace_color(AgentId(agent_id))
        is_cloud_row = is_account_synced_provider(provider_kind, self.connection_store)
        # The explicit backup-location association rides on the record (the
        # server-side reaper consumes it): a backup-store repository path, or
        # a legacy bucket's full name. Derived from the canonical env, the
        # single source of truth for where this workspace's backups live.
        env_content = read_canonical_env(self.paths, AgentId(agent_id))
        backup_bucket = backup_location_from_env(env_content) if env_content is not None else None
        return ReplicaRecord(
            host_id=info.host_id,
            agent_id=str(agent_id),
            display_name=display_name,
            color=color,
            provider_kind=provider_kind,
            hosting_device_id=None if is_cloud_row else self.device_id,
            device_label=self.device_label,
            state=state,
            backup_bucket=backup_bucket,
            revision=0,
            is_dirty=True,
        )

    # Push / pull
    def _pending_change(
        self,
        user_id: str,
        record: ReplicaRecord,
        dek: bytes | None,
        reported_actions: tuple[RecordSecretsAction, ...],
    ) -> RecordChange:
        """The change a row's write makes: its dirty fields, its pending actions carrying this device's material, and ``reported_actions`` as they are."""
        fields = RecordFieldsChange.model_validate(record.model_dump(include=set(record.dirty_fields)))
        if dek is None:
            return RecordChange(fields=fields)
        owed_actions: tuple[RecordSecretsAction, ...] = ()
        if record.pending_secrets_actions:
            local = self._collect_secrets_payload(user_id, record.agent_id, record.host_id, record.provider_kind)
            owed_actions = tuple(
                action
                for action in (_action_from_local_material(kind, local) for kind in record.pending_secrets_actions)
                if action is not None
            )
        return RecordChange(fields=fields, secrets=(*owed_actions, *reported_actions))

    def _write_change(
        self, user_id: str, account_email: str, record: ReplicaRecord, change: RecordChange, dek: bytes | None
    ) -> RecordWriteOutcome:
        """Apply ``change`` to the record at the connector, by the write rules."""
        cli = self.cli
        if cli is None:
            raise WorkspaceSyncError("workspace sync is not configured (no imbue_cloud CLI)")
        return apply_record_change(
            record.agent_id,
            _record_as_last_answered(record),
            change,
            lambda answered: self._secrets_a_change_reads(user_id, dek, change, answered, record.agent_id),
            lambda write: _send_record_write(
                cli, account_email, user_id, dek, self.discovered_provider_kind(record.agent_id), write
            ),
        )

    def _secrets_a_change_reads(
        self, user_id: str, dek: bytes | None, change: RecordChange, answered_record: Mapping[str, Any], agent_id: str
    ) -> dict[str, Any] | None:
        """The encrypted part of a record the connector answered, when ``change`` acts on it; None otherwise."""
        if dek is None or not change.secrets:
            return None
        encrypted = answered_record.get("encrypted_secrets")
        return self._read_record_secrets(user_id, dek, str(encrypted) if encrypted is not None else None, agent_id)

    def _write_owed_change(
        self,
        user_id: str,
        account_email: str,
        record: ReplicaRecord,
        change: RecordChange,
        dek: bytes | None,
        # The outcome of the write, and why its actions on the encrypted part were left out of it, when they were.
    ) -> tuple[RecordWriteOutcome, str | None]:
        """Write a row's change. Where its actions on the encrypted part cannot be made, write the rest without them.

        A rename or a colour made with the same change still lands, and the
        encrypted part is left as stored: the part does not open with this
        device's key, is in a format a newer app wrote, or the connector
        refused it for an account that has no master password.
        """
        try:
            return self._write_change(user_id, account_email, record, change, dek), None
        except WorkspaceRecordPayloadTooNewError as e:
            logger.warning("Leaving the secrets of machine {} as stored: {}", record.agent_id, e)
            part_refusal_reason = _PART_TOO_NEW_REASON
        except _UnreadableRecordSecretsError as e:
            logger.warning("Leaving the secrets of machine {} as stored: {}", record.agent_id, e)
            part_refusal_reason = _UNREADABLE_PART_REASON
        except ImbueCloudMasterPasswordRequiredCliError as e:
            logger.warning("Keeping the secrets of machine {} on this device: {}", record.agent_id, e)
            part_refusal_reason = _MASTER_PASSWORD_REQUIRED_REASON
        fields_alone = RecordChange(fields=change.fields)
        return self._write_change(user_id, account_email, record, fields_alone, dek), part_refusal_reason

    def _push_record(
        self,
        user_id: str,
        account_email: str,
        queued: ReplicaRecord,
        # Actions that carry a value of their own, which this write alone makes: they are never owed.
        reported_actions: tuple[RecordSecretsAction, ...] = (),
    ) -> None:
        """Write a row's change to the connector, with ``reported_actions``, and keep the record it answered.

        The row is written as it stands when the write starts, which is
        ``queued`` unless another thread has changed it since the caller read
        it. What it comes to owe while the write is under way stays owed: a
        change is told to this store once, by whatever made it, and must not
        be lost to a write that began before it.

        A row that was removed on this device since the caller read it is not
        written, and one removed while the write was under way is not put
        back: the connector stores a write of a record it no longer holds as
        a new record, which would put a workspace back in the account it was
        just taken out of.

        Only the row's dirty fields are named, and the encrypted part is sent
        only for an action the row owes or a reported one. A write the
        connector refuses because the record moved is built again on the
        record it answered, so what another client wrote meanwhile stands.

        The encrypted part is written only where the sealing rule allows it
        and this device may seal under the account's key now. For a record
        the rule excludes, the actions the row owes are dropped: its secrets
        never leave this machine. A device that may not seal yet (the account
        is locked here, or its default key has not been compared in this run)
        keeps the ones the row owes and drops the reported ones, as does one
        whose actions could not be applied to the part as stored, which then
        waits for the record's revision or the account's key to move before it
        tries them again.

        A write that names a key the connector says is not the account's
        leaves everything owed, and has this device check its key at once.
        Where that check finds the default key of an account with no master
        password replaced, the write is made once more, under the new key. A
        record the connector says a newer app wrote becomes read-only here.
        """
        try:
            self._push_record_under_held_key(user_id, account_email, queued, reported_actions)
            return
        except ImbueCloudKeyNotCurrentCliError:
            if not self._check_key_after_refused_write(user_id, account_email):
                raise
        try:
            self._push_record_under_held_key(user_id, account_email, queued, reported_actions)
        except ImbueCloudKeyNotCurrentCliError:
            self._check_key_after_refused_write(user_id, account_email)
            raise

    def _push_record_under_held_key(
        self,
        user_id: str,
        account_email: str,
        queued: ReplicaRecord,
        reported_actions: tuple[RecordSecretsAction, ...],
    ) -> None:
        """Make the write of :meth:`_push_record` once, sealing under the key this device holds now.

        Raises ``ImbueCloudKeyNotCurrentCliError``, having changed nothing,
        when the connector refuses the key the write names.
        """
        if self.cli is None:
            raise WorkspaceSyncError("workspace sync is not configured (no imbue_cloud CLI)")
        with self._lock:
            self._load_unlocked()
            record = self._records_by_user_id.get(user_id, {}).get(queued.agent_id)
            owed_change_count = self._owed_change_count_by_agent_id.get(queued.agent_id, 0)
        if record is None:
            logger.debug("Not writing machine record {}: it was removed on this device", queued.agent_id)
            return
        if is_record_too_new(record):
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
        sealing = self._account_sealing(user_id)
        judged_provider_kind = self.provider_kind_a_part_is_judged_by(record)
        dek = sealing.key_for(judged_provider_kind)
        is_part_change_waiting = dek is not None and self._is_part_change_waiting(record, dek)
        change = self._pending_change(user_id, record, None if is_part_change_waiting else dek, reported_actions)
        try:
            outcome, part_refusal_reason = self._write_owed_change(user_id, account_email, record, change, dek)
        except ImbueCloudRecordFormatTooNewCliError as e:
            self._keep_record_a_newer_app_wrote(user_id, record.agent_id, e.stored_record)
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE) from e
        answered = (
            _row_from_answer(outcome.stored_record, record)
            if outcome.stored_record is not None and outcome.is_stored_record_answered
            else record
        )
        is_part_left_owed = dek is None or is_part_change_waiting or part_refusal_reason is not None
        still_owed_actions = (
            record.pending_secrets_actions
            if sealing.is_part_sealable(judged_provider_kind) and is_part_left_owed
            else ()
        )
        unwritten_actions = (
            self._secrets_actions_an_earlier_build_left_unwritten(user_id, record, answered)
            if dek is not None and not change.secrets and not is_part_left_owed
            else ()
        )
        acked = self._with_parity_stamps(
            user_id,
            answered.model_copy_update(
                to_update(answered.field_ref().is_dirty, False),
                to_update(answered.field_ref().dirty_fields, ()),
                to_update(
                    answered.field_ref().pending_secrets_actions,
                    _owed_actions_with(still_owed_actions, unwritten_actions),
                ),
            ),
        )
        with self._lock:
            self._email_by_user_id[user_id] = account_email
            current = self._records_by_user_id.get(user_id, {}).get(record.agent_id)
            if current is None:
                return
            if part_refusal_reason is not None:
                self._note_owed_write_failure_unlocked(
                    record.agent_id,
                    part_refusal_reason,
                    blocked_at_revision=acked.revision,
                    blocked_under_key_check=compute_key_check(dek) if dek is not None else None,
                )
            elif not is_part_change_waiting:
                self._owed_write_failure_by_agent_id.pop(record.agent_id, None)
            else:
                # Nothing was tried on the part, so what was last found of it stands.
                pass
            if self._owed_change_count_by_agent_id.get(record.agent_id, 0) == owed_change_count:
                kept = acked
            elif current.is_dirty or current.pending_secrets_actions:
                kept = _still_owing(acked, current)
            else:
                # Another write has delivered the later change, and its answer is the newer record.
                kept = current
            if kept != current:
                self._set_record_unlocked(user_id, kept)

    def _is_part_change_waiting(self, record: ReplicaRecord, dek: bytes) -> bool:
        """Whether the actions a row owes were already found impossible on its record as it stands, under this key.

        They are then not tried again until the record's revision or the
        account's key has moved.
        """
        with self._lock:
            failure = self._owed_write_failure_by_agent_id.get(record.agent_id)
        return (
            failure is not None
            and failure.blocked_at_revision == record.revision
            and failure.blocked_under_key_check == compute_key_check(dek)
        )

    def _note_owed_write_failure_unlocked(
        self,
        agent_id: str,
        reason: str,
        blocked_at_revision: int | None,
        blocked_under_key_check: bytes | None,
    ) -> None:
        """Remember that the workspace's owed write failed, keeping when the failures still standing began."""
        earlier = self._owed_write_failure_by_agent_id.get(agent_id)
        self._owed_write_failure_by_agent_id[agent_id] = _OwedWriteFailure(
            reason=reason,
            failing_since=earlier.failing_since if earlier is not None else datetime.now(timezone.utc),
            blocked_at_revision=blocked_at_revision,
            blocked_under_key_check=blocked_under_key_check,
        )

    def _forget_part_change_wait(self, agent_id: str) -> None:
        """The record's encrypted part reads again, so a failure that waited on it no longer stands."""
        with self._lock:
            failure = self._owed_write_failure_by_agent_id.get(agent_id)
            if failure is not None and failure.blocked_at_revision is not None:
                del self._owed_write_failure_by_agent_id[agent_id]

    def _note_failed_push(self, agent_id: str, error: MindError) -> None:
        """Count a failed write of a workspace's record towards its tile's notice, when it is one that counts."""
        reason = _counted_write_failure_reason(error)
        if reason is None:
            return
        with self._lock:
            self._note_owed_write_failure_unlocked(
                agent_id, reason, blocked_at_revision=None, blocked_under_key_check=None
            )

    def record_write_failures(self, now: datetime) -> dict[str, str]:
        """Why each workspace's owed write to its record is failing, for those failing for the notice period or longer.

        Keyed by workspace agent id, for the tile chips. A write that
        succeeds takes its workspace out.
        """
        with self._lock:
            return {
                agent_id: failure.reason
                for agent_id, failure in self._owed_write_failure_by_agent_id.items()
                if now - failure.failing_since >= self.record_write_failure_notice_period
            }

    def _keep_record_a_newer_app_wrote(
        self, user_id: str, agent_id: str, stored_record: Mapping[str, Any] | None
    ) -> None:
        """Keep the record a refused write answered as one a newer app wrote, which makes it read-only here.

        As when a pull finds such a record, the change this device had not
        written is dropped, so the write is not sent again. A refusal that
        answered no record leaves the row for the next pull.
        """
        if stored_record is None or not is_record_too_new(replica_record_from_wire(dict(stored_record))):
            return
        with self._lock:
            current = self._records_by_user_id.get(user_id, {}).get(agent_id)
            if current is None:
                return
            logger.warning("Dropping unpushed local changes for machine {}: {}", agent_id, RECORD_TOO_NEW_MESSAGE)
            stored_row = _row_from_answer(stored_record, current)
            self._set_record_unlocked(
                user_id, stored_row.model_copy_update(to_update(stored_row.field_ref().pending_secrets_actions, ()))
            )

    def _secrets_actions_an_earlier_build_left_unwritten(
        self, user_id: str, written: ReplicaRecord, answered: ReplicaRecord
    ) -> tuple[RecordSecretsActionKind, ...]:
        """The actions that write what an earlier build changed in the secrets on this device and never wrote.

        An earlier build kept such a change as a whole encrypted part, rebuilt
        from this device's files, in its dirty row. A row of this build holds
        only the part the connector answered. So where a write that carried no
        encrypted part was accepted at ``written``'s own next revision, the
        record had not moved since this device last read it, and a part in
        ``written`` that differs from the answered one was rebuilt here. What
        this device's files still hold of it is owed to the record, which also
        keeps the record's older part from being applied over those files.

        A record that had moved is left as it is: nothing says which of the
        two changes is the later. No archive is owed for an env this device
        lacks, since a missing file is never a change.

        CLEANUP: remove with ``_with_dirty_fields_of_an_earlier_build``.
        """
        if written.encrypted_secrets is None or answered.encrypted_secrets is None:
            return ()
        if answered.encrypted_secrets == written.encrypted_secrets or answered.revision != written.revision + 1:
            return ()
        queued = self.decrypt_record_secrets(user_id, written)
        stored = self.decrypt_record_secrets(user_id, answered)
        if queued is None or stored is None:
            return ()
        local = self._collect_secrets_payload(user_id, written.agent_id, written.host_id, written.provider_kind)
        actions: list[RecordSecretsActionKind] = []
        local_env = local.restic_env if local is not None else None
        if local_env is not None and local_env == queued.restic_env and local_env != stored.restic_env:
            actions.append(RecordSecretsActionKind.SET_BACKUP_CREDENTIALS)
        local_access = _access_material_of(local)
        if (
            local_access
            and local_access == _access_material_of(queued)
            and local_access != _access_material_of(stored)
        ):
            actions.append(RecordSecretsActionKind.SET_HOST_ACCESS)
        return tuple(actions)

    def _with_parity_stamps(self, user_id: str, record: ReplicaRecord) -> ReplicaRecord:
        """``record`` with the digests of its secrets that this device's own files agree with."""
        if (
            record.encrypted_secrets is None
            or self._account_sealing(user_id).key_for(self.provider_kind_a_part_is_judged_by(record)) is None
        ):
            return record
        payload = self.decrypt_record_secrets(user_id, record)
        local = self._collect_secrets_payload(user_id, record.agent_id, record.host_id, record.provider_kind)
        if payload is None or local is None:
            return record
        updates: list[tuple[str, Any]] = []
        local_access_digest = _access_material_digest(local)
        if local_access_digest is not None and local_access_digest == _access_material_digest(payload):
            updates.append(to_update(record.field_ref().access_material_parity_hash, local_access_digest))
        local_content_hash = secrets_payload_content_hash(local)
        if local_content_hash == secrets_payload_content_hash(payload):
            updates.append(to_update(record.field_ref().secrets_content_hash, local_content_hash))
        return record.model_copy_update(*updates)

    def _keep_stamps(self, user_id: str, read: ReplicaRecord, stamped: ReplicaRecord) -> None:
        """Keep ``stamped``, which is the row ``read`` with what this device has worked out about it since.

        The stamps were worked out from files and a decrypted payload, outside
        the lock. A row that was changed on this device in that time is left
        as it is: writing ``stamped`` over it would drop a field or an action
        it has come to owe the connector. The next pass stamps the row it
        then finds.
        """
        if stamped == read:
            return
        with self._lock:
            if self._records_by_user_id.get(user_id, {}).get(read.agent_id) == read:
                self._set_record_unlocked(user_id, stamped)

    def _store_local_change(
        self,
        user_id: str,
        record: ReplicaRecord,
        secrets_actions: Sequence[RecordSecretsActionKind],
        # The row as it was before the change (None for a record this device had no row of), and the row now.
    ) -> tuple[ReplicaRecord | None, ReplicaRecord]:
        """Keep ``record``'s values in the replica, marking as dirty the fields they change and the actions owed.

        No action is owed to the encrypted part of a record the sealing rule excludes.
        """
        if is_record_too_new(record):
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
        owable_actions = secrets_actions if self._is_part_sealable(user_id, record) else ()
        with self._lock:
            self._load_unlocked()
            previous = self._records_by_user_id.get(user_id, {}).get(record.agent_id)
            if previous is not None and is_record_too_new(previous):
                raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
            changed = _row_with_local_change(previous, record, owable_actions)
            if changed != previous:
                self._set_owed_record_unlocked(user_id, changed)
        return previous, changed

    def _push_best_effort(self, user_id: str, account_email: str, record: ReplicaRecord) -> None:
        """Write a dirty row now when sync is configured, leaving it dirty for the reconcile on a failure.

        A failure includes this device's own key or backup env being
        unreadable. Whatever calls this has usually finished what it reports
        (a backup setup, a rename), and must not be failed by the report.
        """
        if self.cli is None or not (record.is_dirty or record.pending_secrets_actions):
            return
        try:
            self._push_record(user_id, account_email, record)
        except _PUSH_FAILURES as e:
            logger.warning("Queued machine record for {} (push failed: {})", record.agent_id, e)
            self._note_failed_push(record.agent_id, e)

    def _is_part_sealable(self, user_id: str, record: ReplicaRecord) -> bool:
        return is_record_part_sealable(
            self.key_state_of_account(user_id), self.provider_kind_a_part_is_judged_by(record)
        )

    def _is_push_owed(self, record: ReplicaRecord, sealing: _AccountSealing) -> bool:
        """Whether a row has something a push would do: a changed field, or owed actions to apply or to drop.

        Owed actions are applied by a device that may seal the record's part
        now, unless they wait for the record or the key to move, and are
        dropped where the sealing rule excludes the record.
        """
        if record.is_dirty:
            return True
        if not record.pending_secrets_actions:
            return False
        if not sealing.is_part_sealable(self.provider_kind_a_part_is_judged_by(record)):
            return True
        return sealing.key is not None and not self._is_part_change_waiting(record, sealing.key)

    def upsert_local_record(self, user_id: str, account_email: str, record: ReplicaRecord) -> None:
        """Keep the fields ``record`` changes and best-effort write them now.

        The change is the fields whose values differ from this device's row
        (for a record it has no row of, every field that says something). The
        encrypted part is not one of them: it changes only by an action. A
        failed push leaves the row dirty for the next reconcile. The
        synchronous sites (associate/disassociate) call the ``*_or_raise``
        variants instead.
        """
        _, dirty = self._store_local_change(user_id, record, ())
        self._push_best_effort(user_id, account_email, dirty)

    def seed_created_record(self, user_id: str, account_email: str, record: ReplicaRecord) -> None:
        """Keep a record for a workspace this device just created, with the key material the create left here.

        The first write is refused when the connector made a record of its own
        with the machine's lease, and is then built again on that record.
        """
        _, dirty = self._store_local_change(user_id, record, (RecordSecretsActionKind.FILL_MISSING,))
        self._push_best_effort(user_id, account_email, dirty)

    def _owe_secrets_action(self, agent_id: str, kind: RecordSecretsActionKind) -> tuple[str, ReplicaRecord] | None:
        """Mark ``kind`` as owed to ``agent_id``'s active record; returns its account and row, or None with no record.

        A record written by a newer app is left as stored, with a warning: the
        change it would be told of has already been made in the workspace. So
        is one the sealing rule excludes, whose credentials stay on this
        device: its row is returned as it is.
        """
        with self._lock:
            self._load_unlocked()
            for user_id, by_workspace in self._records_by_user_id.items():
                row = by_workspace.get(agent_id)
                if row is None or row.state != RECORD_STATE_ACTIVE:
                    continue
                if is_record_too_new(row):
                    logger.warning("Not telling machine record {} of {}: {}", agent_id, kind, RECORD_TOO_NEW_MESSAGE)
                    return None
                if not self._is_part_sealable(user_id, row):
                    return user_id, row
                owed = row.model_copy_update(
                    to_update(
                        row.field_ref().pending_secrets_actions,
                        _owed_actions_with(row.pending_secrets_actions, (kind,)),
                    ),
                    to_update(row.field_ref().is_dirty, True),
                )
                self._set_owed_record_unlocked(user_id, owed)
                return user_id, owed
        return None

    def set_backup_credentials(self, agent_id: str, account_email: str | None) -> None:
        """Tell ``agent_id``'s record that the workspace now uses the backup credentials this device holds.

        Called by whatever set the workspace's backups up or changed their
        destination, once that has succeeded. The credentials the record held
        before move to its archive when they open another repository.

        ``account_email`` is the signed-in account the record belongs to, or
        None when that account is signed out here: the change is then owed
        until it signs in. Does nothing for a workspace with no record.
        """
        owed = self._owe_secrets_action(agent_id, RecordSecretsActionKind.SET_BACKUP_CREDENTIALS)
        if owed is not None and account_email is not None:
            self._push_best_effort(owed[0], account_email, owed[1])

    def archive_backup_credentials(self, agent_id: str, account_email: str | None) -> None:
        """Tell ``agent_id``'s record that the workspace's backups were turned off on this device.

        The record keeps the credentials, in its archive: they hold the only
        password that opens their repository. ``account_email`` is as for
        :meth:`set_backup_credentials`.

        Until the archive is owed, the record's sync writes back an env this
        device lacks, and it can have done so while the backups were being
        turned off. Such an env is archived again here, or this device would
        go on reading the workspace's backups as set up.
        """
        owed = self._owe_secrets_action(agent_id, RecordSecretsActionKind.ARCHIVE_BACKUP_CREDENTIALS)
        if owed is None:
            return
        try:
            archived_path = archive_canonical_env_after_earlier_archives(self.paths, AgentId(agent_id))
        except BackupProvisioningError as e:
            logger.warning("Could not archive the backup env put back for machine {}: {}", agent_id, e)
        else:
            if archived_path is not None:
                logger.info("Archived the backup env put back for machine {} as {}", agent_id, archived_path.name)
        if account_email is not None:
            self._push_best_effort(owed[0], account_email, owed[1])

    def set_local_doorway_answer_key(self, agent_id: str, account_email: str | None) -> None:
        """Tell ``agent_id``'s record the key this computer's doorway signs answers with, when that doorway serves the workspace.

        Called once a workspace has been given web access: this computer's
        doorway is the one that serves a workspace it hosts from then on.
        Nothing is written when the record already names the key, or for a
        workspace this computer's doorway does not serve
        (``local_doorway_answer_key_for``).

        ``account_email`` is as for :meth:`set_backup_credentials`. Does
        nothing for a workspace with no record.
        """
        owed = self._owe_secrets_action(agent_id, RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY)
        if owed is not None and account_email is not None:
            self._push_best_effort(owed[0], account_email, owed[1])

    def set_reported_doorway_answer_key(
        self, agent_id: str, account_email: str | None, doorway_answer_key: str
    ) -> bool:
        """Have ``agent_id``'s record name ``doorway_answer_key``, which the doorway of its own machine has just reported.

        The write is made now or not at all, and only where the record names
        another key, or none. Nothing is owed for later: a machine's doorway
        can come to sign with another key, and another device may have named
        that one since, so a key remembered here must never be written.

        Returns False when the write is still to be made, by asking the
        doorway for its key again: the workspace has no record here yet, its
        account is signed out here (``account_email`` is None), the
        connector could not be reached or refused, or the account's key
        could not be read from its file. True otherwise, which includes a
        record this device does not write the encrypted part of: one a newer
        app wrote, and one of an account whose key this device does not hold
        (it is locked here, or has no master password), for which the write
        drops the action. Such a record gets the key the next time the
        doorway reports it to a device that can write it.
        """
        found = self.find_active_record(agent_id)
        if found is None or account_email is None:
            return False
        user_id, record = found
        if is_record_too_new(record):
            return True
        action = RecordSecretsAction(
            action=RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY, doorway_answer_key=doorway_answer_key
        )
        try:
            self._push_record(user_id, account_email, record, (action,))
        except _PUSH_FAILURES as e:
            logger.warning("Could not write the answer key the doorway of machine {} reported: {}", agent_id, e)
            return False
        return True

    def backup_credentials_digest_in_record(self, agent_id: str) -> str | None:
        """The digest of the backup credentials ``agent_id``'s record says the workspace uses; ``""`` for none.

        The digest a workspace answers of its own ``restic.env`` (``env_content_sha256``), so the two compare.
        None when there is nothing to compare: the workspace has no active record, the record's encrypted
        part is not one this device may write now (the sealing rule excludes it, the account is locked here,
        or its default key has not been compared in this run), it is in a format this app does not know, or
        this device already owes the record a change of these credentials.
        """
        found = self.find_active_record(agent_id)
        if found is None:
            return None
        user_id, record = found
        if is_record_too_new(record) or _BACKUP_CREDENTIALS_ACTIONS.intersection(record.pending_secrets_actions):
            return None
        if self._account_sealing(user_id).key_for(self.provider_kind_a_part_is_judged_by(record)) is None:
            return None
        if record.encrypted_secrets is None:
            return ""
        payload = self.decrypt_record_secrets(user_id, record)
        if payload is None or payload.payload_format > SUPPORTED_PAYLOAD_FORMAT:
            return None
        return env_content_sha256(payload.restic_env) if payload.restic_env is not None else ""

    def is_backup_credentials_change_refused(self, agent_id: str) -> bool:
        """Whether ``agent_id``'s active record takes no change of its backup credentials from this app.

        True for a record, or an encrypted part, in a format above what this app knows. A newer app wrote
        it, this app leaves it as stored, and the credentials it names are written back to a device that
        holds none: for such a record this device's copy follows the record.
        """
        found = self.find_active_record(agent_id)
        if found is None:
            return False
        user_id, record = found
        if is_record_too_new(record):
            return True
        payload = self.decrypt_record_secrets(user_id, record)
        return payload is not None and payload.payload_format > SUPPORTED_PAYLOAD_FORMAT

    def _change_named_field(
        self,
        agent_id: str,
        # Given the row as it now stands, the ``to_update`` pair for the field, or None when it already holds the value.
        update_of: Callable[[ReplicaRecord], tuple[str, Any] | None],
    ) -> tuple[str, ReplicaRecord] | None:
        """Give one field of ``agent_id``'s active record a value chosen on this device, owed to the connector.

        Returns the record's account and row, or None for a workspace with no
        record. Raises ``WorkspaceRecordTooNewError`` for a record this app
        may not write.
        """
        with self._lock:
            self._load_unlocked()
            for user_id, by_workspace in self._records_by_user_id.items():
                row = by_workspace.get(agent_id)
                if row is None or row.state != RECORD_STATE_ACTIVE:
                    continue
                if is_record_too_new(row):
                    raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
                update = update_of(row)
                if update is None:
                    return user_id, row
                changed = _with_changed_fields(row, update)
                self._set_owed_record_unlocked(user_id, changed)
                return user_id, changed
        return None

    def set_display_name(self, agent_id: str, account_email: str | None, display_name: str) -> None:
        """Write a rename made on this device to ``agent_id``'s record, which is the truth for the name.

        ``account_email`` is the signed-in account the record belongs to, or
        None when it is signed out here. The change is owed to the record
        until a write reaches the connector. Does nothing for a workspace
        with no record: the label inside its machine is then the truth.
        """
        changed = self._change_named_field(
            agent_id,
            lambda row: (
                to_update(row.field_ref().display_name, display_name) if row.display_name != display_name else None
            ),
        )
        if changed is not None and account_email is not None:
            self._push_best_effort(changed[0], account_email, changed[1])

    def set_color(self, agent_id: str, account_email: str | None, color: str) -> None:
        """Write a recolour made on this device to ``agent_id``'s record; as :meth:`set_display_name`."""
        changed = self._change_named_field(
            agent_id, lambda row: to_update(row.field_ref().color, color) if row.color != color else None
        )
        if changed is not None and account_email is not None:
            self._push_best_effort(changed[0], account_email, changed[1])

    def label_correction_for(
        self, user_id: str, agent_id: str, resolver: BackendResolverInterface
    ) -> "WorkspaceLabelCorrection | None":
        """What the labels inside ``agent_id``'s machine have to be given to say what its record says, or None.

        Only for a workspace this device may write to: one in its discovery,
        whose record it may write and no other device hosts. The name of a
        record nobody has written since its machine was leased is not one a
        user chose, so no label follows it.

        A pull leaves a dirty row as it is, so a field of such a row that was
        not changed on this device may be older than the record, and no label
        follows it until the row has been written.
        """
        with self._lock:
            self._load_unlocked()
            record = self._records_by_user_id.get(user_id, {}).get(agent_id)
        if record is None or not self._is_refreshable_from_here(record, resolver):
            return None
        if _is_untouched_lease_record(record):
            return None
        typed_agent_id = AgentId(agent_id)
        is_name_current = not record.is_dirty or "display_name" in record.dirty_fields
        display_name = (
            record.display_name
            if is_name_current
            and record.display_name
            and record.display_name != resolver.get_workspace_name(typed_agent_id)
            else None
        )
        is_color_current = not record.is_dirty or "color" in record.dirty_fields
        record_color = normalize_workspace_color(record.color) if record.color is not None else None
        color = (
            record_color
            if is_color_current
            and record_color is not None
            and record_color != resolver.get_workspace_color(typed_agent_id)
            else None
        )
        if display_name is None and color is None:
            return None
        return WorkspaceLabelCorrection(agent_id=agent_id, display_name=display_name, color=color)

    def list_label_corrections(
        self, user_id: str, resolver: BackendResolverInterface
    ) -> tuple["WorkspaceLabelCorrection", ...]:
        """The account's workspaces whose labels differ from their records' name or colour."""
        corrections = (
            self.label_correction_for(user_id, record.agent_id, resolver) for record in self.list_records(user_id)
        )
        return tuple(correction for correction in corrections if correction is not None)

    def _is_refreshable_from_here(self, record: ReplicaRecord, resolver: BackendResolverInterface) -> bool:
        """Whether this device's discovery may be folded into ``record``, and its record into the machine's labels.

        True for an ACTIVE row this app may write whose workspace is in local
        discovery: this device's own rows and the account-synced ones, which
        every signed-in device discovers. A row another device hosts is never
        this one's to rewrite, even when a stale discovery view still lists
        its machine here: rebuilding it would stamp this device as the host
        and the two devices would then flip the row back and forth.
        """
        if record.state != RECORD_STATE_ACTIVE or is_record_too_new(record):
            return False
        if record.hosting_device_id is not None and record.hosting_device_id != self.device_id:
            return False
        return record.agent_id in {str(aid) for aid in resolver.list_known_workspace_ids()}

    def associate_workspace_or_raise(
        self, user_id: str, account_email: str, agent_id: str, resolver: BackendResolverInterface
    ) -> None:
        """Create + push the record binding ``agent_id`` to the account (requires connectivity).

        Raises ``WorkspaceSyncError`` when the workspace isn't locally known or
        the push fails -- the caller surfaces this to the settings action. A
        push that cannot read this device's own key or backup env raises
        ``SyncCryptoError`` or ``BackupProvisioningError`` as it is. A push
        that fails for any reason leaves the replica as it was.
        """
        record = self.build_record_from_resolver(user_id, agent_id, resolver)
        if record is None:
            raise WorkspaceSyncError(f"workspace {agent_id} is not in local discovery; cannot associate it")
        existing = self.find_active_record(agent_id)
        if existing is not None and existing[0] != user_id:
            raise WorkspaceSyncError(
                "workspace is associated with another account; disassociate it first, then associate"
            )
        previous, dirty = self._store_local_change(user_id, record, (RecordSecretsActionKind.FILL_MISSING,))
        try:
            self._push_record(user_id, account_email, dirty)
        except ImbueCloudCliError as e:
            self._put_row_back(user_id, record.agent_id, previous)
            raise WorkspaceSyncError(f"could not push the association to the connector: {e}") from e
        except (WorkspaceSyncError, SyncCryptoError, BackupProvisioningError):
            self._put_row_back(user_id, record.agent_id, previous)
            raise

    def _put_row_back(self, user_id: str, agent_id: str, previous: ReplicaRecord | None) -> None:
        """Undo a local change that had to reach the connector and did not."""
        with self._lock:
            if previous is None:
                self._drop_record_unlocked(user_id, agent_id)
            else:
                self._set_record_unlocked(user_id, previous)

    def disassociate_workspace_or_raise(self, user_id: str, account_email: str, agent_id: str) -> None:
        """Remove the record binding ``agent_id`` to the account (requires connectivity)."""
        found = self.find_active_record(agent_id)
        if found is None or found[0] != user_id:
            return
        _, record = found
        if is_record_too_new(record):
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
        if self.cli is None:
            raise WorkspaceSyncError("workspace sync is not configured (no imbue_cloud CLI)")
        try:
            self.cli.sync_record_delete(account_email, record.agent_id)
        except ImbueCloudCliError as e:
            raise WorkspaceSyncError(f"could not remove the record from the connector: {e}") from e
        with self._lock:
            self._drop_record_unlocked(user_id, record.agent_id)

    def tombstone_record(self, user_id: str, account_email: str, agent_id: str) -> None:
        """Mark ``agent_id``'s record DESTROYED (kept, with secrets, for backup access).

        Stamps ``destroyed_at`` locally so the row ages toward the backup
        reaper even before (or without) a successful push; the server's own
        stamp replaces it on the next pull.
        """
        found = self.find_active_record(agent_id)
        if found is None or found[0] != user_id:
            return
        _, record = found
        if is_record_too_new(record):
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
        tombstoned = _with_changed_fields(
            record,
            to_update(record.field_ref().state, RECORD_STATE_DESTROYED),
            to_update(record.field_ref().destroyed_at, datetime.now(timezone.utc).isoformat()),
        )
        with self._lock:
            self._set_owed_record_unlocked(user_id, tombstoned)
        self._push_best_effort(user_id, account_email, tombstoned)

    def remove_record_or_raise(self, user_id: str, account_email: str, workspace_id: str) -> None:
        """Remove a record outright by workspace id (the reapers' cleanup once its backup is gone)."""
        self._remove_from_connector_or_raise(
            user_id, workspace_id, lambda cli: cli.sync_record_delete(account_email, workspace_id)
        )
        with self._lock:
            self._drop_record_unlocked(user_id, workspace_id)

    def retire_record_or_raise(self, user_id: str, account_email: str, workspace_id: str) -> None:
        """Take a record off the active list without giving up its backups (the remove-from-list control).

        The connector keeps a record holding anything to recover as a destroyed
        tombstone -- it moves to "recently destroyed", restorable through the
        retention window -- and deletes only an untouched stub. Refused like a
        removal while the workspace still holds its cloud lease.
        """
        existing, is_tombstone_kept = self._remove_from_connector_or_raise(
            user_id, workspace_id, lambda cli: cli.sync_record_retire(account_email, workspace_id)
        )
        with self._lock:
            if not is_tombstone_kept or existing is None:
                self._drop_record_unlocked(user_id, workspace_id)
                return
            if existing.state != RECORD_STATE_ACTIVE:
                # The connector leaves an existing tombstone (and its retention clock) as it is.
                return
            # Mirror the connector's tombstone until the next pull replaces it
            # with the server's own stamp.
            self._set_record_unlocked(
                user_id,
                existing.model_copy_update(
                    to_update(existing.field_ref().state, RECORD_STATE_DESTROYED),
                    to_update(
                        existing.field_ref().destroyed_at,
                        existing.destroyed_at or datetime.now(timezone.utc).isoformat(),
                    ),
                    to_update(existing.field_ref().revision, existing.revision + 1),
                    to_update(existing.field_ref().is_dirty, False),
                ),
            )

    def _remove_from_connector_or_raise(
        self, user_id: str, workspace_id: str, connector_call: Callable[[ImbueCloudCli], _RemovalResultT]
    ) -> tuple[ReplicaRecord | None, _RemovalResultT]:
        """Run a record-removing connector call; returns the local record as it was, plus the call's result."""
        with self._lock:
            self._load_unlocked()
            existing = self._records_by_user_id.get(user_id, {}).get(workspace_id)
        if existing is not None and is_record_too_new(existing):
            raise WorkspaceRecordTooNewError(RECORD_TOO_NEW_MESSAGE)
        if self.cli is None:
            raise WorkspaceSyncError("workspace sync is not configured (no imbue_cloud CLI)")
        try:
            result = connector_call(self.cli)
        except ImbueCloudLeaseActiveCliError as e:
            raise WorkspaceRecordLeaseActiveError(str(e)) from e
        except ImbueCloudCliError as e:
            raise WorkspaceSyncError(f"could not remove the record from the connector: {e}") from e
        return existing, result

    def pull(self, user_id: str, account_email: str) -> SyncPullOutcome | None:
        """Merge the server's records into the replica (local dirty rows win until pushed).

        A row this device has stored or removed since the listing was asked
        for is left as it is too: the listing may have been read before that
        change reached the connector, and would put back what a write
        replaced, drop a record first written in that time, or put back a
        record removed in it. The next pull reads a listing that is newer
        than the change.

        Returns what the server reported alongside the records when it was
        reached and its records merged; None when sync is unconfigured or the
        connector was unreachable, so callers can distinguish "the account has
        no records" from "the records could not be fetched".
        """
        if self.cli is None:
            return None
        with self._lock:
            write_count_before_listing = dict(self._replica_write_count_by_agent_id)
        try:
            pulled = self.cli.sync_records_pull(account_email)
        except ImbueCloudCliError as e:
            logger.warning("Could not pull machine records for {}: {}", account_email, e)
            return None
        wire_records = pulled.records
        with self._lock:
            self._load_unlocked()
            self._email_by_user_id[user_id] = account_email
            by_workspace = self._records_by_user_id.setdefault(user_id, {})
            server_workspace_ids = set()
            ids_written_since_listing = {
                agent_id
                for agent_id, write_count in self._replica_write_count_by_agent_id.items()
                if write_count != write_count_before_listing.get(agent_id, 0)
            }
            for wire in wire_records:
                record = replica_record_from_wire(wire)
                server_workspace_ids.add(record.agent_id)
                local = by_workspace.get(record.agent_id)
                is_written_since_listing = record.agent_id in ids_written_since_listing
                if local is None:
                    if not is_written_since_listing:
                        by_workspace[record.agent_id] = record
                    continue
                if (local.is_dirty or is_written_since_listing) and not is_record_too_new(record):
                    continue
                # What only this device knows about the record (the digests of
                # what it last agreed with, the revision it last applied, the
                # backup location no answer carries, and the actions a locked
                # device still owes) must survive server rows replacing local
                # ones -- otherwise every pull would reset the producer's
                # change tracking and re-open the importer's revision gate.
                merged = _row_from_answer(wire, local)
                if is_record_too_new(record) and (local.is_dirty or local.pending_secrets_actions):
                    # The server row was written at a newer record format, so
                    # this app can never push the pending local change (the
                    # connector's terminal record_format_too_new refusal), and
                    # keeping the row dirty would block every future pull of
                    # it. The server row wins; the record becomes read-only
                    # here per the write-lock gates. An action it owes goes
                    # too: kept, it would be applied once the app is updated,
                    # with this device's files as they are by then.
                    logger.warning(
                        "Dropping unpushed local changes for machine {}: {}", record.agent_id, RECORD_TOO_NEW_MESSAGE
                    )
                    merged = merged.model_copy_update(to_update(merged.field_ref().pending_secrets_actions, ()))
                by_workspace[record.agent_id] = merged
            # A row the server no longer has (deleted elsewhere) drops out of
            # the replica unless it has unpushed local changes.
            for workspace_id in list(by_workspace.keys()):
                if workspace_id in server_workspace_ids or workspace_id in ids_written_since_listing:
                    continue
                if not by_workspace[workspace_id].is_dirty:
                    del by_workspace[workspace_id]
            self._save_unlocked(user_id)
        return SyncPullOutcome(
            shared_agent_ids=pulled.shared_agent_ids, shared_with_me_matches=pulled.shared_with_me_matches
        )

    def push_dirty(self, user_id: str, account_email: str) -> None:
        sealing = self._account_sealing(user_id)
        for record in self.list_records(user_id):
            if not self._is_push_owed(record, sealing):
                continue
            if is_record_too_new(record):
                logger.warning("Not pushing machine record {}: {}", record.agent_id, RECORD_TOO_NEW_MESSAGE)
                continue
            try:
                self._push_record(user_id, account_email, record)
            except _PUSH_FAILURES as e:
                logger.warning("Deferred dirty record push for {}: {}", record.agent_id, e)
                self._note_failed_push(record.agent_id, e)

    def push_all_secrets(self, user_id: str, account_email: str, resolver: BackendResolverInterface) -> None:
        """Fill the secrets of locally-discovered ACTIVE records that carry none yet (a master password was just set).

        These are the rows whose secrets stayed on this machine while the
        account had no master password, which the sealing rule now lets this
        device write. Rows that already carry secrets stay untouched: setting
        the password sealed them again under the new key.
        """
        known_ids = {str(aid) for aid in resolver.list_known_workspace_ids()}
        for record in self.list_records(user_id):
            if record.agent_id not in known_ids:
                continue
            owed = self._owe_fill_to_a_row_without_secrets(user_id, record.agent_id)
            if owed is not None:
                self._push_best_effort(user_id, account_email, owed)

    def _owe_fill_to_a_row_without_secrets(self, user_id: str, agent_id: str) -> ReplicaRecord | None:
        """Mark ``FILL_MISSING`` as owed to ``agent_id``'s row; returns the row, or None when it is not one to fill.

        The row is read here and not by the caller, which has been writing
        other rows since it listed this one: a rename or a tombstone made in
        that time is then part of the row, and not a difference the listed
        copy would undo.
        """
        with self._lock:
            self._load_unlocked()
            row = self._records_by_user_id.get(user_id, {}).get(agent_id)
            if row is None or row.state != RECORD_STATE_ACTIVE:
                return None
            if row.encrypted_secrets is not None or is_record_too_new(row):
                return None
            if not self._is_part_sealable(user_id, row):
                return None
            owed = _row_with_local_change(row, row, (RecordSecretsActionKind.FILL_MISSING,))
            if owed != row:
                self._set_owed_record_unlocked(user_id, owed)
        return owed

    def materialize_env_from_record(self, agent_id: str) -> bool:
        """Write ``backup_envs/<agent_id>.env`` from the record's synced secrets, if possible.

        Covers backup status/export for workspaces this device never
        provisioned (hosted on another device, or destroyed elsewhere).
        Returns True when an env file now exists (either it already did, or
        it was just materialized); False when there is no record, no synced
        secrets, or the account is locked on this device.
        """
        if read_canonical_env(self.paths, AgentId(agent_id)) is not None:
            return True
        found = self.find_record_any_state(agent_id)
        if found is None:
            return False
        user_id, record = found
        if _BACKUP_CREDENTIALS_ACTIONS.intersection(record.pending_secrets_actions):
            # This device changed the credentials since the record was last
            # written, so the record's copy is the older one.
            return False
        payload = self.decrypt_record_secrets(user_id, record)
        if payload is None or payload.restic_env is None:
            return False
        write_canonical_env(self.paths, AgentId(agent_id), payload.restic_env)
        logger.info("Materialized the backup env for {} from its synced machine record", agent_id)
        return True

    # SSH material consumption
    def _host_access_paths(self, user_id: str, provider_kind: str, host_id: str) -> HostAccessPaths | None:
        """Where ``host_id``'s access material lives under this profile, or None while mngr is uninitialized,
        the provider has no synced layout, or the host id does not parse."""
        profile_dir = resolve_mngr_profile_dir(self._effective_mngr_host_dir())
        typed_host_id = _record_host_id_or_none(host_id)
        if profile_dir is None or typed_host_id is None:
            return None
        instance_name = provider_instance_name_for_synced_row(user_id, provider_kind)
        return host_access_paths(profile_dir, instance_name, typed_host_id)

    def _is_host_access_materializable_here(self, provider_kind: str) -> bool:
        """Whether this device holds a provider block that would read the host's material once written.

        The account instance exists while the account is signed in; a connection
        instance exists while its credentials are usable here. docker, lima, and
        vultr hosts live on their hosting device and nothing here could reach
        them yet, so their material is carried but not laid down.
        """
        if provider_kind.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX):
            return True
        if self.connection_store is None or not is_connection_instance_name(provider_kind):
            return False
        found = self.connection_store.find_active_connection_by_instance_name(provider_kind)
        if found is None:
            return False
        owner_user_id, connection_record = found
        return self.connection_store.availability(owner_user_id, connection_record) is ConnectionAvailability.AVAILABLE

    def host_access_key_path(self, user_id: str, record: ReplicaRecord) -> Path | None:
        """The private key that would open the record's host from this device, or None when its provider has no
        synced layout (or mngr is uninitialized here, or the host id does not parse)."""
        access_paths = self._host_access_paths(user_id, record.provider_kind, record.host_id)
        if access_paths is None:
            return None
        return access_paths.per_host_dir / access_paths.agent_key_file_name

    def ssh_material_errors(self) -> dict[str, str]:
        """Last materialization failure per workspace agent id (for the tile chips)."""
        with self._lock:
            return dict(self._ssh_material_error_by_agent_id)

    def _set_ssh_material_error(self, agent_id: str, error: str) -> None:
        with self._lock:
            self._ssh_material_error_by_agent_id[agent_id] = error

    def _clear_ssh_material_error(self, agent_id: str) -> None:
        with self._lock:
            self._ssh_material_error_by_agent_id.pop(agent_id, None)

    def materialize_account_synced_secrets(self, user_id: str, account_email: str) -> bool:
        """Materialize the account's synced secrets into their local consumers.

        For every ACTIVE record: eagerly materialize a missing backup env, then
        apply the record's payload when it is new to this device (see
        :meth:`_materialize_record_secrets`) -- converging a drifted backup env
        for any provider kind, and (for rows whose provider instance holds
        usable credentials here, see :meth:`_is_host_access_materializable_here`)
        laying the synced host access material down under the provider
        instance so discovery can reach hosts created on another install (and
        converging hosts created here whose material another install has since
        advanced, e.g. by adopting the host). Also sweeps the key dirs of
        tombstoned rows hosted elsewhere (:meth:`_sweep_orphaned_ssh_key_dirs`).
        No-op while the account is locked. Returns True when SSH material was
        created or changed, so the caller can bounce discovery.
        """
        if not dek_store.is_account_unlocked(self.paths, user_id):
            return False
        is_ssh_material_changed = False
        for record in self.list_records(user_id):
            if record.state != RECORD_STATE_ACTIVE:
                continue
            if record.encrypted_secrets is not None:
                self.materialize_env_from_record(record.agent_id)
            is_ssh_material_changed = (
                self._materialize_record_secrets(user_id, account_email, record) or is_ssh_material_changed
            )
        self._sweep_orphaned_ssh_key_dirs(user_id)
        return is_ssh_material_changed

    def _materialize_record_secrets(self, user_id: str, account_email: str, record: ReplicaRecord) -> bool:
        """Apply one record's synced secrets to their local consumers; returns True when SSH files changed.

        The whole application is gated on the record's revision (the local-only
        ``last_applied_secrets_revision`` stamp): a record this device already
        applied -- or an older one -- is skipped outright, so it can neither
        clobber nor re-stamp newer local material (e.g. a key rotation or a
        backup re-provision run on this machine that the record has not caught
        up to). Only a pushed change whose payload actually differs from what
        this device last held re-opens the gate: an advanced revision alone is
        not enough, because a metadata-only push from another device (e.g. a
        rename) carries the unchanged secrets blob, and re-applying it would
        clobber the local material all the same.

        When the gate opens, the full payload is applied, apart from a part
        this device still owes the record an action on (its own files are the
        newer ones there):

        - the canonical backup env is replaced when the payload carries one
          that differs, and is archived first when it opens another
          repository, since it may hold the only copy of that repository's
          password. A payload without one, whose archive holds this device's
          env's repository, means the workspace's backups were turned off on
          another device: the env is then archived here too, never deleted.
          Any other local env is left alone, as is every local env under a
          payload of a format this app does not know. This is the convergence
          path for every provider kind: a device holding a stale env picks up
          the record's rotated one here.
        - for rows whose provider this device holds -- created here included --
          the host access material (the per-host files and the host-key pins,
          in the backend's layout) is applied: pins go through the host-key
          store as user-origin material with replace-by-(endpoint, keytype)
          semantics, so a stale first-ordered pin can never shadow the live key
          and later local bootstrap writes can never displace what the record
          established. A lease held here grants no standing authority over the
          trust material: another install can legitimately advance it (adopting
          the host rotates its sshd keys, and the synced record is the channel
          that rotated material arrives through); what protects this install's
          own newer, not-yet-pushed material is the revision + content-hash
          gate, not the lease. Missing files (a swept and re-created host dir)
          re-open the gate regardless of the revision, as do record pins whose
          endpoints still hold only absent-or-bootstrap pins (a device whose
          earlier client skipped the apply while stamping the revision).

        A successful application also stamps the digests of what this device
        and the record now agree on (:meth:`_with_parity_stamps`): local
        material mirrors the record, so a later local change (e.g. ``mngr
        imbue_cloud hosts rotate`` run here) is read by the periodic sync as
        this device's own and written to the record -- without this, only the
        original contributor could ever propagate rotated material. A digest
        is only stamped for material the local files truly match, so a device
        holding other material stays ineligible to write its view over the
        record's.
        """
        if record.encrypted_secrets is None:
            self._clear_ssh_material_error(record.agent_id)
            return False
        is_account_synced_row = is_account_synced_provider(record.provider_kind, self.connection_store)
        payload = self.decrypt_record_secrets(user_id, record)
        if payload is None:
            if is_account_synced_row:
                self._set_ssh_material_error(record.agent_id, "Could not decrypt the synced secrets for this machine.")
            return False

        is_backup_env_owed = bool(_BACKUP_CREDENTIALS_ACTIONS.intersection(record.pending_secrets_actions))
        is_access_material_owed = bool(_ACCESS_MATERIAL_ACTIONS.intersection(record.pending_secrets_actions))

        # The host access half applies wherever this device holds the row's provider.
        access_paths = (
            self._host_access_paths(user_id, record.provider_kind, record.host_id)
            if self._is_host_access_materializable_here(record.provider_kind) and not is_access_material_owed
            else None
        )
        material = host_access_material_from_payload(payload)
        if access_paths is not None and payload.ssh_private_key is not None and material is None:
            self._set_ssh_material_error(record.agent_id, "The synced SSH key for this machine could not be parsed.")
            return False
        is_access_applicable = access_paths is not None and material is not None

        # The revision gate (with the escape hatches: missing files, and record
        # pins the store never absorbed).
        payload_content_hash = secrets_payload_content_hash(payload)
        is_payload_new_here = payload_content_hash != record.secrets_content_hash
        is_due = record.revision > (record.last_applied_secrets_revision or 0) and is_payload_new_here
        if is_access_applicable:
            assert access_paths is not None and material is not None
            is_due = is_due or is_host_access_material_missing_locally(access_paths, material)
        if not is_due:
            self._clear_ssh_material_error(record.agent_id)
            return False

        # The env half: replace-on-difference, and archive when the record archived it.
        if not is_backup_env_owed:
            try:
                self._apply_record_backup_env(record, payload)
            except BackupProvisioningError as e:
                # No stamp: the gate stays open so the next pass retries.
                logger.warning("Could not converge the backup env for machine {}: {}", record.agent_id, e)
                return False

        # The host access half: the per-host files, then the pins through the store.
        is_changed = False
        if is_access_applicable:
            assert access_paths is not None and material is not None
            try:
                is_changed = materialize_host_access_material(access_paths, material)
            except (MngrError, OSError) as e:
                logger.warning("Could not materialize host access material for machine {}: {}", record.agent_id, e)
                self._set_ssh_material_error(record.agent_id, f"Could not write the host access material: {e}")
                return False

        # Stamp the local-only tracking fields: the gate closes at this
        # revision, and the digests record each part of the payload that the
        # local material now mirrors. Without parity (e.g. local material the
        # record has not caught up to), the previous digests are kept, so a
        # device holding other material stays ineligible to write its view.
        stamped = self._with_parity_stamps(
            user_id,
            record.model_copy_update(to_update(record.field_ref().last_applied_secrets_revision, record.revision)),
        )
        self._keep_stamps(user_id, record, stamped)
        if is_changed:
            logger.info(
                "Materialized synced host access material for machine {} at {}",
                record.agent_id,
                access_paths.per_host_dir if access_paths is not None else None,
            )
        if is_access_applicable:
            self._clear_ssh_material_error(record.agent_id)
        return is_changed

    def _apply_record_backup_env(self, record: ReplicaRecord, payload: WorkspaceSecretsPayload) -> None:
        """Bring this device's backup env in line with a record's payload."""
        agent_id = AgentId(record.agent_id)
        local_env = read_canonical_env(self.paths, agent_id)
        if payload.restic_env is not None:
            if local_env == payload.restic_env:
                return
            if replace_canonical_env(self.paths, agent_id, payload.restic_env):
                logger.info(
                    "Kept the backup env of machine {} as an archive: its record names another repository", agent_id
                )
            logger.info("Converged the backup env for machine {} to its synced record", record.agent_id)
            return
        if payload.payload_format > SUPPORTED_PAYLOAD_FORMAT:
            # A newer app may keep the credentials where this one does not look.
            return
        if local_env is None or repository_of_env(local_env) not in (payload.restic_env_archived or {}):
            return
        archive_canonical_env_after_earlier_archives(self.paths, agent_id)
        logger.info("Archived the backup env for machine {}: its backups were turned off", record.agent_id)

    def _sweep_orphaned_ssh_key_dirs(self, user_id: str) -> None:
        """Delete the per-host key dirs of the account's tombstoned rows, in every synced layout.

        Keyed on the record being a tombstone, positive evidence that the
        workspace is gone, never on the absence of an active record: only the
        imbue_cloud layout carries a ``lease.json`` liveness signal, and a long
        cloud create can outlive any modification-time grace. A provider's own
        destroy removes the per-host dir of a host destroyed here, so this
        reaches the material of workspaces destroyed on another device: rows
        this device hosts are skipped, whatever their provider. A lima, docker
        or vultr dir exists on its hosting device alone and is never re-laid,
        and a row on a local-profile connection is tombstoned by local
        discovery alone (``_tombstone_definitively_absent``), which
        ``_resurrect_locally_hosted_tombstones`` may still overturn on the next
        pass; sweeping such a dir would cost a live host its only client key.
        Of the rest, only the material this device lays down from the record
        is swept (:meth:`_is_host_access_materializable_here`). A dir still
        holding a lease this device owns is kept; the host's pins in a
        provider-wide store are left, since they are keyed by endpoint and a
        later host at that endpoint replaces them.
        """
        for record in self.list_records(user_id):
            if record.state != RECORD_STATE_DESTROYED or record.hosting_device_id == self.device_id:
                continue
            if not self._is_host_access_materializable_here(record.provider_kind):
                continue
            access_paths = self._host_access_paths(user_id, record.provider_kind, record.host_id)
            if access_paths is None or not access_paths.per_host_dir.is_dir():
                continue
            if (access_paths.per_host_dir / _LEASE_META_FILENAME).is_file():
                continue
            logger.info(
                "Sweeping the {} key dir {} of a destroyed workspace", access_paths.layout, access_paths.per_host_dir
            )
            shutil.rmtree(access_paths.per_host_dir, ignore_errors=True)

    def find_record_any_state(self, agent_id: str) -> tuple[str, ReplicaRecord] | None:
        """Like :meth:`find_active_record` but tombstoned records count too (backup access)."""
        fallback: tuple[str, ReplicaRecord] | None = None
        for user_id, records in self.list_all_records().items():
            for record in records:
                if record.agent_id != str(agent_id):
                    continue
                if record.state == RECORD_STATE_ACTIVE:
                    return user_id, record
                fallback = (user_id, record)
        return fallback

    def locked_account_user_ids(self, signed_in_user_ids: Sequence[str]) -> list[str]:
        """The signed-in accounts that are locked on this device: each has a master password, and its key is not here.

        These are the accounts the unlock banner prompts for. An account
        whose master password the connector no longer stores is not one of
        them, even with no key here: there is no bundle for a password to
        unlock (:meth:`is_master_password_removal_unconfirmed`).
        """
        return [
            user_id
            for user_id in signed_in_user_ids
            if dek_store.is_account_locked(self.paths, user_id)
            and not self.is_master_password_removal_unconfirmed(user_id)
        ]

    # The account's key
    def default_key_of_account(self, user_id: str, account_email: str) -> bytes:
        """The account's default key: the one this run of the app remembers, or else fetched from the connector.

        It is fetched again only where it may have stopped being current,
        which a rotation of the connector's secret makes it: by
        :meth:`fetch_default_key_of_account`. Raises as that does.
        """
        with self._key_lock:
            remembered = self._default_key_by_user_id.get(user_id)
        if remembered is not None:
            return remembered
        return self.fetch_default_key_of_account(user_id, account_email)

    def fetch_default_key_of_account(self, user_id: str, account_email: str) -> bytes:
        """The account's default key as the connector answers it now, which this run of the app remembers from here on.

        Raises ``ImbueCloudCliError`` when it cannot be fetched
        (``ImbueCloudDefaultKeyUnavailableCliError`` when the connector cannot
        derive it), and ``WorkspaceSyncError`` when sync is not configured.
        """
        if self.cli is None:
            raise WorkspaceSyncError("workspace sync is not configured (no imbue_cloud CLI)")
        fetched = self.cli.sync_default_key(account_email)
        with self._key_lock:
            is_key_new = self._default_key_by_user_id.get(user_id) != fetched
            self._default_key_by_user_id[user_id] = fetched
        if is_key_new:
            # A part that did not open before may open with this key, so what waited on one is tried again.
            with self._lock:
                self._owed_write_failure_by_agent_id = {
                    agent_id: failure
                    for agent_id, failure in self._owed_write_failure_by_agent_id.items()
                    if failure.blocked_at_revision is None
                }
        return fetched

    def _check_key_with_default_key_fetched_again(self, user_id: str, account_email: str) -> None:
        """Forget the default key this run remembers for the account, then check its key, which fetches it again.

        A fetch that fails leaves the key file as it is and nothing sealed
        for an account with no master password, until a later check has
        fetched the key.
        """
        with self._key_lock:
            self._default_key_by_user_id.pop(user_id, None)
        self.reconcile_key_bundle(user_id, account_email)

    def _check_key_after_refused_write(self, user_id: str, account_email: str) -> bool:
        """Check the account's key at once, after the connector refused a write for the key it names.

        For an account with no master password the refusal means the
        connector's secret was rotated, so the default key this run
        remembers is fetched again for the check. Returns whether the write
        is worth making again: such an account's default key is no longer
        the one the refused write was sealed under.
        """
        sealing_when_refused = self._account_sealing(user_id)
        if sealing_when_refused.key_state is not AccountKeyState.DEFAULT:
            self.reconcile_key_bundle(user_id, account_email)
            return False
        self._check_key_with_default_key_fetched_again(user_id, account_email)
        sealing = self._account_sealing(user_id)
        return (
            sealing.key_state is AccountKeyState.DEFAULT
            and sealing.key is not None
            and sealing.key != sealing_when_refused.key
        )

    def _parts_not_opened_by(self, user_id: str, key: bytes) -> frozenset[tuple[str, int, bytes]]:
        """The account's records whose encrypted part ``key`` does not open, each with its revision and the key's check value."""
        key_check = compute_key_check(key)
        return frozenset(
            (record.agent_id, record.revision, key_check)
            for record in self.list_records(user_id)
            if record.encrypted_secrets is not None and not _is_part_opened_by(key, record.encrypted_secrets)
        )

    def _fetch_default_key_again_for_parts_that_do_not_open(self, user_id: str, account_email: str) -> None:
        """Fetch the default key again when a part of an account with no master password does not open under it.

        The connector tells a device that only reads nothing of a rotation of
        its secret, and seals each part again under the new default key
        itself. So a part that does not open may be under a default key this
        device has yet to fetch. One fetch serves every part of the pass.

        A part that still does not open is under a key this device cannot
        have: during a rotation, the default key from before it, until the
        connector has sealed the part again and raised its record's revision.
        It is left as stored, and is no reason to fetch again until that
        revision or the key this device holds has moved.
        """
        sealing = self._account_sealing(user_id)
        if sealing.key_state is not AccountKeyState.DEFAULT or sealing.key is None:
            return
        unopened = self._parts_not_opened_by(user_id, sealing.key)
        with self._key_lock:
            is_fetch_due = not unopened <= self._unopened_parts_by_user_id.get(user_id, frozenset())
        if not is_fetch_due:
            return
        self._check_key_with_default_key_fetched_again(user_id, account_email)
        key_after_fetch = self._account_sealing(user_id).key
        still_unopened = (
            unopened
            if key_after_fetch is None or key_after_fetch == sealing.key
            else self._parts_not_opened_by(user_id, key_after_fetch)
        )
        with self._key_lock:
            self._unopened_parts_by_user_id[user_id] = still_unopened

    def hold_account_key(self, user_id: str, key: bytes, bundle: Mapping[str, object] | None) -> None:
        """Keep the account's data key with the bundle that wraps it, as the connector just accepted or answered them.

        ``bundle`` is None for an account left with no master password, whose
        key is then its default key. The files are written in the order that
        never leaves a key this device would seal under beside a state it is
        not the key of.
        """
        with self._key_lock:
            self._key_change_count_by_user_id[user_id] = self._key_change_count_by_user_id.get(user_id, 0) + 1
            self._unconfirmed_removal_user_ids.discard(user_id)
            if bundle is None:
                dek_store.delete_bundle_mirror(self.paths, user_id)
                dek_store.write_dek(self.paths, user_id, key)
            else:
                dek_store.write_dek(self.paths, user_id, key)
                dek_store.write_bundle_mirror(self.paths, user_id, bundle)

    def reconcile_key_bundle(self, user_id: str, account_email: str) -> None:
        """Check that the key this device holds is the account's, against the bundle the connector stores now.

        Run on every sync pass before the pass pulls records, and at once
        when the connector refuses a write for the key it names. It acts only
        on a read of the stored bundle that succeeded:

        - No bundle, no mirror: the account has no master password. The key
          file is made to hold the default key, replacing a key that differs.
        - No bundle, a mirror: the connector answers that the account has no
          master password, and this device knows it to have one. Nothing on
          this device is changed, and nothing is sealed for the account,
          until the account's owner has said which it is to be
          (:meth:`is_master_password_removal_unconfirmed`).
        - A bundle, no mirror: a password was set elsewhere. The key file is
          deleted and the bundle written as the mirror, so the account is
          locked here.
        - A bundle, a mirror, and a key file whose key is the bundle's: the
          mirror is replaced when it differs (the password was changed
          elsewhere), and the key file stays.
        - A bundle, a mirror, and a key file whose key is not the bundle's:
          the key file is deleted and the mirror replaced, so the account is
          locked here.
        - A bundle, a mirror, and no key file: the mirror is replaced when it
          differs, and the account stays locked here.

        The second of these is not followed, because the connector is the
        one party a master password keeps out: following it would have this
        device seal the keys of the account's Imbue Cloud workspaces under a
        key the connector derives, on the connector's word alone.

        Whether a key is the bundle's is read from the bundle's key check
        value, and for a bundle that carries none, from the mirror's wrapped
        key being the stored one (``dek_store.is_held_key_current``).

        A device that cannot fetch the default key leaves its key file as it
        is, and seals nothing for the account until it can. This device never
        uploads its mirror. Where this device has itself replaced the
        account's key files since the bundle was read, the read is older than
        that change and nothing is done: the next pass reads a newer one.
        """
        if self.cli is None:
            return
        with self._key_lock:
            key_change_count_before_read = self._key_change_count_by_user_id.get(user_id, 0)
        try:
            stored_bundle = self.cli.sync_bundle_pull(account_email)
        except ImbueCloudCliError as e:
            logger.warning("Could not read the key bundle of account {}: {}", user_id[:8], e)
            return
        is_default_key_needed = stored_bundle is None and not dek_store.is_master_password_set_for_account(
            self.paths, user_id
        )
        default_key = self._default_key_for_check(user_id, account_email) if is_default_key_needed else None
        with self._key_lock:
            if self._key_change_count_by_user_id.get(user_id, 0) != key_change_count_before_read:
                return
            if stored_bundle is not None:
                self._unconfirmed_removal_user_ids.discard(user_id)
                self._follow_stored_bundle_unlocked(user_id, stored_bundle)
            elif dek_store.is_master_password_set_for_account(self.paths, user_id):
                if user_id not in self._unconfirmed_removal_user_ids:
                    logger.info(
                        "The connector stores no master password for account {}, which has one on this device; "
                        "keeping its key until the account's owner confirms",
                        user_id[:8],
                    )
                self._unconfirmed_removal_user_ids.add(user_id)
            else:
                self._follow_no_stored_bundle_unlocked(user_id, default_key)

    def is_master_password_removal_unconfirmed(self, user_id: str) -> bool:
        """Whether the connector answers that the account has no master password while this device knows it to have one.

        That is what a removal on another device, a reset by support, and a
        connector that is mistaken or dishonest all look like from here. The
        account's owner settles it, by confirming that the account is to have
        none or by setting a master password again (``master_password.py``).
        """
        with self._key_lock:
            return user_id in self._unconfirmed_removal_user_ids

    def _default_key_for_check(self, user_id: str, account_email: str) -> bytes | None:
        """The default key of an account with no master password, for a check of its key; None when it could not be fetched."""
        try:
            return self.default_key_of_account(user_id, account_email)
        except ImbueCloudCliError as e:
            logger.warning("Could not fetch the default key of account {}: {}", user_id[:8], e)
            return None

    def _follow_no_stored_bundle_unlocked(self, user_id: str, default_key: bytes | None) -> None:
        if default_key is None:
            return
        if self.readable_held_key(user_id) != default_key:
            dek_store.write_dek(self.paths, user_id, default_key)
            logger.debug("Account {} holds its default key on this device", user_id[:8])

    def _follow_stored_bundle_unlocked(self, user_id: str, stored_bundle: Mapping[str, object]) -> None:
        mirror = dek_store.read_bundle_mirror(self.paths, user_id)
        mirror_wrapped_dek = mirror.get("wrapped_dek") if mirror is not None else None
        held_key = self.readable_held_key(user_id)
        is_held_key_the_bundles = held_key is not None and dek_store.is_held_key_current(
            held_key,
            held_wrapped_dek=mirror_wrapped_dek if isinstance(mirror_wrapped_dek, str) else None,
            stored_bundle=stored_bundle,
            default_key=None,
        )
        if not is_held_key_the_bundles and dek_store.is_account_unlocked(self.paths, user_id):
            dek_store.delete_dek(self.paths, user_id)
            logger.info(
                "The key this device held for account {} is not the one its master password now protects; "
                "enter the master password to unlock",
                user_id[:8],
            )
        if mirror != dict(stored_bundle):
            dek_store.write_bundle_mirror(self.paths, user_id, stored_bundle)
            logger.debug("Mirrored the stored key bundle of account {}", user_id[:8])

    def readable_held_key(self, user_id: str) -> bytes | None:
        """The key in the account's key file on this device, or None when there is no file or it holds no key."""
        try:
            return dek_store.load_dek(self.paths, user_id)
        except SyncCryptoError as e:
            logger.warning("The key file of account {} holds no key: {}", user_id[:8], e)
            return None

    # Legacy conversion + reconcile
    def _legacy_associations_path(self) -> Path:
        return self.paths.data_dir / _LEGACY_ASSOCIATIONS_FILENAME

    def _legacy_sessions_path(self) -> Path:
        return self.paths.data_dir / _LEGACY_SESSIONS_FILENAME

    def read_legacy_associations(self) -> dict[str, list[str]]:
        """Read the legacy association state (user_id -> [agent_id, ...]).

        Prefers ``workspace_associations.json``; when that never existed,
        falls back to the older ``sessions.json`` layout (full identity
        records), extracting each entry's ``workspace_ids`` -- the same
        precedence the pre-sync reader used, so associations written only in
        the sessions.json era still convert.
        """
        path = self._legacy_associations_path()
        if path.is_file():
            try:
                raw = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("Could not read the legacy associations file {}: {}", path, e)
                return {}
            if not isinstance(raw, dict):
                return {}
            result: dict[str, list[str]] = {}
            for user_id, value in raw.items():
                if isinstance(value, list):
                    result[user_id] = [str(item) for item in value if isinstance(item, str)]
            return result
        sessions_path = self._legacy_sessions_path()
        if not sessions_path.is_file():
            return {}
        try:
            raw_sessions = json.loads(sessions_path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Could not read the legacy sessions file {}: {}", sessions_path, e)
            return {}
        if not isinstance(raw_sessions, dict):
            return {}
        result_sessions: dict[str, list[str]] = {}
        for user_id, data in raw_sessions.items():
            if not isinstance(data, dict):
                continue
            workspace_ids = data.get("workspace_ids", [])
            if isinstance(workspace_ids, list):
                result_sessions[user_id] = [str(item) for item in workspace_ids if isinstance(item, str)]
        return result_sessions

    def _retire_legacy_associations(self) -> None:
        # Both generations must retire together: a lingering sessions.json
        # would read as unconverted legacy state on every later pass (and
        # re-create records the user has since disassociated).
        for path in (self._legacy_associations_path(), self._legacy_sessions_path()):
            if not path.is_file():
                continue
            try:
                path.rename(path.with_name(path.name + _LEGACY_RETIRED_SUFFIX))
            except OSError as e:
                logger.warning("Could not retire the legacy associations file {}: {}", path, e)

    def reconcile(
        self,
        accounts: dict[str, str],
        resolver: BackendResolverInterface,
    ) -> ReconcileOutcome:
        """The post-discovery sync pass for every signed-in account.

        ``accounts`` maps user_id -> account email. Steps per account: check
        the key this device holds against the stored bundle, pull, fetch the
        default key again where a part does not open under it, migrate
        legacy associations into records (one-shot), fold what this
        device's discovery and files say into the rows it may refresh,
        tombstone rows whose host is definitively absent from local discovery,
        and push dirty rows.

        Reports per-account pull success (so the scheduler's initial-sync
        tracking can distinguish "the account has no records" from "the
        records could not be fetched") and, for the accounts whose pull
        reached the connector, which of their workspaces are shared.
        """
        with log_span("Reconciling machine records"):
            legacy = self.read_legacy_associations()
            is_legacy_fully_converted = True
            is_pull_ok_by_user_id: dict[str, bool] = {}
            shared_agent_ids_by_user_id: dict[str, tuple[str, ...]] = {}
            shared_with_me_matches_by_user_id: dict[str, tuple[SharedWithMeMatchCliInfo, ...] | None] = {}
            for user_id, account_email in accounts.items():
                self.reconcile_key_bundle(user_id, account_email)
                pull_outcome = self.pull(user_id, account_email)
                self._fetch_default_key_again_for_parts_that_do_not_open(user_id, account_email)
                is_pull_ok_by_user_id[user_id] = pull_outcome is not None
                if pull_outcome is not None:
                    shared_agent_ids_by_user_id[user_id] = pull_outcome.shared_agent_ids
                    shared_with_me_matches_by_user_id[user_id] = pull_outcome.shared_with_me_matches
                for agent_id in legacy.get(user_id, []):
                    if self.find_active_record(agent_id) is None:
                        record = self.build_record_from_resolver(user_id, agent_id, resolver)
                        if record is not None:
                            self.upsert_local_record(user_id, account_email, record)
                        elif self._is_definitively_absent_from_discovery(agent_id, resolver):
                            logger.info(
                                "Legacy association for {} names a machine that no longer exists; dropping it",
                                agent_id,
                            )
                        else:
                            is_legacy_fully_converted = False
                            logger.warning(
                                "Legacy association for {} could not convert this pass (machine not in "
                                "discovery yet); keeping the legacy file for a retry",
                                agent_id,
                            )
                self._resurrect_locally_hosted_tombstones(user_id, resolver)
                self._refresh_local_metadata(user_id, account_email, resolver)
                self._tombstone_definitively_absent(user_id, account_email, resolver)
                self.push_dirty(user_id, account_email)
            signed_out_user_ids = set(legacy) - set(accounts)
            if signed_out_user_ids:
                is_legacy_fully_converted = False
                logger.info(
                    "Keeping the legacy associations file: it has entries for {} account(s) not signed in here",
                    len(signed_out_user_ids),
                )
            if legacy and accounts and is_legacy_fully_converted:
                self._retire_legacy_associations()
            return ReconcileOutcome(
                is_pull_ok_by_user_id=is_pull_ok_by_user_id,
                shared_agent_ids_by_user_id=shared_agent_ids_by_user_id,
                shared_with_me_matches_by_user_id=shared_with_me_matches_by_user_id,
            )

    def _is_definitively_absent_from_discovery(self, agent_id: str, resolver: BackendResolverInterface) -> bool:
        """Whether a legacy-association workspace is provably gone from this device.

        Mirrors the tombstone pass's caution: only a complete discovery
        snapshot whose failures cannot be hiding this workspace can prove
        absence -- a failed poll proves nothing, so its associations must
        survive for a later pass. Unconfigured providers (the authorization
        errors, a missing credential source included) do not block: a provider
        with no credentials on this device errors on *every* poll, so treating
        it as a failed poll would keep a gone workspace's association in limbo
        forever. (A legacy association names no provider, so filtering by
        error type is the closest available per-provider scoping.)
        """
        if not resolver.has_completed_initial_discovery():
            return False
        is_any_provider_poll_failed = any(
            error.type_name not in PROVIDER_AUTHORIZATION_ERROR_TYPE_NAMES
            for error in resolver.get_provider_errors().values()
        )
        if is_any_provider_poll_failed:
            return False
        return str(agent_id) not in {str(aid) for aid in resolver.list_known_workspace_ids()}

    def _refresh_local_metadata(self, user_id: str, account_email: str, resolver: BackendResolverInterface) -> None:
        """Fold what this device's discovery and files say into locally-discovered rows (queued push).

        Only for a row this device may refresh (:meth:`_is_refreshable_from_here`).
        Freshly-created rows seeded with minimal metadata (empty provider,
        no secrets yet) are enriched by this pass once discovery catches up.

        The record is the truth for a workspace's display name and colour, so
        the labels inside the machine fill them only where the record has
        none: an empty name, the name of a record nobody has written since
        its machine was leased, and a colour never set. Where the record has
        one, the label follows it (:meth:`label_correction_for`).
        """
        sealing = self._account_sealing(user_id)
        for record in self.list_records(user_id):
            if not self._is_refreshable_from_here(record, resolver):
                continue
            rebuilt = self.build_record_from_resolver(user_id, record.agent_id, resolver, state=record.state)
            if rebuilt is None:
                continue
            # The provider is the one discovery names, which a row seeded by a create may not carry yet.
            dek = sealing.key_for(rebuilt.provider_kind)
            actions = (
                self._secrets_actions_of_this_device(user_id, record, rebuilt.provider_kind, dek)
                if dek is not None
                else ()
            )
            changed = self._fold_discovery_into_row(user_id, record.agent_id, rebuilt, actions)
            if changed is None:
                continue
            self._keep_stamps(user_id, changed, self._with_parity_stamps(user_id, changed))

    def _fold_discovery_into_row(
        self,
        user_id: str,
        agent_id: str,
        rebuilt: ReplicaRecord,
        secrets_actions: Sequence[RecordSecretsActionKind],
    ) -> ReplicaRecord | None:
        """Fold ``rebuilt`` into ``agent_id``'s row as it now stands; returns the row, or None when it is not folded.

        The row is read here and not by the caller, which has been reading
        discovery and files since it listed the rows: a rename or a tombstone
        made on this device in that time is then part of the row the fold
        starts from, and not a difference the fold would undo. A row that has
        stopped being active, or has become one a newer app wrote, is left.
        """
        with self._lock:
            self._load_unlocked()
            current = self._records_by_user_id.get(user_id, {}).get(agent_id)
            if current is None or current.state != RECORD_STATE_ACTIVE or is_record_too_new(current):
                return None
            changed = _row_with_local_change(current, _row_with_discovery(current, rebuilt), secrets_actions)
            if changed != current:
                self._set_owed_record_unlocked(user_id, changed)
        return changed

    def _secrets_actions_of_this_device(
        self, user_id: str, record: ReplicaRecord, provider_kind: str, dek: bytes
    ) -> tuple[RecordSecretsActionKind, ...]:
        """The actions this device's own files call for on a record's encrypted part.

        The backup credentials are only ever filled: a change to them is told
        to the store by the code that made it, never read from the env files.
        What is filled is what the write rules' ``FILL_MISSING`` would fill,
        which leaves alone a repository the record has archived.

        The host's key and access material is judged by comparison, since
        ``mngr`` rotates it without telling the store:

        - This device holds nothing: no action. A missing file is not a change.
        - The record has no encrypted part at all: what this device holds is
          filled. A client that takes material out leaves the rest behind, so
          a record with none was made anew, was never one this device might
          seal, or had its part stripped by a reset of the master password.
        - The record lacks something this device holds: it is filled, unless
          this device last agreed with the record on exactly what it holds now,
          in which case another client took it out.
        - Both hold it and differ: it is set when the record still holds what
          this device last agreed with it on, since the difference was then
          made here (a key rotation, an adoption). Otherwise the record is the
          one that moved, and the importer applies it.

        The key this computer's doorway signs with is set for a workspace
        that doorway serves to the web (``local_doorway_answer_key_for``),
        whenever the record names another, or none. A machine's doorway's
        key is no part of this: it is written as the doorway reports it.
        """
        local = self._collect_secrets_payload(user_id, record.agent_id, record.host_id, provider_kind)
        if local is None:
            return ()
        if self._is_part_change_waiting(record, dek):
            return ()
        try:
            raw = self._read_record_secrets(user_id, dek, record.encrypted_secrets, record.agent_id)
        except _UnreadableRecordSecretsError as e:
            logger.warning("Leaving the secrets of machine {} as stored: {}", record.agent_id, e)
            with self._lock:
                self._note_owed_write_failure_unlocked(
                    record.agent_id,
                    _UNREADABLE_PART_REASON,
                    blocked_at_revision=record.revision,
                    blocked_under_key_check=compute_key_check(dek),
                )
            return ()
        self._forget_part_change_wait(record.agent_id)
        if raw is None:
            return (
                RecordSecretsActionKind.FILL_MISSING,
                *((RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY,) if local.doorway_answer_key is not None else ()),
            )
        try:
            stored = WorkspaceSecretsPayload.model_validate(raw)
        except ValidationError as e:
            logger.warning(
                "Malformed secrets payload for machine {}: {}", record.agent_id, _validation_error_without_inputs(e)
            )
            return ()
        if stored.payload_format > SUPPORTED_PAYLOAD_FORMAT:
            return ()

        actions: list[RecordSecretsActionKind] = []
        backup_fill = RecordSecretsAction(
            action=RecordSecretsActionKind.FILL_MISSING,
            restic_env=local.restic_env,
            restic_env_archived=local.restic_env_archived,
        )
        is_fill_owed = apply_secrets_actions(raw, (backup_fill,)) != raw

        # CLEANUP: a row from before the access material's own digest carries only
        # the digest of the whole payload. While the record still holds that
        # payload, its access material is what this device last agreed on. Remove
        # with _with_dirty_fields_of_an_earlier_build.
        is_whole_payload_agreed = (
            record.secrets_content_hash is not None
            and record.secrets_content_hash == secrets_payload_content_hash(stored)
        )
        stored_access_material = _access_material_of(stored)
        stored_access = _digest_of(stored_access_material) if stored_access_material else None
        agreed_access = record.access_material_parity_hash or (stored_access if is_whole_payload_agreed else None)

        local_access_material = _access_material_of(local)
        if not local_access_material or local_access_material == stored_access_material:
            pass
        else:
            is_differing = any(
                name in stored_access_material and stored_access_material[name] != value
                for name, value in local_access_material.items()
            )
            is_lacking = any(name not in stored_access_material for name in local_access_material)
            if is_differing and stored_access is not None and agreed_access == stored_access:
                actions.append(RecordSecretsActionKind.SET_HOST_ACCESS)
            elif is_lacking and agreed_access != _digest_of(local_access_material):
                is_fill_owed = True
            else:
                pass

        if is_fill_owed:
            actions.append(RecordSecretsActionKind.FILL_MISSING)
        if local.doorway_answer_key is not None and local.doorway_answer_key != stored.doorway_answer_key:
            actions.append(RecordSecretsActionKind.SET_DOORWAY_ANSWER_KEY)
        return tuple(actions)

    def _resurrect_locally_hosted_tombstones(self, user_id: str, resolver: BackendResolverInterface) -> None:
        """Re-activate this device's tombstoned rows whose workspace is live in local discovery.

        The inverse safety net for the absent-host tombstone pass: a row
        tombstoned while its provider was slow to report (the startup race the
        per-provider snapshot gate narrows but cannot fully close for rows
        tombstoned by earlier versions) leaves a live workspace silently
        de-associated. A DESTROYED row hosted by this device whose agent is
        among the ACTIVE ids -- not merely the known ids, which retain
        genuinely-destroyed hosts for the provider's grace window -- is proof
        the tombstone was premature. Rows with a destroy in flight (or
        recently finished) are skipped: the destroy flow tombstones the record
        before the host actually goes down, and that window must not undo it.
        """
        if not resolver.has_completed_initial_discovery():
            return
        active_ids = {str(aid) for aid in resolver.list_active_workspace_ids()}
        for record in self.list_records(user_id):
            if record.state != RECORD_STATE_DESTROYED or record.hosting_device_id != self.device_id:
                continue
            if is_record_too_new(record):
                continue
            if record.agent_id not in active_ids:
                continue
            if has_destroying_marker(AgentId(record.agent_id), self.paths):
                continue
            logger.info(
                "Re-activating machine record {} ({}): its host is live in local discovery",
                record.agent_id,
                record.display_name,
            )
            resurrected = _with_changed_fields(
                record,
                to_update(record.field_ref().state, RECORD_STATE_ACTIVE),
                to_update(record.field_ref().destroyed_at, None),
            )
            with self._lock:
                self._set_owed_record_unlocked(user_id, resurrected)

    def _tombstone_definitively_absent(
        self, user_id: str, account_email: str, resolver: BackendResolverInterface
    ) -> None:
        """Tombstone this device's ACTIVE rows whose host is definitively gone locally.

        Definitively absent means: discovery completed, the record's provider
        has produced at least one snapshot AND did not error this poll, and
        the workspace is not among the known ids (which still include
        DESTROYED-but-lingering hosts, so the provider's grace window is
        honored). The per-provider snapshot gate matters because a provider
        that is merely slow after startup is indistinguishable from a healthy
        one via the error map alone -- a host missing from a listing that
        never happened is not evidence of anything. Cloud rows are skipped --
        their lifecycle is driven by lease state, and any device may see them.
        Rows with an empty provider_kind are skipped too: those are
        create-path seeds discovery has never enriched, so "absent from
        discovery" says nothing about the host (the create just finished and
        the next poll hasn't seen it yet).
        """
        if not resolver.has_completed_initial_discovery():
            return
        known_ids = {str(aid) for aid in resolver.list_known_workspace_ids()}
        errored_providers = {str(name) for name in resolver.get_provider_errors()}
        for record in self.list_records(user_id):
            if record.state != RECORD_STATE_ACTIVE or record.hosting_device_id != self.device_id:
                continue
            if is_record_too_new(record):
                continue
            if not record.provider_kind:
                continue
            if record.agent_id in known_ids or record.provider_kind in errored_providers:
                continue
            try:
                record_provider_name = ProviderInstanceName(record.provider_kind)
            except ValueError:
                # A provider name this install cannot even represent has
                # certainly never produced a snapshot here.
                continue
            if resolver.get_last_snapshot_at_for_provider(record_provider_name) is None:
                continue
            logger.info(
                "Tombstoning machine record {} ({}): host no longer exists on this device",
                record.agent_id,
                record.display_name,
            )
            tombstoned = _with_changed_fields(
                record,
                to_update(record.field_ref().state, RECORD_STATE_DESTROYED),
                to_update(record.field_ref().destroyed_at, datetime.now(timezone.utc).isoformat()),
            )
            with self._lock:
                self._set_owed_record_unlocked(user_id, tombstoned)
