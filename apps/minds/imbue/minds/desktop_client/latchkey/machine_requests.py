"""The permission requests a machine keeps, as this computer last read them.

A machine whose doorway serves the ``requests`` operation keeps every pending
request and the verdict each was given
(specs/web-desktop-consolidation/phase_8_owner_operations.md, section 5.2).
This computer holds no queue for such a machine: it reads the machine's list
and tells its windows what it read.

There are two kinds of such machine. A remote one that keeps a policy of its
own is read through its doorway's owner side, one remote command for each
read. The doorway of this computer keeps the requests of the workspaces whose
agents run here, and is read over its owner socket, one read for each of their
hosts.

A read happens when a machine first appears in discovery, periodically,
after this computer passes a verdict on to a machine, and whenever the doorway
of this computer says a machine's requests changed. The doorway says so on a
stream of its owner side, one line of JSON for each change, naming the host: a
change to a request of a local workspace, and a remote machine telling this
computer that its own requests changed. The stream keeps nothing for a
follower that is not there, so every machine is read once each time the stream
opens. Without a doorway on this computer there is no stream, and the other
reads are all there is.

A machine's first read, a read for a change and a read for the stream opening
are owed to it: one that fails is made again after a while, which grows with
each failure, until it succeeds. A periodic read that fails waits for the next
one. A remote machine that discovery reports as down is not read, and is read
as one that has just appeared once it is up again.

A remote machine is read with remote commands, which take up to a minute to
fail, so the reader's thread starts each such read on a thread of its own and
waits for none of them: no machine's read holds back another's. One machine is
never read twice at once: a machine that is due while it is being read is read
once more when that read ends.
"""

import json
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from datetime import datetime
from pathlib import Path
from typing import Final

import httpx2
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ConcurrencyGroupError
from imbue.concurrency_group.thread_utils import ObservableThread
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_HOST_HEADER
from imbue.minds.desktop_client.latchkey.local_doorway import LOCAL_DOORWAY_URL_BASE
from imbue.minds.desktop_client.latchkey.local_doorway import read_local_doorway_operations
from imbue.minds.desktop_client.latchkey.machine_access import MachineUnreachableError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.errors import LocalDoorwayError
from imbue.minds.errors import MindError
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_latchkey.devices import DEVICE_HEADER_ALL_DEVICES
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest

# The operation that lists a machine's requests, as a doorway's status names it and as its path.
REQUESTS_OPERATION: Final[str] = "requests"
_REQUESTS_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}requests"
_REQUESTS_FOLLOW_URL: Final[str] = f"{LOCAL_DOORWAY_URL_BASE}/{DOORWAY_OWNER_PATH_PREFIX}requests/follow"
_LOCAL_REQUESTS_URL: Final[str] = f"{LOCAL_DOORWAY_URL_BASE}/{_REQUESTS_PATH}"

# How often every machine is read, whatever was signalled in between: what a computer that was not told
# of a change, or was asleep through it, catches up within.
_FULL_READ_INTERVAL_SECONDS: Final[float] = 600.0
# How long the doorway of this computer is not asked again which operations it serves, once it has
# answered that it does not list requests. Every change the backend reports wakes the reader.
_LOCAL_OPERATIONS_REREAD_SECONDS: Final[float] = 30.0
_LOCAL_READ_TIMEOUT_SECONDS: Final[float] = 10.0
# How long a machine is left alone after a read it was owed failed, so one that cannot be reached is not
# asked at every wake. Each further failure lengthens the wait, up to how often every machine is read anyway.
_FAILED_READ_RETRY_SECONDS: Final[float] = 30.0
_FAILED_READ_RETRY_GROWTH: Final[float] = 2.0
_FAILED_READ_RETRY_MAX_SECONDS: Final[float] = _FULL_READ_INTERVAL_SECONDS
# The states in which a remote host's machine is not there to be opened, the ones a carry to a machine is
# held in (``latchkey_auto_register``). A host that could not be observed (``UNKNOWN``, ``UNAUTHENTICATED``)
# is not among them, since it may well be up, and the read that fails against it says what is wrong.
_DOWN_HOST_STATES: Final[frozenset[HostState]] = frozenset(
    {
        HostState.BUILDING,
        HostState.STARTING,
        HostState.STOPPING,
        HostState.STOPPED,
        HostState.PAUSED,
        HostState.CRASHED,
        HostState.FAILED,
        HostState.DESTROYED,
    }
)
# The doorway writes a blank line every two seconds to a stream with nothing to say, so a stream that
# is silent for this long has broken.
_FOLLOW_TIMEOUT: Final[httpx2.Timeout] = httpx2.Timeout(connect=10.0, read=10.0, write=10.0, pool=10.0)
_FOLLOW_RECONNECT_MIN_DELAY_SECONDS: Final[float] = 1.0
_FOLLOW_RECONNECT_MAX_DELAY_SECONDS: Final[float] = 30.0
_FOLLOW_RECONNECT_DELAY_GROWTH: Final[float] = 2.0

