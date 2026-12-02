"""Carrying a change to the machine that owns it, while the user waits.

A remote workspace's credentials *and* the policy its gateway enforces live on
its own machine. Signing in happens here -- there is no browser on a VPS, and
the session that makes it a consent click is this computer's -- so the
credential lands in this computer's copy of the machine's store first, and is
then handed over. Everything else is the same shape: edit here, then carry.

The carry is **synchronous**. Every method blocks its caller until the machine
has taken the change, and raises :class:`MachineOperationError` when it has
not. Nothing is queued, nothing is applied later, and nothing is reported as
done on the strength of a local edit: what the UI shows after the call is what
the machine holds. A failure is therefore ordinary, immediate news -- the
button that was pressed says why it did not work -- rather than a notification
about a click made minutes ago.

Reading is the same in reverse: :meth:`MachineOperator.refresh` re-reads the
machine before anything about it is shown, in one round trip, so the
Permissions tab is the machine's answer rather than this computer's memory of
it. That matters most when the user has more than one computer: a grant made on
their laptop reaches this one only by being read back off the machine both are
talking to.

Which is why the carry is not optional. Every edit to a workspace's policy is
pushed as it is made, and a push that fails is reported -- to the user when a
click is waiting on it, to the log when nothing is. An edit left behind here
unpushed is not merely late: the next refresh adopts the machine's policy over
it and it is gone.

And why a push never goes out on trust. A push carries this computer's copy
whole, so the copy the edit was made on has to be the machine's own. A copy
that lagged the machine -- by a grant made from another of the user's
computers, or by anything this computer has not read since -- pushed as it
stood would erase on the machine whatever it never knew about. So every push
is conditional: it hands back the fingerprint the machine last gave of its
policy, and a machine that has moved on since applies none of it
(:class:`MachinePolicyChangedOperationError`). All of that is kept by
:mod:`imbue.mngr_latchkey.remote.credentials`; what is decided here is only
when the machine is read:

* Most writers read first: refresh, then edit, then push. Two round trips.
* A write that is one edit of the policy (:meth:`MachineOperator.carry_policy_edit`)
  is made on the copy as it stands, for as long as that copy is still what the
  machine last answered for, and is read only when it is not or when the
  machine refuses the push. One round trip, which is what a click in the
  Permissions tab pays: the tab read the machine moments ago.

A local workspace has no machine of its own -- its agents run here, on the
credentials and the permissions file this computer keeps -- so for those every
method is a no-op and the local edit is the whole change.

A machine that names the operation that sets a route keeps a policy of its
own, for third-party services alone, and takes none from a computer. The file
this computer keeps for its host is then this computer's own: what its gateway
checks a request the machine forwards against. An edit of it is the whole
change, and a caller finds out before it would push
(:meth:`MachineOperator.host_with_own_policy`), since a push to such a machine
is refused where it is made. The first time this computer meets such a machine
it makes the file its own (:meth:`MachineOperator.take_over_own_policy`).

One change is carried to this computer's own doorway as well as to a machine's:
whether a workspace has web access (:meth:`MachineOperator.set_web_access`).
The doorway that serves a workspace keeps a listener for the web client's
signed requests, open for that workspace only while it is shared with its own
owner. A workspace with a machine of its own is served by that machine's
doorway, and one this computer hosts with no machine (local Docker, Lima) by
the doorway this app runs. A workspace with no machine of its own that runs
elsewhere (a Modal sandbox) is reached from every computer of its account
alike, so no computer's doorway serves it to the web.

A machine's doorway signs its answers with a key of its own, and reports the
public half whenever it is told of its web access. The key an open's answer
reports is handed on at once for the workspace's record to name
(:attr:`MachineOperator.record_machine_answer_key`), and is not kept here.

A workspace whose machine a newer Imbue Studio set up has one this build leaves
alone. Every method fails for it, with the sentence that tells the user to
update (:data:`~imbue.minds.desktop_client.latchkey.machine_access.MACHINE_NEWER_FAILURE`):
at once and without a remote command when the machine is recorded as newer,
and from the machine's own answer when it is not recorded yet.
"""

