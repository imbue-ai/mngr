"""The one place the desktop client answers "what permission requests are pending?".

There is no mirrored copy of the queue: the latchkey gateway's own
persisted pending set (``GET /permission-requests``) is read on demand,
and a request counts as answered once a response event exists for it --
the response event log (``~/.minds/events/requests/events.jsonl``) is
the durable record of every verdict, seeded into memory at construction
and indexed through :meth:`record_response` as new verdicts are written
(the resolve epilogue owns the durable append). Because the in-memory
response index is append-only and keyed by request id, there is no
read-modify-write anywhere and therefore nothing to lock: a lost-update
race on pending state is unrepresentable.

Pending requests are served in the gateway's own shape,
:class:`~imbue.minds.desktop_client.latchkey.gateway_client.StreamedPermissionRequest`;
readers dispatch on the concrete type of ``request.payload``.

A machine that keeps its own requests is the exception to all of that
(:mod:`imbue.minds.desktop_client.latchkey.machine_requests`): its pending
requests and their verdicts are the machine's, read from it, and this
computer's gateway holds none of them. :class:`MachineAwarePendingRequests`
answers both kinds as one set, each request once.
"""

from abc import ABC
from abc import abstractmethod
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.machine_requests import HeldRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReading
from imbue.minds.desktop_client.latchkey.response_events import RequestResponseEvent
from imbue.minds.desktop_client.latchkey.response_events import load_response_events
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.store import permissions_path_for_host


def host_of_policy_path(plugin_data_dir: Path, policy_path: Path) -> HostId | None:
    """The host whose policy on this computer a path names, or None for a path that names no host's policy.

    A request this computer's gateway keeps records the file its filing
    agent's token names, which for a workspace's agent is a link to its
    host's policy.
    """
    followed = policy_path.resolve()
    try:
        host_id = HostId(followed.parent.name)
    except InvalidRandomIdError:
        return None
    return host_id if followed == permissions_path_for_host(plugin_data_dir, host_id).resolve() else None


class PendingRequestWithHolder(FrozenModel):
    """A pending request, with how its machine keeps it when its machine does."""

    request: StreamedPermissionRequest = Field(description="The request, in the shape every reader takes")
    held: HeldRequest | None = Field(
        description="The request as its machine keeps it, or None for one this computer's gateway keeps"
    )


class PendingRequestsInterface(ABC):
    """Pending permission requests and recorded verdicts, as the routes read them."""

    @abstractmethod
    def list_pending(self) -> tuple[StreamedPermissionRequest, ...]:
        """Every currently pending request, newest first."""

    @abstractmethod
    def get_pending(self, request_id: str) -> StreamedPermissionRequest | None:
        """The named pending request, or None when it is not pending."""

    @abstractmethod
    def get_pending_with_holder(self, request_id: str) -> PendingRequestWithHolder | None:
        """The named pending request and who keeps it, or None when it is not pending.

        The two come from one reading of what the machines keep. Asked for one
        after the other, a request its machine keeps is answered as one this
        computer's gateway keeps when the machines are read again in between,
        and its verdict is then recorded in the wrong place.
        """

    @abstractmethod
    def is_resolved(self, request_id: str) -> bool:
        """Whether a grant/deny response has been recorded for this request."""

    @abstractmethod
    def record_response(self, event: RequestResponseEvent) -> None:
        """Index a just-recorded verdict so pending/resolved reads see it at once."""

    @abstractmethod
    def responses(self) -> tuple[RequestResponseEvent, ...]:
        """Every recorded verdict, oldest first (later duplicates win per id)."""

    @abstractmethod
    def held_by_machine(self, request_id: str) -> HeldRequest | None:
        """The named pending request as its machine keeps it, or None for one this computer's gateway keeps."""

    @abstractmethod
    def hosts_keeping_verdicts(self) -> dict[str, HostId]:
        """The host whose machine keeps the verdict, by the request's id, for every verdict a machine keeps."""


