from enum import auto

from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import LatchkeyError


class RemoteGatewayError(LatchkeyError, RuntimeError):
    """Raised when an exchange with a remote machine's latchkey gateway fails."""


class MachineNewerError(RemoteGatewayError):
    """Raised when a machine's software is of a newer generation than this build manages.

    A build leaves such a machine alone: it installs nothing there and runs
    none of its commands. Nothing a retry fixes, and nothing wrong with the
    machine: the remedy is a newer build on this computer.
    """

    def __init__(self, machine_name: str) -> None:
        self.machine_name = machine_name
        super().__init__(
            f"Machine {machine_name} was set up by a newer version of mngr than this one, which leaves it alone: "
            "update mngr, or the app that runs it, on this computer to manage the machine from here"
        )


class DoorwayPackageUnavailableError(MachineNewerError):
    """Raised when a machine runs the doorway and this process was not given the doorway's package to install.

    Such a machine is left alone as a machine of a newer generation is: it is
    not this process's to install on, and what installs the doorway there is
    the app that ships its package.
    """

    def __init__(self, machine_name: str) -> None:
        self.machine_name = machine_name
        RemoteGatewayError.__init__(
            self,
            f"Machine {machine_name} runs the doorway, and this mngr was not told where the doorway's package is "
            "(--doorway-package-directory), so it leaves the machine alone: the app that ships the package "
            "manages the machine",
        )


class DoorwayRepositoryNotReadError(RemoteGatewayError):
    """Raised when a machine could not read the apt repository it was to install the doorway from.

    Nothing was installed and the machine is as it was. Nothing wrong with
    the machine or with this computer: the repository is not there yet, or
    could not be reached, and a later pass may find it.
    """


class DoorwayVersionNotListedError(RemoteGatewayError):
    """Raised when a machine was asked to install a doorway version that the suite it read does not list.

    Nothing was installed and the machine is as it was. Nothing wrong with
    the machine: the version was never released, or was not promoted to a
    channel yet, so no suite of the repository offers it.
    """


class MachineHasNoDoorwayError(RemoteGatewayError):
    """Raised when a request for the owner side of a machine's doorway finds a machine that runs none.

    Nothing wrong with the machine: it is of the generation whose owner side
    is the ``mngr-latchkey`` command, which has no such request.
    """

    def __init__(self, machine_name: str) -> None:
        self.machine_name = machine_name
        super().__init__(f"Machine {machine_name} runs no doorway")


class DoorwayOwnerRequestError(RemoteGatewayError):
    """Raised when a request for the owner side of a machine's doorway got no answer from it."""


class DoorwayOwnerRequestTimeoutError(DoorwayOwnerRequestError):
    """Raised when a machine's doorway was reached and did not answer a request for its owner side in time."""


@pure
def _or_unknown(value: object) -> str:
    return "unknown" if value is None else str(value)


@pure
def _age(seconds: float | None) -> str:
    return "unknown" if seconds is None else f"{seconds:.0f}s ago"


class DoorwayDownSnapshot(FrozenModel):
    """What a machine said of its doorway's unit and updater when the doorway's owner socket was not there to take a request.

    Each field is None where the machine could not say (no ``systemctl``, no
    file, a value this build could not read). Ages are measured on the
    machine's own clocks.
    """

    active_state: str | None = Field(description="The unit's ActiveState, e.g. active, activating, inactive, failed.")
    sub_state: str | None = Field(description="The unit's SubState, e.g. running, auto-restart, dead.")
    result: str | None = Field(description="The unit's Result: success, exit-code, signal, oom-kill, and so on.")
    main_exit_code: int | None = Field(
        description="How the unit's last main process ended, as systemd numbers it (ExecMainCode: 1 exited, 2 killed, 3 dumped)."
    )
    main_exit_status: int | None = Field(
        description="The last main process's exit status, or the signal that ended it (ExecMainStatus)."
    )
    restart_count: int | None = Field(
        description="How many times systemd restarted the unit automatically (NRestarts)."
    )
    seconds_since_inactive: float | None = Field(
        description="How long ago the unit last became inactive, or None when it has not since boot or the machine's uptime could not be read."
    )
    seconds_since_active: float | None = Field(
        description="How long ago the unit last became active, or None when it has not since boot or the machine's uptime could not be read."
    )
    updater_active_state: str | None = Field(description="The ActiveState of the doorway's updater unit.")
    updater_result: str | None = Field(description="The Result of the updater unit's last run.")
    is_update_unfinished: bool | None = Field(
        description="Whether an updater run had started and not yet recorded its outcome (its unfinished mark existed)."
    )
    seconds_since_update_state_changed: float | None = Field(
        description="How long ago the newest file in the updater's state directory was written."
    )
    started_package_version: str | None = Field(
        description="The package version the doorway was last started under, which an install removes until its doorway is up."
    )
    installed_package_version: str | None = Field(description="The doorway package version dpkg has installed.")

    def describe(self) -> str:
        """One line for a log: the unit's state, how it last ended, and what the updater was doing."""
        return (
            f"unit {_or_unknown(self.active_state)}/{_or_unknown(self.sub_state)}, "
            f"result {_or_unknown(self.result)}, "
            f"main process code {_or_unknown(self.main_exit_code)} status {_or_unknown(self.main_exit_status)}, "
            f"restarts {_or_unknown(self.restart_count)}, "
            f"became inactive {_age(self.seconds_since_inactive)}, "
            f"last became active {_age(self.seconds_since_active)}; "
            f"updater unit {_or_unknown(self.updater_active_state)} result {_or_unknown(self.updater_result)}, "
            f"update run unfinished {_or_unknown(self.is_update_unfinished)}, "
            f"updater state written {_age(self.seconds_since_update_state_changed)}; "
            f"started package version {_or_unknown(self.started_package_version)}, "
            f"installed package version {_or_unknown(self.installed_package_version)}"
        )