import json
import threading
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from enum import auto
from pathlib import Path
from typing import Final

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.host_access_material import HostAccessPaths
from imbue.minds.desktop_client.host_access_material import LAYOUTS_HOSTED_ON_THIS_COMPUTER
from imbue.minds.desktop_client.host_access_material import LAYOUTS_WITH_A_MACHINE_OF_THEIR_OWN
from imbue.minds.desktop_client.host_access_material import ed25519_public_key_line
from imbue.minds.desktop_client.host_access_material import host_access_paths
from imbue.minds.desktop_client.host_access_material import is_provider_hosted_on_this_computer
from imbue.minds.desktop_client.host_access_material import read_per_host_client_public_key
from imbue.minds.desktop_client.latchkey.local_doorway import SIGNED_LISTENER_NOT_SERVING_STATE
from imbue.minds.desktop_client.latchkey.local_doorway import set_local_doorway_web_access
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_EXCHANGE_FAILURES
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_access import MachineRecordedAsNewerError
from imbue.minds.desktop_client.latchkey.machine_access import MachineUnreachableError
from imbue.minds.desktop_client.latchkey.machine_state import STUDIO_API_PERMISSION_PREFIXES
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.user_facing_failure import UserFacingFailure
from imbue.minds.desktop_client.workspace_record_store import resolve_mngr_profile_dir
from imbue.minds.errors import LocalDoorwayError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.computer_policy import take_over_computer_policy
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.migrations.interface import PermissionsFormatNewerError
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import can_edit_host_policy_without_reading
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import read_host_desktop_egress_rules
from imbue.mngr_latchkey.remote.credentials import read_host_permissions
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerResponse
from imbue.mngr_latchkey.remote.doorway_owner import SignedListenerStatus
from imbue.mngr_latchkey.remote.doorway_owner import WEB_ACCESS_OPERATION
from imbue.mngr_latchkey.remote.doorway_owner import send_doorway_owner_request
from imbue.mngr_latchkey.remote.doorway_owner import set_web_access_by_operation
from imbue.mngr_latchkey.remote.errors import DoorwayOperationNotServedError
from imbue.mngr_latchkey.remote.errors import MachineHasNoDoorwayError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachinePolicyChangedError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import is_caused_by_newer_machine
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError

_SNAPSHOT_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}snapshot"
_GRANTS_BEFORE_SPLIT_MEMBER: Final[str] = "grants_before_split"

# What a workspace whose permissions a newer Imbue Studio wrote is told: only a newer one can read them.
PERMISSIONS_FORMAT_NEWER_FAILURE: Final[UserFacingFailure] = UserFacingFailure(
    message=(
        "This workspace's permissions were changed by a newer Imbue Studio. Update Imbue Studio to see and "
        "change them here."
    ),
    remedy=ErrorRemedy.UPDATE_APP,
)


class WebAccessOutcome(UpperCaseStrEnum):
    """What came of telling the doorway that serves a workspace whether the workspace has web access."""

    # The doorway took it.
    APPLIED = auto()
    # No doorway took it: none serves the workspace to the web, or the one that does serves no such operation.
    NOT_OFFERED = auto()
    # Nothing was sent: this computer's doorway serves the workspace, and the workspace's host has no client
    # key of its own for its owner to sign requests with.
    NO_OWNER_KEY = auto()


class WebAccessAnswer(FrozenModel):
    """What came of telling a doorway of a workspace's web access, with what a machine's doorway reported as it answered."""

    outcome: WebAccessOutcome = Field(description="Whether a doorway took the telling.")
    machine_answer_key: str | None = Field(
        default=None,
        description=(
            "The key the doorway of the workspace's own machine reported that it signs its answers with, as an "
            "ssh-ed25519 line with no comment. None when no machine's doorway answered, or its answer named no "
            "such key."
        ),
    )


class MachineOperationError(Exception):
    """Raised when a change did not reach the machine that owns it.

    Terminal by the time it is raised: nothing retries behind the user's back,
    so whatever was asked for has not happened on the machine and the caller
    has to say so. The message is the technical account; ``explained_failure``
    is the sentence for a cause that explains itself to the user (the machine
    could not be located, its permissions are in a newer format, the machine
    itself was set up by a newer Imbue Studio), and None when
    the caller's own sentence for the action it attempted is the right one.
    """

    def __init__(self, message: str, explained_failure: UserFacingFailure | None) -> None:
        super().__init__(message)
        self.explained_failure = explained_failure

    @property
    def transfer(self) -> MachineTransferError | None:
        """The machine command that failed, naming what it was sending and what it expected back; ``None`` when
        no machine command is what failed (the machine could not be located, or a copy here was missing or
        unreadable)."""
        link = self.__cause__
        while link is not None:
            if isinstance(link, MachineTransferError):
                return link
            link = link.__cause__
        return None


class MachinePolicyChangedOperationError(MachineOperationError):
    """Raised when a push was not made from the policy the machine holds, so the machine applied none of it.

    Nothing is wrong with the machine: its policy was changed from somewhere
    else since this computer's copy was taken, so the edit has to be made
    again on a copy read back from it.
    """


def _explained_failure(cause: Exception) -> UserFacingFailure | None:
    """The sentence for a failure that explains itself, looked for in ``cause`` and in every error that caused it.

    A cause that explains itself is routinely wrapped on its way here (a
    machine command's failure, in the error of the transfer it was part of),
    so the first one found along the chain is what the user is told.
    """
    link: BaseException | None = cause
    while link is not None:
        if isinstance(link, MachineUnreachableError):
            return link.failure
        if isinstance(link, PermissionsFormatNewerError):
            return PERMISSIONS_FORMAT_NEWER_FAILURE
        if isinstance(link, MachineNewerError):
            return MACHINE_NEWER_FAILURE
        link = link.__cause__
    return None