class GatewayPendingRequests(MutableModel, PendingRequestsInterface):
    """Gateway-backed pending set plus the response-log verdict index.

    ``list_pending`` is one loopback GET against the gateway; a failed read
    falls back to the last successful list (re-filtered against verdicts
    recorded since) so a gateway restart degrades to briefly-stale rather
    than empty.
    """

    gateway_client: LatchkeyGatewayClient = Field(
        frozen=True, description="Client for the gateway's permission-requests endpoints."
    )
    data_dir: Path = Field(frozen=True, description="Imbue Studio data dir holding the response event log.")

    _responses_by_request_id: dict[str, RequestResponseEvent] = PrivateAttr(default_factory=dict)
    _last_good_pending: tuple[StreamedPermissionRequest, ...] = PrivateAttr(default=())

    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    @classmethod
    def load(cls, gateway_client: LatchkeyGatewayClient, data_dir: Path) -> "GatewayPendingRequests":
        """Build the view with its verdict index seeded from the response log."""
        view = cls(gateway_client=gateway_client, data_dir=data_dir)
        for event in load_response_events(data_dir):
            view._responses_by_request_id[event.request_event_id] = event
        return view

    def list_pending(self) -> tuple[StreamedPermissionRequest, ...]:
        try:
            streamed = self.gateway_client.list_permission_requests()
        except LatchkeyGatewayClientError as e:
            logger.warning("Could not list pending permission requests from the gateway: {}", e)
            return self._without_resolved(self._last_good_pending)
        pending = self._without_resolved(tuple(reversed(streamed)))
        self._last_good_pending = pending
        return pending

    def get_pending(self, request_id: str) -> StreamedPermissionRequest | None:
        return next((req for req in self.list_pending() if req.request_id == request_id), None)

    def get_pending_with_holder(self, request_id: str) -> PendingRequestWithHolder | None:
        request = self.get_pending(request_id)
        return None if request is None else PendingRequestWithHolder(request=request, held=None)

    def is_resolved(self, request_id: str) -> bool:
        return request_id in self._responses_by_request_id

    def record_response(self, event: RequestResponseEvent) -> None:
        self._responses_by_request_id[event.request_event_id] = event

    def responses(self) -> tuple[RequestResponseEvent, ...]:
        return tuple(self._responses_by_request_id.values())

    def held_by_machine(self, request_id: str) -> HeldRequest | None:
        return None

    def hosts_keeping_verdicts(self) -> dict[str, HostId]:
        return {}

    def _without_resolved(
        self, requests: tuple[StreamedPermissionRequest, ...]
    ) -> tuple[StreamedPermissionRequest, ...]:
        # The gateway keeps listing a request whose deny-time DELETE failed;
        # the recorded verdict wins, so it never resurfaces as pending.
        return tuple(req for req in requests if req.request_id not in self._responses_by_request_id)


def _streamed_request_of(
    request: MachineRequest,
    # The policy this computer writes a grant of the request into.
    target: Path,
) -> StreamedPermissionRequest:
    """A request a machine keeps, in the shape every reader of pending requests takes.

    Raises:
        ValidationError: for a request this build cannot read.
    """
    return StreamedPermissionRequest.model_validate(
        {
            "request_id": request.request_id,
            "agent_id": request.agent_id,
            "rationale": request.rationale,
            "request_type": request.kind,
            "payload": request.payload,
            "target": str(target),
            "effect": {},
            "created_at": request.created_at,
        }
    )