_READER_THREAD_NAME: Final[str] = "latchkey-machine-requests-reader"
_FOLLOWER_THREAD_NAME: Final[str] = "latchkey-machine-requests-follower"
_HOST_READ_THREAD_NAME_PREFIX: Final[str] = "latchkey-machine-requests-read-"


class MachineRequestsUnreadableError(MindError):
    """Raised when a machine's list of requests could not be read, or is not one this build reads."""


class MachineRequest(FrozenModel):
    """One pending permission request a machine keeps, as its ``requests`` operation answers it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    request_id: str = Field(description="The id the machine gave the request")
    agent_id: str = Field(description="The agent that filed it")
    kind: str = Field(description="The kind the agent named, such as 'predefined' or 'file-sharing'")
    payload: dict[str, JsonValue] = Field(description="What the agent asked for, as it sent it")
    rationale: str = Field(description="The agent's reason")
    created_at: datetime = Field(description="When the request was filed")
    devices: str | tuple[str, ...] | None = Field(
        description=(
            "The computers a request for a computer's own feature was addressed to: '*' for every one, or their "
            "device ids. None for a request for a third-party service, which any client may answer."
        )
    )

    def is_for_computer(self, device_id: str) -> bool:
        """Whether this computer is one the request may be answered on."""
        if self.devices is None:
            return True
        if isinstance(self.devices, str):
            return self.devices == DEVICE_HEADER_ALL_DEVICES
        return device_id in self.devices

    def as_filed(self) -> dict[str, JsonValue]:
        """The request as its agent sent it: the body a gateway is filed one with."""
        return {"agent_id": self.agent_id, "rationale": self.rationale, "type": self.kind, "payload": self.payload}


class MachineVerdict(FrozenModel):
    """The verdict a request was given, as a machine keeps it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    request_id: str = Field(description="The request the verdict is on")
    agent_id: str = Field(description="The agent that filed the request")
    kind: str = Field(description="The kind of the request")
    verdict: RequestStatus = Field(description="What was decided")
    resolved_at: datetime = Field(description="When it was decided")