def _operations_named_by_status(answer: DoorwayOwnerResponse) -> frozenset[str]:
    """The operations a doorway's status names; none when the answer is not a status this build reads."""
    if answer.status_code != 200:
        return frozenset()
    try:
        status = json.loads(answer.body)
    except ValueError as e:
        logger.debug("A doorway's status is not JSON: {}", e)
        return frozenset()
    operations = status.get("operations") if isinstance(status, dict) else None
    if not isinstance(operations, list):
        return frozenset()
    return frozenset(name for name in operations if isinstance(name, str))


def _grants_before_split(answer: DoorwayOwnerResponse) -> LatchkeyPermissionsConfig | None:
    """What a machine's snapshot says its policy held for the user's computers; None when it never held any.

    Raises:
        MachineOperationError: when the answer is not a snapshot this build reads.
    """
    # CLEANUP: delete this function, the name of the member it reads and the request for the snapshot that
    # ``take_over_own_policy`` makes for it, in phase 14 of specs/web-desktop-consolidation/spec.md, which deletes
    # the file a machine answers these grants from (``device_grants_before_split.json``). The takeover of the
    # file this computer had stays.
    if answer.status_code != 200:
        raise MachineOperationError(f"The machine's snapshot answered HTTP {answer.status_code}.", None)
    try:
        snapshot = json.loads(answer.body)
    except ValueError as e:
        raise MachineOperationError(f"The machine's snapshot is not JSON: {e}", None) from e
    fragment = snapshot.get(_GRANTS_BEFORE_SPLIT_MEMBER) if isinstance(snapshot, dict) else None
    if fragment is None:
        return None
    try:
        return LatchkeyPermissionsConfig.model_validate(fragment)
    except ValidationError as e:
        raise MachineOperationError(
            f"The machine's snapshot holds grants from before they became each computer's own in a form this "
            f"build does not read: {e}",
            None,
        ) from e


def _answer_key_reported_by(signed_listener: SignedListenerStatus | None) -> str | None:
    """The key a doorway reported that it signs its answers with, as an ``ssh-ed25519`` line with no comment.

    None when the doorway reported none, or something that is not an Ed25519 public key.
    """
    reported = signed_listener.answer_key if signed_listener is not None else None
    key_line = ed25519_public_key_line(reported) if reported is not None else None
    if key_line is None:
        return None
    try:
        public_key = load_ssh_public_key(key_line.encode("utf-8"))
    except (ValueError, UnsupportedAlgorithm) as e:
        logger.warning("A doorway named an answer key that is not an OpenSSH public key: {}", e)
        return None
    return key_line if isinstance(public_key, Ed25519PublicKey) else None


def describe_machine_failure(error: MachineOperationError, sentence: str) -> UserFacingFailure:
    """The failure to show for ``error``: its own explanation when it has one, else ``sentence``."""
    return error.explained_failure or UserFacingFailure(message=sentence, remedy=None)