class MachineAwarePendingRequests(MutableModel, PendingRequestsInterface):
    """Every pending request this computer can answer: its own gateway's, and the ones machines keep.

    A request a machine keeps is listed when it is addressed to this computer,
    to every computer, or to none (a request for a third-party service). The
    gateway's own queue is listed without the requests of any host whose
    machine keeps them, so no request is listed twice: a record the gateway
    holds for such a host is one from before its machine kept them.

    A verdict a machine keeps counts as recorded, beside the ones in this
    computer's own log.
    """

    own_queue: PendingRequestsInterface = Field(
        frozen=True, description="This computer's own gateway's queue and its log of verdicts."
    )
    held_requests: MachineHeldRequests = Field(frozen=True, description="What each machine last answered it keeps.")
    plugin_data_dir: Path = Field(frozen=True, description="Where this computer keeps each host's policy.")
    device_id: str = Field(frozen=True, description="This computer's device id; empty when it has none.")

    # The requests this build cannot read that a warning was logged for. The pending requests are listed on every
    # pass that tells the windows of them, so such a request is warned about the first time only.
    _unreadable_request_ids: set[str] = PrivateAttr(default_factory=set)

    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    def list_pending(self) -> tuple[StreamedPermissionRequest, ...]:
        return self._list_pending_of(self.held_requests.readings())

    def _list_pending_of(
        self, readings: Mapping[HostId, MachineRequestsReading]
    ) -> tuple[StreamedPermissionRequest, ...]:
        """Every pending request this computer can answer, where the machines keep what ``readings`` says."""
        # CLEANUP: drop the gateway's own queue from this view in phase 14 of
        # specs/web-desktop-consolidation/spec.md, once every machine keeps its own requests.
        own = tuple(
            request
            for request in self.own_queue.list_pending()
            if host_of_policy_path(self.plugin_data_dir, Path(request.target)) not in readings
        )
        held = tuple(
            streamed
            for host_id, reading in readings.items()
            for request in reading.pending
            if request.is_for_computer(self.device_id)
            for streamed in (self._readable(request, permissions_path_for_host(self.plugin_data_dir, host_id)),)
            if streamed is not None
        )
        return tuple(sorted((*own, *held), key=_filing_time, reverse=True))

    def _readable(self, request: MachineRequest, target: Path) -> StreamedPermissionRequest | None:
        """``request`` in the shape every reader takes; None for one this build cannot read, which is said once."""
        try:
            return _streamed_request_of(request, target)
        except ValidationError as e:
            if request.request_id not in self._unreadable_request_ids:
                self._unreadable_request_ids.add(request.request_id)
                logger.warning(
                    "Left out permission request {}, which this build cannot read: {}", request.request_id, e
                )
            return None

    def get_pending(self, request_id: str) -> StreamedPermissionRequest | None:
        return next((request for request in self.list_pending() if request.request_id == request_id), None)

    def get_pending_with_holder(self, request_id: str) -> PendingRequestWithHolder | None:
        readings = self.held_requests.readings()
        request = next((req for req in self._list_pending_of(readings) if req.request_id == request_id), None)
        if request is None:
            return None
        return PendingRequestWithHolder(request=request, held=_held_request_in(readings, request_id))

    def is_resolved(self, request_id: str) -> bool:
        return self.own_queue.is_resolved(request_id) or any(
            verdict.request_id == request_id
            for reading in self.held_requests.readings().values()
            for verdict in reading.resolved
        )

    def record_response(self, event: RequestResponseEvent) -> None:
        self.own_queue.record_response(event)

    def responses(self) -> tuple[RequestResponseEvent, ...]:
        return (
            *self.own_queue.responses(),
            *(
                RequestResponseEvent(
                    timestamp=verdict.resolved_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    request_event_id=verdict.request_id,
                    status=str(verdict.verdict),
                    agent_id=verdict.agent_id,
                )
                for reading in self.held_requests.readings().values()
                for verdict in reading.resolved
            ),
        )

    def held_by_machine(self, request_id: str) -> HeldRequest | None:
        return _held_request_in(self.held_requests.readings(), request_id)

    def hosts_keeping_verdicts(self) -> dict[str, HostId]:
        return {
            verdict.request_id: host_id
            for host_id, reading in self.held_requests.readings().items()
            for verdict in reading.resolved
        }


def _held_request_in(readings: Mapping[HostId, MachineRequestsReading], request_id: str) -> HeldRequest | None:
    """The named pending request as its machine keeps it in ``readings``, or None when no machine keeps it."""
    return next(
        (
            HeldRequest(host_id=host_id, request=request)
            for host_id, reading in readings.items()
            for request in reading.pending
            if request.request_id == request_id
        ),
        None,
    )


def _filing_time(request: StreamedPermissionRequest) -> datetime:
    # A record from before the gateway stamped the filing time is older than any that carries one.
    if request.created_at is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return request.created_at.astimezone(timezone.utc)