class MachineRequestsReading(FrozenModel):
    """What one read of a machine's ``requests`` operation answered."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    pending: tuple[MachineRequest, ...] = Field(default=(), description="The pending requests, oldest first")
    resolved: tuple[MachineVerdict, ...] = Field(default=(), description="The verdicts of the last day, oldest first")


class HeldRequest(FrozenModel):
    """A pending request a machine keeps, with the host whose machine keeps it."""

    host_id: HostId = Field(description="The host whose machine keeps the request")
    request: MachineRequest = Field(description="The request, as the machine answered it")


@pure
def parse_machine_requests(status_code: int, body: bytes) -> MachineRequestsReading:
    """The reading an answer of the ``requests`` operation holds.

    Raises:
        MachineRequestsUnreadableError: when the answer is not the operation's.
    """
    if status_code != 200:
        raise MachineRequestsUnreadableError(f"the requests operation answered HTTP {status_code}")
    try:
        return MachineRequestsReading.model_validate_json(body)
    except ValidationError as e:
        raise MachineRequestsUnreadableError(
            f"the requests operation answered something this build cannot read: {e}"
        ) from e


class MachineHeldRequests(MutableModel):
    """What each machine that keeps its own requests last answered, for every surface that shows requests.

    A host is here from the moment it is known to be served this way, with
    nothing pending until its machine is first read, and keeps its last
    reading while a later read fails.
    """

    _reading_by_host_id: dict[HostId, MachineRequestsReading] = PrivateAttr(default_factory=dict)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def serve(self, host_ids: AbstractSet[HostId]) -> bool:
        """Make ``host_ids`` exactly the hosts whose requests their machines keep; whether that changed anything."""
        with self._lock:
            served_before = set(self._reading_by_host_id)
            for host_id in served_before - host_ids:
                del self._reading_by_host_id[host_id]
            for host_id in host_ids - served_before:
                self._reading_by_host_id[host_id] = MachineRequestsReading()
            return served_before != set(host_ids)

    def record(self, host_id: HostId, reading: MachineRequestsReading) -> bool:
        """Keep ``reading`` as what the machine of ``host_id`` holds; whether it differs from the last one.

        Nothing is kept for a host that is not served this way any more.
        """
        with self._lock:
            if host_id not in self._reading_by_host_id or self._reading_by_host_id[host_id] == reading:
                return False
            self._reading_by_host_id[host_id] = reading
            return True

    def readings(self) -> dict[HostId, MachineRequestsReading]:
        """The last reading of every host served this way."""
        with self._lock:
            return dict(self._reading_by_host_id)


class _ServedHost(FrozenModel):
    """A host whose requests its machine keeps, and how that machine is read."""

    host_id: HostId = Field(description="The host")
    workspace_agent_id: str = Field(description="A workspace on the host, which its machine is opened through")
    is_on_this_computer: bool = Field(description="Whether the doorway of this computer is what keeps its requests")


class _ClaimedRead(FrozenModel):
    """A read of one host that a pass found due and claimed, so that no other read of the host starts beside it."""

    host: _ServedHost = Field(description="The host, and how its machine is read")
    is_owed: bool = Field(description="Whether the read is owed to the host, and so made again after it fails")


class _DueReads(FrozenModel):
    """What one pass over the served hosts found to do."""

    claimed_reads: tuple[_ClaimedRead, ...] = Field(description="The reads that are due, each claimed for its host")
    is_served_changed: bool = Field(description="Whether the hosts served this way are other ones than before")


def read_requests_from_local_doorway(owner_socket_path: Path, host_id: HostId) -> MachineRequestsReading:
    """Read the requests the doorway of this computer keeps for one local workspace's host.

    Raises:
        MachineRequestsUnreadableError: when the doorway cannot be asked, or does not answer its list.
    """
    with httpx2.Client(transport=httpx2.HTTPTransport(uds=str(owner_socket_path))) as client:
        try:
            response = client.get(
                _LOCAL_REQUESTS_URL, headers={DOORWAY_HOST_HEADER: str(host_id)}, timeout=_LOCAL_READ_TIMEOUT_SECONDS
            )
        except httpx2.HTTPError as e:
            raise MachineRequestsUnreadableError(
                f"the doorway of this computer could not be asked: {type(e).__name__}: {e}"
            ) from e
    return parse_machine_requests(response.status_code, response.content)


def follow_local_doorway_request_changes(owner_socket_path: Path) -> Iterator[HostId | None]:
    """Yield what the doorway of this computer says on its stream of changes, for as long as the stream lasts.

    The first thing yielded is None, once the stream is open. After it comes
    the host of each change, and None for each line that names none: the
    doorway writes a blank line to a stream with nothing to say, which gives
    the caller a moment to stop following.

    Raises:
        MachineRequestsUnreadableError: when the stream cannot be opened, breaks, goes silent, or is ended by
            the doorway.
    """
    try:
        with httpx2.Client(
            transport=httpx2.HTTPTransport(uds=str(owner_socket_path)), timeout=_FOLLOW_TIMEOUT
        ) as client:
            with client.stream("GET", _REQUESTS_FOLLOW_URL) as response:
                if response.status_code != httpx2.codes.OK:
                    raise MachineRequestsUnreadableError(
                        f"the doorway of this computer answered HTTP {response.status_code} for its stream"
                    )
                yield None
                for raw_line in response.iter_lines():
                    yield _host_of_change_line(raw_line)
    except httpx2.HTTPError as e:
        raise MachineRequestsUnreadableError(
            f"the stream of the doorway of this computer broke: {type(e).__name__}: {e}"
        ) from e
    # A stream its doorway ended is followed again after a pause, as a broken one is.
    raise MachineRequestsUnreadableError("the doorway of this computer ended its stream")


def _host_of_change_line(raw_line: str) -> HostId | None:
    """The host one line of the stream names, or None for a line that names none this build reads."""
    line = raw_line.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
        return HostId(parsed["host"])
    except (ValueError, KeyError, TypeError) as e:
        logger.warning("Ignored a line of the doorway's stream of request changes that names no host: {}", e)
        return None


class MachineRequestsReader(MutableModel):
    """Reads the requests each machine keeps into :class:`MachineHeldRequests`, and says when they changed."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    held_requests: MachineHeldRequests = Field(frozen=True, description="Where every reading is kept.")
    machine_operator: MachineOperator = Field(
        frozen=True, description="Reaches the doorway of a remote workspace's machine."
    )
    backend_resolver: BackendResolverInterface = Field(
        frozen=True, description="Lists the workspaces, places each on its host, and says which hosts are down."
    )
    local_owner_socket_path: Path | None = Field(
        frozen=True,
        description="The owner socket of the doorway of this computer, or None when this computer runs none.",
    )
    on_change: Callable[[], None] = Field(
        frozen=True,
        description=(
            "Called when what the windows are told has changed: from the reader's thread, and from the thread "
            "a remote machine is read on."
        ),
    )
    concurrency_group: ConcurrencyGroup = Field(
        frozen=True, description="Owns the reader's two threads, and the thread each remote machine is read on."
    )
    full_read_interval_seconds: float = Field(
        default=_FULL_READ_INTERVAL_SECONDS, frozen=True, description="How often every machine is read."
    )
    failed_read_retry_seconds: float = Field(
        default=_FAILED_READ_RETRY_SECONDS,
        frozen=True,
        description=(
            "How long a machine is left alone after the first failure of a read it was owed; each further "
            "failure doubles the wait, up to how often every machine is read."
        ),
    )
    clock: Callable[[], float] = Field(default=time.monotonic, frozen=True, description="Seconds, monotonic")

    _stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _wake_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _reader_thread: ObservableThread | None = PrivateAttr(default=None)
    # Held for every use of the attributes below, down to the hosts that became due while their read was
    # claimed: the reader's thread, the follower's and the thread of each remote read all use them. A
    # synchronous pass waits on it for every claimed read to end.
    _condition: threading.Condition = PrivateAttr(default_factory=threading.Condition)
    # Hosts a read succeeded for since their machine was last found down, so a wake that reports nothing
    # new about a host costs no read of it; each with whether it was read from the doorway of this
    # computer. A remote host is read from there until its machine is on record here, and that reading
    # is not one of its machine.
    _is_read_on_this_computer_by_host_id: dict[HostId, bool] = PrivateAttr(default_factory=dict)
    # When each host is read again whose last read failed and was owed to it: its first, one for a change
    # it was said to have, or one for the stream opening. No host is in here while it is being read.
    _retry_at_by_host_id: dict[HostId, float] = PrivateAttr(default_factory=dict)
    # How long each host was last left alone after a failed read, until a read of it succeeds.
    _retry_delay_by_host_id: dict[HostId, float] = PrivateAttr(default_factory=dict)
    # Hosts the doorway of this computer said changed, waiting for the reader's next pass.
    _signalled_host_ids: set[HostId] = PrivateAttr(default_factory=set)
    # Whether the stream opened since the last pass, which then reads every host.
    _is_every_host_owed: bool = PrivateAttr(default=False)
    # Hosts whose read is claimed: in flight, or about to be.
    _host_ids_being_read: set[HostId] = PrivateAttr(default_factory=set)
    # Hosts that became due while their read was claimed, each with whether the read it is due for is owed
    # to it. The thread that holds the claim reads such a host once more.
    _is_next_read_owed_by_host_id: dict[HostId, bool] = PrivateAttr(default_factory=dict)
    # What the doorway of this computer last said it serves, which only the thread that makes a pass uses.
    _local_operations: frozenset[str] = PrivateAttr(default_factory=frozenset)
    _local_operations_read_at: float | None = PrivateAttr(default=None)

    def start(self) -> None:
        """Start reading: every machine now, each new one as it appears, all of them periodically, and on each signal."""
        if self._reader_thread is not None:
            return
        self._stop_event.clear()
        self._reader_thread = start_mngr_thread(
            self.concurrency_group, target=self._run, name=_READER_THREAD_NAME, daemon=True, is_checked=False
        )
        if self.local_owner_socket_path is not None:
            start_mngr_thread(
                self.concurrency_group,
                target=self._follow,
                args=(self.local_owner_socket_path,),
                name=_FOLLOWER_THREAD_NAME,
                daemon=True,
                is_checked=False,
            )

    def stop(self) -> None:
        """Stop reading: no read starts from here on, and one in flight ends when its machine answers or fails."""
        with self._condition:
            self._stop_event.set()
        self._wake_event.set()

    def notice_topology_change(self) -> None:
        """Wake the reader so a machine that has just appeared in discovery is read without waiting for the interval."""
        self._wake_event.set()

    def notice_change_on(self, host_id: HostId) -> None:
        """Have the reader read the machine of ``host_id`` again, whose requests are said to have changed."""
        with self._condition:
            self._signalled_host_ids.add(host_id)
        self._wake_event.set()

    def notice_stream_opened(self) -> None:
        """Have the reader read every machine once, for what changed while nothing followed the stream."""
        with self._condition:
            self._is_every_host_owed = True
        self._wake_event.set()

    def read_once(self, is_every_host: bool) -> None:
        """One pass, synchronously: every served host, or only the ones a read is owed to.

        A read is owed to a host that was never read, to one said to have
        changed, and to every host once the stream has opened. One that fails
        stays owed, and is made again once its retry delay has passed. A
        read made only because every host is read is owed to nobody.

        A remote host that is down is not read, whatever asks for it. It
        counts as never read from then on, so it is read once it is up again,
        which wakes the reader as every change in discovery does.

        Every read that is due is made on the calling thread, one after
        another, and the pass ends once no read is in flight, its own or one
        the reader's thread started.
        """
        due = self._claim_due_reads(is_every_host)
        is_changed = due.is_served_changed
        for claimed_read in due.claimed_reads:
            is_changed = self._read_claimed(claimed_read) or is_changed
        if is_changed:
            self.on_change()
        with self._condition:
            self._condition.wait_for(lambda: not self._host_ids_being_read)

    def _read_without_waiting_on_remote_machines(self, is_every_host: bool) -> None:
        """One pass that starts each remote read that is due on a thread of its own, and waits for none of them.

        A host on this computer is read here, over a socket of the doorway of
        this computer.
        """
        due = self._claim_due_reads(is_every_host)
        is_changed = due.is_served_changed
        for claimed_read in due.claimed_reads:
            if not claimed_read.host.is_on_this_computer:
                self._start_claimed_read_on_own_thread(claimed_read)
        for claimed_read in due.claimed_reads:
            if claimed_read.host.is_on_this_computer:
                is_changed = self._read_claimed(claimed_read) or is_changed
        if is_changed:
            self.on_change()

    def _claim_due_reads(self, is_every_host: bool) -> _DueReads:
        """List the served hosts, and claim the read of each one that is due and that nothing is reading.

        A host that is due while its read is claimed is left to the thread
        that holds the claim, which reads it once more. A signal is taken in
        the same hold of the lock that claims or leaves its host, so a signal
        that is no longer waiting has been acted on.
        """
        with self._condition:
            is_stream_opened = self._is_every_host_owed
            self._is_every_host_owed = False
        served = self._served_hosts(is_status_reread=is_every_host or is_stream_opened)
        down_host_ids = frozenset(host_id for host_id, host in served.items() if self._is_machine_down(host))
        now = self.clock()
        claimed_reads: list[_ClaimedRead] = []
        with self._condition:
            is_served_changed = self.held_requests.serve(frozenset(served))
            self._forget_hosts_not_served_locked(served)
            signalled = frozenset(self._signalled_host_ids)
            self._signalled_host_ids.clear()
            for host_id, host in served.items():
                is_signalled = is_stream_opened or host_id in signalled
                if host_id in down_host_ids:
                    self._is_read_on_this_computer_by_host_id.pop(host_id, None)
                    self._retry_at_by_host_id.pop(host_id, None)
                    self._retry_delay_by_host_id.pop(host_id, None)
                elif host_id in self._host_ids_being_read:
                    if is_every_host or is_signalled:
                        self._is_next_read_owed_by_host_id[host_id] = is_signalled or (
                            self._is_next_read_owed_by_host_id.get(host_id, False)
                        )
                else:
                    retry_at = self._retry_at_by_host_id.get(host_id)
                    is_read_this_way = (
                        self._is_read_on_this_computer_by_host_id.get(host_id) == host.is_on_this_computer
                    )
                    is_owed_from_before = not is_read_this_way or retry_at is not None
                    is_owed_read_due = is_owed_from_before and (retry_at is None or now >= retry_at)
                    if is_every_host or is_signalled or is_owed_read_due:
                        self._host_ids_being_read.add(host_id)
                        self._retry_at_by_host_id.pop(host_id, None)
                        claimed_reads.append(_ClaimedRead(host=host, is_owed=is_signalled or is_owed_from_before))
        return _DueReads(claimed_reads=tuple(claimed_reads), is_served_changed=is_served_changed)

    def _forget_hosts_not_served_locked(self, served: Mapping[HostId, _ServedHost]) -> None:
        """Drop what is kept about each host that is not served this way any more.

        A claim on such a host is kept until its read ends, so no other read
        of the host starts beside that one. Must be called with ``_condition``
        held.
        """
        for host_id in self._is_read_on_this_computer_by_host_id.keys() - served.keys():
            del self._is_read_on_this_computer_by_host_id[host_id]
        for host_id in self._retry_at_by_host_id.keys() - served.keys():
            del self._retry_at_by_host_id[host_id]
        for host_id in self._retry_delay_by_host_id.keys() - served.keys():
            del self._retry_delay_by_host_id[host_id]
        for host_id in self._is_next_read_owed_by_host_id.keys() - served.keys():
            del self._is_next_read_owed_by_host_id[host_id]

    def _start_claimed_read_on_own_thread(self, claimed_read: _ClaimedRead) -> None:
        """Start the thread that makes a claimed read, or give the claim up when none can be started.

        The thread is started in the hold of the lock that :meth:`stop` sets
        its event in, so none is started once the reader is stopped. A group
        that can no longer run work means that the app is shutting down.
        """
        host_id = claimed_read.host.host_id
        with self._condition:
            if not self._stop_event.is_set():
                try:
                    start_mngr_thread(
                        self.concurrency_group,
                        target=self._read_claimed_and_tell,
                        args=(claimed_read,),
                        name=f"{_HOST_READ_THREAD_NAME_PREFIX}{host_id}",
                        daemon=True,
                        is_checked=False,
                    )
                except (OSError, RuntimeError, ConcurrencyGroupError, ConcurrencyExceptionGroup) as e:
                    logger.debug("Started no read of host {}: the app is shutting down ({})", host_id, e)
                else:
                    return
            self._give_up_claim_locked(host_id)

    def _read_claimed_and_tell(self, claimed_read: _ClaimedRead) -> None:
        if self._read_claimed(claimed_read):
            self.on_change()

    def _read_claimed(self, claimed_read: _ClaimedRead) -> bool:
        """Make a claimed read and each read its host becomes due for meanwhile; whether any changed what is listed.

        The claim is given up when no read is left to make. Nothing is kept
        of a read whose host is not served this way any more by the time it
        ends.
        """
        host = claimed_read.host
        is_changed = False
        is_owed: bool | None = claimed_read.is_owed
        try:
            while is_owed is not None:
                reading = self._read(host)
                with self._condition:
                    is_served = host.host_id in self.held_requests.readings()
                    if is_served and reading is not None:
                        self._is_read_on_this_computer_by_host_id[host.host_id] = host.is_on_this_computer
                        self._retry_delay_by_host_id.pop(host.host_id, None)
                        is_changed = self.held_requests.record(host.host_id, reading) or is_changed
                    is_owed = self._keep_or_give_up_claim_locked(
                        host.host_id, is_read_still_owed=is_served and is_owed and reading is None
                    )
        finally:
            # A read that raised what it does not catch still holds its claim, which would keep every later
            # pass from reading the host.
            if is_owed is not None:
                with self._condition:
                    self._give_up_claim_locked(host.host_id)
        return is_changed

    def _keep_or_give_up_claim_locked(self, host_id: HostId, is_read_still_owed: bool) -> bool | None:
        """Decide what follows a read that has just ended. Must be called with ``_condition`` held.

        A host that became due meanwhile keeps its claim and is read once
        more: the answer is whether that read is owed to it. Any other gives
        its claim up, a read it is still owed is set to be made again after
        its retry delay, and the answer is None. Giving the claim up in the
        hold of the lock that finds the host not due leaves no moment in which
        a pass could leave a due host to a thread that has finished with it.
        """
        is_owed_again = self._is_next_read_owed_by_host_id.pop(host_id, None)
        if is_owed_again is not None and not self._stop_event.is_set():
            return is_owed_again or is_read_still_owed
        if is_read_still_owed:
            self._retry_at_by_host_id[host_id] = self.clock() + self._lengthened_retry_delay_locked(host_id)
            self._wake_event.set()
        self._give_up_claim_locked(host_id)
        return None

    def _give_up_claim_locked(self, host_id: HostId) -> None:
        """Let the next pass that finds the host due read it. Must be called with ``_condition`` held."""
        self._host_ids_being_read.discard(host_id)
        self._is_next_read_owed_by_host_id.pop(host_id, None)
        self._condition.notify_all()

    def _is_machine_down(self, host: _ServedHost) -> bool:
        """Whether the machine a host's requests are read from is one discovery reports as down.

        Never for a host on this computer: its requests are kept by the
        doorway of this computer, which answers for a workspace that is
        stopped as for one that runs.
        """
        return not host.is_on_this_computer and self.backend_resolver.get_host_state(host.host_id) in _DOWN_HOST_STATES

    def _lengthened_retry_delay_locked(self, host_id: HostId) -> float:
        """How long a host is left alone after one more failed read of it, which is kept for the next failure.

        Must be called with ``_condition`` held.
        """
        previous_delay = self._retry_delay_by_host_id.get(host_id)
        delay = (
            self.failed_read_retry_seconds
            if previous_delay is None
            else min(previous_delay * _FAILED_READ_RETRY_GROWTH, _FAILED_READ_RETRY_MAX_SECONDS)
        )
        self._retry_delay_by_host_id[host_id] = delay
        return delay

    def _run(self) -> None:
        next_full_read_at = self.clock()
        while not self._stop_event.is_set():
            # Cleared before the hosts are listed, so a signal that lands during the pass wakes the next one.
            self._wake_event.clear()
            if self._stop_event.is_set():
                return
            is_full_pass = self.clock() >= next_full_read_at
            self._read_without_waiting_on_remote_machines(is_every_host=is_full_pass)
            if is_full_pass:
                next_full_read_at = self.clock() + self.full_read_interval_seconds
            with self._condition:
                next_read_at = min([next_full_read_at, *self._retry_at_by_host_id.values()])
            # A read that ends owed to its host still sets when it is made again, and wakes this wait for it.
            self._wake_event.wait(timeout=max(0.0, next_read_at - self.clock()))

    def _follow(self, owner_socket_path: Path) -> None:
        """Hold the stream of the doorway of this computer open, and signal the reader for what it says."""
        delay = _FOLLOW_RECONNECT_MIN_DELAY_SECONDS
        while not self._stop_event.is_set():
            try:
                for position, host_id in enumerate(follow_local_doorway_request_changes(owner_socket_path)):
                    if self._stop_event.is_set():
                        return
                    delay = _FOLLOW_RECONNECT_MIN_DELAY_SECONDS
                    if position == 0:
                        self.notice_stream_opened()
                    if host_id is not None:
                        self.notice_change_on(host_id)
            except MachineRequestsUnreadableError as e:
                logger.debug("Following the request changes of this computer's doorway again in {:.0f}s: {}", delay, e)
                if self._stop_event.wait(timeout=delay):
                    return
                delay = min(delay * _FOLLOW_RECONNECT_DELAY_GROWTH, _FOLLOW_RECONNECT_MAX_DELAY_SECONDS)

    def _served_hosts(self, is_status_reread: bool) -> dict[HostId, _ServedHost]:
        """Every host whose requests its machine keeps, each with a workspace it is read through."""
        is_local_doorway_listing = REQUESTS_OPERATION in self._operations_of_local_doorway(is_status_reread)
        served: dict[HostId, _ServedHost] = {}
        for workspace_agent_id in self.backend_resolver.list_active_workspace_ids():
            host = self._served_host_of(str(workspace_agent_id), is_local_doorway_listing)
            if host is not None and host.host_id not in served:
                served[host.host_id] = host
        return served

    def _served_host_of(self, workspace_agent_id: str, is_local_doorway_listing: bool) -> _ServedHost | None:
        try:
            machine_host_id = self.machine_operator.access.machine_host_for(workspace_agent_id)
            own_policy_host_id = self.machine_operator.host_with_own_policy(workspace_agent_id)
        except (MachineUnreachableError, MachineOperationError) as e:
            logger.debug(
                "Could not tell whether the machine of workspace {} keeps its requests: {}", workspace_agent_id, e
            )
            return None
        if own_policy_host_id is not None:
            return _ServedHost(
                host_id=own_policy_host_id, workspace_agent_id=workspace_agent_id, is_on_this_computer=False
            )
        # CLEANUP: drop this in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine keeps
        # its own requests: one that does not has them in this computer's own gateway's queue.
        if machine_host_id is not None:
            return None
        local_host_id = resolve_workspace_host_id(self.backend_resolver, workspace_agent_id)
        if local_host_id is None or not is_local_doorway_listing:
            return None
        return _ServedHost(host_id=local_host_id, workspace_agent_id=workspace_agent_id, is_on_this_computer=True)

    def _operations_of_local_doorway(self, is_reread: bool) -> frozenset[str]:
        """The operations the doorway of this computer names, asked for again when ``is_reread`` or when not known yet."""
        if self.local_owner_socket_path is None:
            return frozenset()
        now = self.clock()
        is_known = self._local_operations_read_at is not None and (
            REQUESTS_OPERATION in self._local_operations
            or now - self._local_operations_read_at < _LOCAL_OPERATIONS_REREAD_SECONDS
        )
        if is_known and not is_reread:
            return self._local_operations
        try:
            self._local_operations = read_local_doorway_operations(self.local_owner_socket_path)
        except LocalDoorwayError as e:
            logger.debug("Could not ask the doorway of this computer which operations it serves: {}", e)
            self._local_operations = frozenset()
        self._local_operations_read_at = now
        return self._local_operations

    def _read(self, host: _ServedHost) -> MachineRequestsReading | None:
        """Read one host's requests from its machine, or None when the read failed.

        A read the host was owed is then made again once its retry delay
        has passed, and any other waits for the next time every host is read.
        """
        try:
            if host.is_on_this_computer:
                if self.local_owner_socket_path is None:
                    return None
                return read_requests_from_local_doorway(self.local_owner_socket_path, host.host_id)
            # A machine met for the first time: its grants for this computer are taken over before anything is shown.
            self.machine_operator.take_over_own_policy(host.workspace_agent_id)
            answer = self.machine_operator.send_doorway_request(
                host.workspace_agent_id, DoorwayOwnerRequest(method="GET", path=_REQUESTS_PATH)
            )
            return parse_machine_requests(answer.status_code, answer.body)
        except MachineOperationError as e:
            # The operator has said why the machine could not be reached.
            logger.debug("Left the permission requests of host {} as they were last read: {}", host.host_id, e)
            return None
        except MachineRequestsUnreadableError as e:
            logger.warning("Could not read the permission requests the machine of host {} keeps: {}", host.host_id, e)
            return None