class MachineOperator(MutableModel):
    """Everything the desktop does to a workspace's machine, synchronously.

    A machine owns both halves of what a workspace may do: the credentials it
    holds, and the policy its gateway checks requests against. So both are
    carried the same way -- edited on this computer, then pushed to the machine
    in a single round trip, with the caller blocked until it lands.

    Resolves, per workspace, whether there is a machine to hand anything to: a
    workspace whose agents run on this computer already has both halves where
    its gateway reads them.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    access: MachineAccess = Field(frozen=True, description="Opens the machine behind a remote workspace.")
    local_owner_socket_path: Path | None = Field(
        default=None,
        frozen=True,
        description=(
            "The owner side of the doorway this app runs on this computer, which serves every workspace with no "
            "machine of its own. None when the app runs no doorway."
        ),
    )
    mngr_host_dir: Path | None = Field(
        default=None,
        frozen=True,
        description=(
            "The mngr host dir the providers keep each host's own client key under, which is the key the owner "
            "of a workspace this computer's doorway serves signs requests with. None finds no such key."
        ),
    )
    record_machine_answer_key: Callable[[str, str], bool] | None = Field(
        default=None,
        description=(
            "Given a workspace's agent id and the key the doorway of its own machine has just reported that it "
            "signs its answers with, has the workspace's record name that key. Answers False when that could not "
            "be done and is to be tried again, which leaves the host to be asserted again, so the key written "
            "later is the one the doorway reports then and never one remembered here. Wired post-construction, "
            "once what writes the records exists; None hands the key to nothing."
        ),
    )

    # Held while this computer's policy for a host is made its own, so two callers do not both write it.
    _own_policy_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Guards the sets of hosts something was already said of in the log.
    _said_once_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # The hosts already said to have no client key of their own, so each is said once. Guarded by
    # ``_said_once_lock``.
    _hosts_without_an_owner_key: set[HostId] = PrivateAttr(default_factory=set)
    # The hosts already said to have no machine of their own and to run elsewhere, so each is said once.
    # Guarded by ``_said_once_lock``.
    _hosts_hosted_elsewhere: set[HostId] = PrivateAttr(default_factory=set)
    # Guards the two below: a publish and the sync pass tell doorways from different threads.
    _web_access_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _hosts_with_web_access_asserted: set[HostId] = PrivateAttr(default_factory=set)
    # Held, one for each host, while its doorway is told of its web access: the tellings of one doorway then
    # go one at a time, so the last to be answered is the last the doorway took.
    _web_access_telling_lock_by_host_id: dict[HostId, threading.Lock] = PrivateAttr(default_factory=dict)

    def host_with_own_policy(self, workspace_agent_id: str) -> HostId | None:
        """The workspace's host when its machine keeps a policy of its own, and None for every other workspace.

        The file this computer keeps for such a host is this computer's own:
        nothing in it is read from the machine or pushed to it. None as well
        for a workspace with no machine of its own, and for one whose machine
        this build leaves alone.

        Raises:
            MachineOperationError: when it is unknown whether the workspace
                has a machine, or what is on record of the machine cannot be read.
        """
        # CLEANUP: answer every remote workspace's host in phase 14 of specs/web-desktop-consolidation/spec.md,
        # once every machine keeps a policy of its own.
        with self._reporting_exchange_failures(workspace_agent_id):
            host_id = self.access.machine_host_for(workspace_agent_id)
            if host_id is None or self.access.is_machine_recorded_as_newer(host_id):
                return None
            return (
                host_id if is_host_policy_this_computers_own(self.access.latchkey.plugin_data_dir, host_id) else None
            )

    def take_over_own_policy(self, workspace_agent_id: str) -> None:
        """Make the policy this computer keeps for the workspace's host its own, the first time it is asked to.

        For a machine that keeps a policy of its own. The file here was a
        copy of the machine's policy until the machine stopped taking one, and
        the machine's snapshot answers what its policy held for the user's
        computers before those grants became each computer's own. This
        computer's part of both is kept, with the baseline and the host's
        agents, and a record says so, so it happens once. Nothing for any
        other workspace.

        Raises:
            MachineOperationError: when the machine's snapshot cannot be
                read, or the file here cannot be written.
        """
        host_id = self.host_with_own_policy(workspace_agent_id)
        data_dir = self.access.latchkey.plugin_data_dir
        if host_id is None or has_taken_over_computer_policy(data_dir, host_id):
            return
        grants_before_split = _grants_before_split(
            self.send_doorway_request(workspace_agent_id, DoorwayOwnerRequest(method="GET", path=_SNAPSHOT_PATH))
        )
        with self._own_policy_lock, self._reporting_exchange_failures(workspace_agent_id):
            take_over_computer_policy(
                data_dir,
                host_id,
                DesktopDeviceId(str(self.access.device_id)),
                grants_before_split,
                STUDIO_API_PERMISSION_PREFIXES,
            )

    def refresh(self, workspace_agent_id: str) -> None:
        """Make this computer's copies of a workspace's machine say what the machine holds.

        Run before the Permissions tab is built, so what it shows is the
        machine's own credentials and policy -- including anything another of
        the user's computers granted -- rather than whatever was left here by
        the last change; and before an edit of copies that are not known to be
        the machine's, so the push carries those grants rather than this
        computer's stale copy (see the module docstring). One round trip for
        both halves.

        Raises:
            MachineOperationError: when the machine cannot be read. The caller
                decides whether that is worth failing the whole view, or the
                write, for.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.refresh(PermissionsMigrationContext(device_id=DesktopDeviceId(self.access.device_id)))

    def read(self, workspace_agent_id: str) -> None:
        """Make this computer's copies say what the workspace's machine holds, in whatever format it holds it.

        What :meth:`refresh` does, without bringing an old policy up to date:
        the copies are left as the machine stamps them. A policy in a format
        newer than this build writes is kept beside this computer's copy and
        not over it. For a caller that reports the format and refuses a write
        on one it does not write.

        Raises:
            MachineOperationError: when the machine cannot be read.
        """
        # CLEANUP: drop this with the routes of ui_api_machine.py, in phase 14 of
        # specs/web-desktop-consolidation/spec.md.
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.refresh(None)

    def read_unless_copies_are_current(self, workspace_agent_id: str) -> None:
        """:meth:`read`, unless the copies here are still what the workspace's machine last answered for.

        Raises:
            MachineOperationError: when the machine has to be read and cannot be.
        """
        # CLEANUP: drop this with the routes of ui_api_machine.py, in phase 14 of
        # specs/web-desktop-consolidation/spec.md.
        if not self._is_policy_edit_possible_without_reading(workspace_agent_id):
            self.read(workspace_agent_id)

    def register_service(self, workspace_agent_id: str, service_name: str) -> None:
        """Register a custom service on the workspace's machine, as its store here registers it.

        Raises:
            MachineOperationError: when the machine does not take it.
        """
        # CLEANUP: drop this with the routes of ui_api_machine.py, in phase 14 of
        # specs/web-desktop-consolidation/spec.md.
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.register_service(service_name)

    def deregister_service(self, workspace_agent_id: str, service_name: str) -> None:
        """Deregister a custom service from the workspace's machine; the caller drops it from the store here.

        Raises:
            MachineOperationError: when the machine does not take it.
        """
        # CLEANUP: drop this with the routes of ui_api_machine.py, in phase 14 of
        # specs/web-desktop-consolidation/spec.md.
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.deregister_service(service_name)

    def read_doorway_operations(self, workspace_agent_id: str) -> frozenset[str]:
        """The owner operations the doorway of the workspace's machine names.

        None for a machine that runs no doorway, and for a workspace with no
        machine of its own.

        Raises:
            MachineOperationError: when the machine cannot be asked.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is None:
                return frozenset()
            try:
                answer = send_doorway_owner_request(
                    machine.host, DoorwayOwnerRequest(method="GET", path=f"{DOORWAY_OWNER_PATH_PREFIX}status")
                )
            except MachineHasNoDoorwayError as e:
                logger.debug("The machine of workspace {} runs no doorway: {}", workspace_agent_id, e)
                return frozenset()
            return _operations_named_by_status(answer)

    def send_doorway_request(self, workspace_agent_id: str, request: DoorwayOwnerRequest) -> DoorwayOwnerResponse:
        """Send one request to the owner side of the doorway of the workspace's machine, and return its answer.

        Raises:
            MachineOperationError: when the workspace has no machine of its
                own, or its machine or its doorway cannot be reached.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is None:
                raise MachineOperationError(
                    f"Workspace {workspace_agent_id} has no machine of its own to send a request to.", None
                )
            return send_doorway_owner_request(machine.host, request)

    def set_web_access(self, workspace_agent_id: str, is_open: bool) -> WebAccessOutcome:
        """Tell the doorway that serves the workspace whether the workspace has web access.

        A doorway's signed listener serves the owner's operations to the web
        client, and is open for a workspace only while that workspace has web
        access. The doorway of a workspace's own machine is told through its
        operation, when the machine was last read to name it. A workspace
        this computer hosts with no machine of its own
        (:meth:`is_hosted_on_this_computer`) is served by this computer's
        doorway, which is told on its owner side, with the key the
        workspace's owner signs requests with. Either doorway keeps what it
        is told, so telling it twice changes nothing.

        The outcome says so where no doorway takes the operation: a machine
        that runs none or whose doorway does not serve it, or this computer
        running none. An open is not sent for a host reached with a key its
        whole provider shares, which is no key of the workspace's owner alone;
        a close of such a host's web access is sent as any other.

        Nor is an open sent for a workspace with no machine of its own that
        this computer does not host: no doorway serves it to the web. The app
        says so once in its log, and a close is sent as any other.

        A host whose doorway took an open is asserted from then on
        (:meth:`is_web_access_asserted`). A close, and an open that fails or
        that no doorway takes, leave it not asserted.

        The key a machine's doorway reports as it takes an open is handed to
        :attr:`record_machine_answer_key` before this returns. Where the
        record could not be made to name it, the host is left not asserted,
        so the next open hears the key from the doorway again.

        Raises:
            MachineOperationError: when the workspace is on no host this app
                knows, or the doorway that takes the operation cannot be
                reached or refuses it.
        """
        host_id = resolve_workspace_host_id(self.access.backend_resolver, workspace_agent_id)
        if host_id is None:
            return self._send_web_access(workspace_agent_id, is_open).outcome
        with self._web_access_lock:
            telling_lock = self._web_access_telling_lock_by_host_id.setdefault(host_id, threading.Lock())
        with telling_lock:
            self._forget_web_access_assertion(host_id)
            answer = self._send_web_access(workspace_agent_id, is_open)
            is_opened = is_open and answer.outcome is WebAccessOutcome.APPLIED
            if is_opened:
                with self._web_access_lock:
                    self._hosts_with_web_access_asserted.add(host_id)
        if (
            is_opened
            and answer.machine_answer_key is not None
            and self.record_machine_answer_key is not None
            and not self.record_machine_answer_key(workspace_agent_id, answer.machine_answer_key)
        ):
            self._forget_web_access_assertion(host_id)
        return answer.outcome

    def is_web_access_asserted(self, host_id: HostId) -> bool:
        """Whether a sync pass has nothing to send the host's doorway for a workspace that is shared.

        A host is asserted once its doorway took an open from this app. It
        stops being so when this app sends that doorway a close, or an open
        that fails or that no doorway takes; and when the key a machine's
        doorway reported as it took the open could not be written to the
        workspace's record.
        """
        with self._web_access_lock:
            return host_id in self._hosts_with_web_access_asserted

    def _forget_web_access_assertion(self, host_id: HostId) -> None:
        with self._web_access_lock:
            self._hosts_with_web_access_asserted.discard(host_id)

    def is_hosted_on_this_computer(self, workspace_agent_id: str) -> bool:
        """Whether the workspace runs on this computer with no machine of its own: a local Docker container or a Lima VM.

        This computer's doorway serves the web for such a workspace and for
        no other. False as well for a workspace whose provider this app does
        not know yet.
        """
        provider_name = self._provider_name_or_none(workspace_agent_id)
        return provider_name is not None and is_provider_hosted_on_this_computer(provider_name)

    def _provider_name_or_none(self, workspace_agent_id: str) -> str | None:
        try:
            agent_id = AgentId(workspace_agent_id)
        except ValueError as e:
            logger.trace("{} is no agent id, so it is on no provider this app knows: {}", workspace_agent_id, e)
            return None
        info = self.access.backend_resolver.get_agent_display_info(agent_id)
        return (info.provider_name or None) if info is not None else None

    def _send_web_access(self, workspace_agent_id: str, is_open: bool) -> WebAccessAnswer:
        """Send the doorway that serves the workspace whether the workspace has web access, and say what came of it.

        Raises:
            MachineOperationError: as :meth:`set_web_access` does.
        """
        with self._reporting_exchange_failures(workspace_agent_id):
            machine_host_id = self.access.machine_host_for(workspace_agent_id)
            is_named_by_machine = machine_host_id is not None and WEB_ACCESS_OPERATION in operations_named_by_machine(
                self.access.latchkey.plugin_data_dir, machine_host_id
            )
        if machine_host_id is None:
            return WebAccessAnswer(outcome=self._set_web_access_on_this_computer(workspace_agent_id, is_open))
        if not is_named_by_machine:
            logger.debug(
                "The machine of workspace {} names no {} operation; its web access is left as it is",
                workspace_agent_id,
                WEB_ACCESS_OPERATION,
            )
            return WebAccessAnswer(outcome=WebAccessOutcome.NOT_OFFERED)
        with self._machine(workspace_agent_id) as machine:
            if machine is None:
                return WebAccessAnswer(outcome=WebAccessOutcome.NOT_OFFERED)
            try:
                signed_listener = set_web_access_by_operation(machine.host, machine.host_id, is_open)
            except (MachineHasNoDoorwayError, DoorwayOperationNotServedError) as e:
                logger.debug(
                    "The machine of workspace {} does not serve the {} operation: {}",
                    workspace_agent_id,
                    WEB_ACCESS_OPERATION,
                    e,
                )
                return WebAccessAnswer(outcome=WebAccessOutcome.NOT_OFFERED)
        if is_open and signed_listener is not None and signed_listener.state == SIGNED_LISTENER_NOT_SERVING_STATE:
            # The machine keeps what it was told and goes on trying, so the open stands. Until its listener
            # serves, the web reaches nothing there, and nothing else on this computer says why.
            logger.warning(
                "The machine of workspace {} took its web access, and its signed listener is not serving: {}",
                workspace_agent_id,
                signed_listener.reason or "no reason given",
            )
        else:
            logger.debug(
                "Told the machine of workspace {} that its web access is {}; its signed listener is {}",
                workspace_agent_id,
                "open" if is_open else "closed",
                "not described" if signed_listener is None else signed_listener.reason or signed_listener.state,
            )
        return WebAccessAnswer(
            outcome=WebAccessOutcome.APPLIED, machine_answer_key=_answer_key_reported_by(signed_listener)
        )

    def _set_web_access_on_this_computer(self, workspace_agent_id: str, is_open: bool) -> WebAccessOutcome:
        """Tell this computer's doorway whether a workspace with no machine of its own has web access.

        An open is sent only for a workspace this computer hosts.

        Raises:
            MachineOperationError: when the workspace is on no host this app
                knows, or the doorway cannot be asked or refuses.
        """
        host_id = resolve_workspace_host_id(self.access.backend_resolver, workspace_agent_id)
        if host_id is None:
            raise MachineOperationError(f"Workspace {workspace_agent_id} is on no host this app knows yet.", None)
        access_paths = self._host_access_paths_on_this_computer(workspace_agent_id, host_id)
        if (
            self.local_owner_socket_path is None
            or access_paths is None
            or access_paths.layout in LAYOUTS_WITH_A_MACHINE_OF_THEIR_OWN
        ):
            # This computer runs no doorway, or the host is one whose provider gives it a machine of its own
            # that no pass from here has set up yet: neither is served by a doorway of this computer.
            return WebAccessOutcome.NOT_OFFERED
        owner_public_keys: tuple[str, ...] = ()
        if is_open:
            if access_paths.layout not in LAYOUTS_HOSTED_ON_THIS_COMPUTER:
                self._say_once_that_host_is_hosted_elsewhere(workspace_agent_id, host_id)
                return WebAccessOutcome.NOT_OFFERED
            owner_public_key = read_per_host_client_public_key(access_paths)
            if owner_public_key is None:
                self._say_once_that_host_has_no_owner_key(workspace_agent_id, host_id)
                return WebAccessOutcome.NO_OWNER_KEY
            owner_public_keys = (owner_public_key,)
        try:
            is_served = set_local_doorway_web_access(self.local_owner_socket_path, host_id, is_open, owner_public_keys)
        except LocalDoorwayError as e:
            raise MachineOperationError(str(e), None) from e
        return WebAccessOutcome.APPLIED if is_served else WebAccessOutcome.NOT_OFFERED

    def _host_access_paths_on_this_computer(self, workspace_agent_id: str, host_id: HostId) -> HostAccessPaths | None:
        """Where the host's own key material is kept here, or None when its provider or the mngr profile is not known."""
        provider_name = self._provider_name_or_none(workspace_agent_id)
        if provider_name is None or self.mngr_host_dir is None:
            return None
        profile_dir = resolve_mngr_profile_dir(self.mngr_host_dir)
        if profile_dir is None:
            return None
        return host_access_paths(profile_dir, provider_name, host_id)

    def _say_once_that_host_is_hosted_elsewhere(self, workspace_agent_id: str, host_id: HostId) -> None:
        with self._said_once_lock:
            if host_id in self._hosts_hosted_elsewhere:
                return
            self._hosts_hosted_elsewhere.add(host_id)
        logger.info(
            "Left workspace {} without web access to this computer's doorway: its host {} has no machine of "
            "its own and does not run on this computer, so no computer's doorway serves it to the web",
            workspace_agent_id,
            host_id,
        )

    def _say_once_that_host_has_no_owner_key(self, workspace_agent_id: str, host_id: HostId) -> None:
        with self._said_once_lock:
            if host_id in self._hosts_without_an_owner_key:
                return
            self._hosts_without_an_owner_key.add(host_id)
        logger.info(
            "Left workspace {} without web access to this computer's doorway: its host {} has no Ed25519 "
            "client key of its own, so nothing its owner alone could sign requests with",
            workspace_agent_id,
            host_id,
        )

    def connect_service(self, workspace_agent_id: str, service_name: str, account: str) -> None:
        """Hand an account just connected here to the workspace's machine.

        ``account`` scopes the handover to the one account the user just signed
        in, so the machine's other accounts of the same service -- which it may
        have refreshed since this computer last read it -- are never written
        over. An empty ``account`` hands over every stored account of the
        service, for the callers that cannot tell which account a sign-in
        produced.

        Raises:
            MachineOperationError: when the machine does not take it.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.connect_service(service_name, account)

    def disconnect_account(
        self, workspace_agent_id: str, service_name: str, account: str, is_service_deregistered: bool
    ) -> None:
        """Clear one account of one service from the workspace's machine, deregistering the service when asked to.

        The caller has already cleared this computer's copy; this is what takes
        the credential away from the machine itself, whose agents would
        otherwise keep using it. ``is_service_deregistered`` says the account
        was a custom service's last, so the machine's gateway stops naming the
        service in the same change; the caller drops it from the machine store
        here once the grants that named it are gone.

        Raises:
            MachineOperationError: when the machine does not take it.
        """
        # CLEANUP: drop this with the routes of ui_api_machine.py, in phase 14 of
        # specs/web-desktop-consolidation/spec.md.
        with self._machine(workspace_agent_id) as machine:
            if machine is not None:
                machine.disconnect_account(service_name, account, is_service_deregistered)

    def push_permissions(self, workspace_agent_id: str) -> None:
        """Make this computer's copy of a workspace's policy the one its machine enforces.

        Called once the edit has been made to the canonical file here, because
        what travels is a snapshot of that file: a whole policy rather than a
        delta, so what lands is exactly what the edit left behind. The edit
        has to have been made on a copy :meth:`refresh` brought up to date in
        the same operation, or one :meth:`carry_policy_edit` found still
        current: the machine takes the snapshot only while it holds the policy
        that copy was.

        Raises:
            MachinePolicyChangedOperationError: when the machine holds another
                policy by now. Nothing was applied.
            MachineOperationError: when the snapshot cannot be read, or the
                machine does not take it.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is None:
                return
            permissions_json = self._host_permissions(machine.host_id)
            if permissions_json is not None:
                machine.set_permissions(permissions_json)

    def push_permissions_and_desktop_egress_rules(self, workspace_agent_id: str) -> None:
        """Make this computer's copies of a workspace's policy and desktop egress rules the ones its machine holds.

        Called once both copies have been edited here. Both travel as whole
        snapshots in one round trip, so the machine never holds a policy that
        allows forwarding without the rules that route to it, or the reverse.
        A host with no copy of the policy here pushes nothing, as in
        :meth:`push_permissions`.

        Raises:
            MachineOperationError: when a snapshot cannot be read, when there
                is no copy of the rules to push, or when the machine does not
                take the pair.
        """
        with self._machine(workspace_agent_id) as machine:
            if machine is None:
                return
            permissions_json = self._host_permissions(machine.host_id)
            if permissions_json is None:
                return
            desktop_egress_rules_json = self._host_desktop_egress_rules(machine.host_id)
            machine.set_permissions_and_desktop_egress_rules(permissions_json, desktop_egress_rules_json)

    def carry_policy_edit(self, workspace_agent_id: str, edit: Callable[[], object]) -> None:
        """Make an edit to a workspace's policy and carry it to its machine, reading the machine only when that is needed.

        ``edit`` changes this computer's copies and pushes them, or finds
        nothing to change and pushes nothing. It runs on the copies as they
        stand while they are still what the machine last answered for, which
        costs the one round trip of its push. Copies that are anything else --
        never read, left edited by a push that failed, written by another
        process -- are read from the machine first. A machine that has moved
        on refuses the push; it is then read, which puts its policy over the
        copies here, and ``edit`` runs a second time on what was read. So
        ``edit`` has to be safe to run twice.

        Raises:
            MachineOperationError: when the machine has to be read and cannot
                be, or does not take the edit.
        """
        if not self._is_policy_edit_possible_without_reading(workspace_agent_id):
            self.refresh(workspace_agent_id)
        try:
            edit()
        except MachinePolicyChangedOperationError as e:
            logger.debug(
                "Reading the machine of workspace {} to make the edit again on the policy it holds: {}",
                workspace_agent_id,
                e,
            )
        else:
            return
        self.refresh(workspace_agent_id)
        edit()

    def _is_policy_edit_possible_without_reading(self, workspace_agent_id: str) -> bool:
        """Whether the workspace's policy can be edited here as it stands; true as well when it has no machine to read.

        Raises:
            MachineOperationError: when it is unknown whether the workspace
                has a machine, its machine is one this build leaves alone, or
                what is on record of it cannot be read.
        """
        with self._reporting_exchange_failures(workspace_agent_id):
            host_id = self.access.machine_host_for(workspace_agent_id)
            if host_id is None:
                return True
            if self.access.is_machine_recorded_as_newer(host_id):
                raise MachineRecordedAsNewerError(host_id)
            return can_edit_host_policy_without_reading(self.access.latchkey.plugin_data_dir, host_id)

    def _host_permissions(self, host_id: HostId) -> str | None:
        try:
            return read_host_permissions(self.access.latchkey.plugin_data_dir, host_id)
        except LatchkeyStoreError as e:
            raise MachineOperationError(
                f"Could not read this computer's copy of the permissions of host {host_id}: {e}", None
            ) from e

    def _host_desktop_egress_rules(self, host_id: HostId) -> str:
        try:
            desktop_egress_rules_json = read_host_desktop_egress_rules(self.access.latchkey.plugin_data_dir, host_id)
        except LatchkeyStoreError as e:
            raise MachineOperationError(
                f"Could not read this computer's copy of the desktop egress rules of host {host_id}: {e}", None
            ) from e
        if desktop_egress_rules_json is None:
            # The caller writes the copy immediately before pushing it.
            raise MachineOperationError(
                f"This computer has no copy of the desktop egress rules of host {host_id}.", None
            )
        return desktop_egress_rules_json

    @contextmanager
    def _machine(self, workspace_agent_id: str) -> Generator[MachineCredentials | None, None, None]:
        """Open the workspace's machine for one exchange, or yield ``None`` when it has none.

        A workspace with no machine of its own is the whole of the no-op case:
        its agents read what this computer already holds. Everything the
        exchange can fail with -- the machine unreachable, or reachable and
        refusing -- comes back to the caller as one error, whose
        :attr:`MachineOperationError.transfer` names the command that failed
        when one did.

        Raises:
            MachineOperationError: when there is a machine and the exchange
                against it did not succeed.
        """
        with self._reporting_exchange_failures(workspace_agent_id):
            host_id = self.access.machine_host_for(workspace_agent_id)
            if host_id is None:
                logger.debug("Workspace {} has no machine of its own; nothing to carry", workspace_agent_id)
                yield None
                return
            with self.access.open_machine(workspace_agent_id, host_id) as machine:
                yield machine

    @contextmanager
    def _reporting_exchange_failures(self, workspace_agent_id: str) -> Generator[None, None, None]:
        """Turn whatever an exchange with the workspace's machine fails with into the one error callers handle.

        Raises:
            MachineOperationError: for every failure of the exchange.
        """
        try:
            yield
        except MachinePolicyChangedError as e:
            # Nothing went wrong: the machine was changed from somewhere else, and the caller makes its edit again.
            logger.debug("Left the policy of workspace {} as its machine holds it: {}", workspace_agent_id, e)
            raise MachinePolicyChangedOperationError(str(e), None) from e
        except MACHINE_EXCHANGE_FAILURES as e:
            if is_caused_by_newer_machine(e) or isinstance(e, MachineRecordedAsNewerError):
                # Nothing went wrong: this build leaves that machine alone, and the caller says so.
                logger.debug("Left the newer machine of workspace {} alone: {}", workspace_agent_id, e)
            else:
                logger.warning("Failed a machine operation for workspace {}: {}", workspace_agent_id, e)
            raise MachineOperationError(str(e), _explained_failure(e)) from e
