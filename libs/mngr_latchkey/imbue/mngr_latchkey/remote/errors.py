from enum import auto

from imbue.imbue_common.enums import UpperCaseStrEnum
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