class DoorwayNotRunningError(DoorwayOwnerRequestError):
    """Raised when a machine runs the doorway and its owner socket was not there to take a request, so nothing was sent.

    The doorway's unit removes the socket's directory whenever it stops, so
    this is a doorway that was stopped, restarting, or not yet listening at
    that moment. Why is in :attr:`snapshot`: an OOM kill, a crash, or an
    update's restart each leave a different one.
    """

    def __init__(self, machine_name: str, snapshot: DoorwayDownSnapshot) -> None:
        self.machine_name = machine_name
        self.snapshot = snapshot
        super().__init__(f"the doorway of machine {machine_name} is not running ({snapshot.describe()})")


class DoorwayPackageError(RemoteGatewayError):
    """Raised when the doorway's machine package cannot be read from the directory this process was given."""


@pure
def is_caused_by_newer_machine(error: BaseException) -> bool:
    """Whether ``error``, or any error it was explicitly raised from, is a :class:`MachineNewerError`."""
    link: BaseException | None = error
    while link is not None:
        if isinstance(link, MachineNewerError):
            return True
        link = link.__cause__
    return False


class MachinePolicyChangedError(RemoteGatewayError):
    """Raised when a push of a host's policy cannot be shown to have been made from the policy its machine holds.

    Either the machine holds another policy than the push named, or this
    computer has nothing to name: it has not read the machine since something
    last invalidated what it knew. The machine applied nothing either way. Its
    policy has to be read back before the change can be made again: whatever
    it holds now was never part of the copy the push was made from.
    """

    def __init__(self, host_id: HostId, reason: str) -> None:
        self.host_id = host_id
        super().__init__(f"The policy of host {host_id} was not pushed to its machine: {reason}")


# CLEANUP: drop this error with the pushes it stops, when the desktop's own path to a machine is deleted (phase 14
# of specs/web-desktop-consolidation/spec.md).
class MachineOperationOwnedError(RemoteGatewayError):
    """Raised when this library is asked to push a change that the machine's doorway makes through an operation.

    A machine that names an operation takes the change that operation makes
    through its doorway alone, so nothing was sent. Nothing is wrong with the
    machine: the caller chose the wrong path to it, and an embedder sends such
    a machine the operation instead.
    """

    def __init__(self, host_id: HostId, operation: str) -> None:
        self.host_id = host_id
        self.operation = operation
        super().__init__(
            f"Nothing was sent to the machine of host {host_id}: it names the operation {operation}, so this "
            "change is made through the machine's doorway"
        )


class SentToMachine(UpperCaseStrEnum):
    """A part of what one machine command hands the machine to hold or act on."""

    ENCRYPTION_KEY = auto()
    LISTEN_PASSWORD = auto()
    CONFIG = auto()
    CREDENTIAL_MERGE = auto()
    CREDENTIAL_CLEAR = auto()
    CREDENTIAL_STORE_ABANDONMENT = auto()
    DESKTOP_EGRESS_RULES = auto()
    PERMISSIONS = auto()
    PERMISSIONS_FORMAT_VERSION = auto()
    EXPECTED_POLICY_FINGERPRINT = auto()
    GATEWAY_LISTEN_HOST = auto()
    TUNNEL = auto()
    GATEWAY_RESTART = auto()
    DEVICE_RECORD = auto()
    PERMISSION_REQUEST_WITHDRAWAL = auto()
    WEB_ACCESS = auto()


class ReceivedFromMachine(UpperCaseStrEnum):
    """A part of what one machine command brings back from the machine."""

    ENCRYPTION_KEY = auto()
    LISTEN_PASSWORD = auto()
    CONFIG = auto()
    PERMISSIONS = auto()
    PERMISSIONS_FORMAT_VERSION = auto()
    DESKTOP_EGRESS_RULES = auto()
    CREDENTIAL_STORE = auto()
    CONTAINER_EXTRA_HOSTS = auto()
    FILED_PERMISSION_REQUESTS = auto()


@pure
def describe_machine_transfer(sent: frozenset[SentToMachine], expected: frozenset[ReceivedFromMachine]) -> str:
    """What one machine command does, as the verb phrase before the machine it does it to: ``send X to``."""
    sent_names = ", ".join(part for part in SentToMachine if part in sent)
    expected_names = ", ".join(part for part in ReceivedFromMachine if part in expected)
    if sent and expected:
        return f"send {sent_names} to and read {expected_names} from"
    if sent:
        return f"send {sent_names} to"
    if expected:
        return f"read {expected_names} from"
    return "run a command carrying nothing on"


class MachineTransferError(RemoteGatewayError):
    """Raised when one machine command fails: what it was sending the machine, and what it expected back.

    Whatever failed the command -- a connection that could not be made, the
    machine refusing or failing the command, an answer this build cannot
    read -- is the ``__cause__`` when it is an error of its own, so a check
    that walks the chain (whether discovery should retry, say) still sees it.
    """

    def __init__(
        self,
        host_id: HostId,
        vps_name: str,
        sent: frozenset[SentToMachine],
        expected: frozenset[ReceivedFromMachine],
        reason: str,
    ) -> None:
        self.host_id = host_id
        self.sent = sent
        self.expected = expected
        super().__init__(
            f"Failed to {describe_machine_transfer(sent, expected)} VPS {vps_name} for host {host_id}: {reason}"
        )


class DoorwayOperationNotServedError(MachineTransferError):
    """Raised when a machine's doorway answers that it serves nothing at an owner operation's path.

    Nothing wrong with the machine: its doorway is one that does not serve
    the operation, whatever this computer's last read of it named, and takes
    the change the way a machine that names no such operation does.
    """
