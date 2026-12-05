"""Frozen domain objects for the desktop client."""

from enum import auto
from typing import Final
from typing import Self

from pydantic import ConfigDict
from pydantic import Field
from pydantic import RootModel
from pydantic import model_validator

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.errors import WorkspaceMessageTypeError
from imbue.minds.primitives import WorkspaceMessageType


class RemoteWorkspaceKind(LowerCaseStrEnum):
    """Why a synced workspace record renders as a remote tile instead of a live row.

    The lowercase values are the wire strings the landing page branches on.
    """

    # Hosted by another Imbue Studio install (a docker / lima machine on another device).
    OTHER_DEVICE = auto()
    # A cloud workspace any signed-in device could reach, that this device's
    # discovery does not currently report (provider signed out, errored, or
    # the host genuinely gone).
    CLOUD = auto()


class BackupAccessState(LowerCaseStrEnum):
    """Whether this device can read a remote workspace's backups right now (lowercase wire values)."""

    # The restic credentials are on this device (its own canonical env, or
    # synced secrets it can decrypt).
    AVAILABLE = auto()
    # Synced credentials exist but the account's master password has not been
    # entered on this device.
    LOCKED = auto()
    # No credentials can reach this device: they stay on the device that
    # created the machine (a workspace that is not on Imbue Cloud, under an
    # account with no master password), or no backups are configured.
    UNAVAILABLE = auto()


class CloudRowKeyState(LowerCaseStrEnum):
    """Why this device cannot open a live cloud row it lists (lowercase wire values).

    A cloud workspace's per-host SSH key arrives through the synced record, so
    a device that has not decrypted the record has nothing to connect with.
    Each state names what the user can do about it.
    """

    # The synced key is here but needs the account's master password.
    LOCKED = auto()
    # The account is not locked here; the key has not landed with a sync yet.
    SYNCING = auto()
    # The host refused this device's credential (or its host key could not be
    # verified): discovery reports it UNAUTHENTICATED, and no restart helps.
    REJECTED = auto()


class MasterPasswordState(UpperCaseStrEnum):
    """Where an account's master password stands on this device."""

    # The account has no master password.
    NOT_SET = auto()
    # The account has one, and this device holds the key it protects.
    SET = auto()
    # The account has one, and it has yet to be entered on this device.
    LOCKED = auto()
    # This device knows the account to have one, and the connector answers that it has none: removed on another
    # device, or reset. The account's owner has yet to say here which it is to be.
    REMOVED_ELSEWHERE = auto()


class MasterPasswordRemovalBlockerKind(UpperCaseStrEnum):
    """What kind of thing keeps a master password from being removed."""

    # A cloud connection the account owns, whose credentials are sealed.
    CONNECTION = auto()
    # A workspace that is not on Imbue Cloud, whose record carries its backup credentials and keys, or one on
    # Imbue Cloud whose record carries backup credentials for storage of the user's own.
    WORKSPACE = auto()
    # An account document of another kind that carries a sealed payload.
    DOCUMENT = auto()


class MasterPasswordRemovalBlocker(FrozenModel):
    """One thing in an account that only a master password may protect, which keeps the password from being removed."""

    kind: MasterPasswordRemovalBlockerKind = Field(description="What kind of thing it is")
    id: str = Field(description="The connection id, the workspace's agent id, or the document's '<kind>/<id>'")
    name: str = Field(description="What the account's page calls it: the connection's alias or the workspace's name")
    is_destroyed: bool = Field(
        default=False,
        description=(
            "For a workspace: it was destroyed, and its record is kept, with its backup credentials, until its "
            "retention ends"
        ),
    )


class ShareGatewayState(LowerCaseStrEnum):
    """How the workspace's share gateway reports its bring-up (lowercase wire values).

    Written by the template's share gateway to its status file and read by the
    sharing readiness poll to explain a share that is not live yet.
    """

    # The share stack is up.
    UP = auto()
    # The last attempt failed and the next one is scheduled.
    RETRYING = auto()
    # The connector refused permanently; only a re-share tries again.
    HALTED = auto()


class ShareRemovalOutcome(LowerCaseStrEnum):
    """How this device removed a share from the shared-workspaces page (lowercase wire values).

    A share of a workspace this device does not run is removed by the page
    itself, at the connector, and answers ``removed`` there.
    """

    # The workspace runs on this device, so it was unpublished: materials cleared, then the share deleted.
    STOPPED_SHARING = auto()


class RemoteWorkspaceTile(FrozenModel):
    """A workspace known only from a synced record (not in local discovery), for the landing list."""

    agent_id: str = Field(description="The workspace agent id (drives backup status)")
    name: str = Field(description="Display name from the record")
    accent: str = Field(description="Accent color hex")
    kind: RemoteWorkspaceKind = Field(description="Other-device machine, or a cloud workspace this device cannot see")
    location: str = Field(
        description="Where it lives: the other device's label, or the cloud provider's friendly name for cloud rows"
    )
    host_id: str = Field(description="The record's host id (drives remove-from-list)")
    state: str = Field(
        default="",
        description=(
            "Derived access state for cloud rows: '' (plain), 'locked' (the account's key is not on this device), "
            "'missing_connection' (the row's connection is not held here), 'no_credentials' (its credentials are "
            "unusable here), 'read_only' (a newer app wrote it), 'connecting', 'unreachable', or 'error'"
        ),
    )
    state_detail: str | None = Field(default=None, description="Failure detail for the 'error' state (chip tooltip)")
    backup_access: BackupAccessState = Field(description="Whether this device can read the workspace's backups now")


class WorkspaceProbeOutcome(FrozenModel):
    """What one readiness probe of a workspace's system interface, through the plugin, came back with."""

    status_code: int | None = Field(
        description="The HTTP status the plugin answered with; None when the probe failed before any response"
    )
    failure: str | None = Field(
        default=None,
        description=(
            "The transport failure that produced no response, as the exception's class and message; "
            "None whenever a status arrived"
        ),
    )

    @property
    def is_ready(self) -> bool:
        return self.status_code == 200

    @property
    def summary(self) -> str:
        """The one phrase a log line or a failure message names this outcome by."""
        if self.status_code is not None:
            return f"HTTP {self.status_code}"
        return self.failure or "no response"


class MachineSizeSelection(FrozenModel):
    """The size a user picked for a machine, in the three numbers every sized provider is told; a None dimension is unset."""

    cpu_count: int | None = Field(default=None, description="Whole CPUs, None when not chosen")
    memory_gb: int | None = Field(default=None, description="Memory in whole GB, None when not chosen")
    disk_gb: int | None = Field(default=None, description="Data disk in whole GB, None when not chosen")

    @property
    def is_empty(self) -> bool:
        return self.cpu_count is None and self.memory_gb is None and self.disk_gb is None


class CreateAttemptQuotaRefusal(FrozenModel):
    """Which Imbue Cloud plan limit refused a create, so the creation page can name it."""

    entitlement: str = Field(description="The connector's entitlement name (e.g. max_remote_workspaces)")
    limit: float = Field(description="The plan's limit for that entitlement")


# The key a workspace message's type travels under, beside its other fields.
WORKSPACE_MESSAGE_TYPE_KEY: Final[str] = "type"


class NotificationDestination(RootModel[dict[str, str]]):
    """The workspace message a notification's click delivers into the workspace frame, as the frame receives it.

    Flat on the wire: ``type`` (a message type an app's manifest registers, which the workspace shell routes to
    that app's page) beside the message's other fields, every one a string. Replaces landing in a chat.
    """

    model_config = ConfigDict(frozen=True)

    @model_validator(mode="after")
    def _check_message_type(self) -> Self:
        if WORKSPACE_MESSAGE_TYPE_KEY not in self.root:
            raise WorkspaceMessageTypeError(
                f"a notification destination names its message type under {WORKSPACE_MESSAGE_TYPE_KEY!r}"
            )
        WorkspaceMessageType(self.root[WORKSPACE_MESSAGE_TYPE_KEY])
        return self

    @property
    def message_type(self) -> WorkspaceMessageType:
        return WorkspaceMessageType(self.root[WORKSPACE_MESSAGE_TYPE_KEY])

    @property
    def fields(self) -> dict[str, str]:
        """The message's fields other than its type."""
        return {key: value for key, value in self.root.items() if key != WORKSPACE_MESSAGE_TYPE_KEY}
