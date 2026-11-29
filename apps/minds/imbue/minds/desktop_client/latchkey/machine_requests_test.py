import json
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest
from pydantic import Field
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReader
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsUnreadableError
from imbue.minds.desktop_client.latchkey.machine_requests import follow_local_doorway_request_changes
from imbue.minds.desktop_client.latchkey.machine_requests import parse_machine_requests
from imbue.minds.desktop_client.latchkey.machine_requests import read_requests_from_local_doorway
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayAnswer
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import ReceivedDoorwayRequest
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_stand_in_desktop_latchkey
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import LocalDoorwayStandIn
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import running_local_doorway_stand_in
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.latchkey.testing import PinnedProviderMachineAccess
from imbue.minds.desktop_client.mock_machine_operator_test import build_machine_operator_over
from imbue.minds.desktop_client.testing import OneMachineBackendResolver
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.mock_outer_host_test import MACHINE_KEY


def _pending(request_id: str, agent_id: AgentId, devices: JsonValue = None) -> dict[str, JsonValue]:
    kind = "predefined" if devices is None else "accounts"
    payload: dict[str, JsonValue] = (
        {"scope": "slack-api", "permissions": ["slack-read-all"]} if devices is None else {}
    )
    return {
        "request_id": request_id,
        "agent_id": str(agent_id),
        "kind": kind,
        "payload": payload,
        "rationale": "To read the channel.",
        "created_at": "2026-11-28T00:54:44.270Z",
        "devices": devices,
    }


def _verdict(request_id: str, agent_id: AgentId) -> dict[str, JsonValue]:
    return {
        "request_id": request_id,
        "agent_id": str(agent_id),
        "kind": "predefined",
        "verdict": "DENIED",
        "resolved_at": "2026-11-28T01:10:00.000Z",
    }


def _requests_answer(
    pending: list[dict[str, JsonValue]], resolved: list[dict[str, JsonValue]] | None = None
) -> dict[str, JsonValue]:
    return {"pending": cast(JsonValue, pending), "resolved": cast(JsonValue, resolved or [])}


def _remote_reader(
    tmp_path: Path,
    machine: DoorwayMachine,
    agent_id: AgentId,
    host_id: HostId,
    changes: list[str],
    clock: Callable[[], float] = time.monotonic,
    failed_read_retry_seconds: float = 30.0,
    # A group that is running, for a reader that is started.
    concurrency_group: ConcurrencyGroup | None = None,
    # What the reader lists its workspaces and reads their hosts' states from, when not the operator's own resolver.
    backend_resolver: BackendResolverInterface | None = None,
) -> tuple[MachineRequestsReader, MachineHeldRequests, MachineOperator]:
    """A reader over one remote workspace whose machine keeps its own policy and requests."""
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    operator, operator_backend_resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    held_requests = MachineHeldRequests()
    reader = MachineRequestsReader(
        held_requests=held_requests,
        machine_operator=operator,
        backend_resolver=backend_resolver or operator_backend_resolver,
        local_owner_socket_path=None,
        on_change=lambda: changes.append("changed"),
        concurrency_group=concurrency_group or ConcurrencyGroup(name="machine-requests-test"),
        failed_read_retry_seconds=failed_read_retry_seconds,
        clock=clock,
    )
    return reader, held_requests, operator


@contextmanager
def _started(reader: MachineRequestsReader) -> Generator[None, None, None]:
    reader.start()
    try:
        yield
    finally:
        reader.stop()


def _local_reader(
    tmp_path: Path,
    owner_socket_path: Path,
    backend_resolver: BackendResolverInterface,
    on_change: Callable[[], None],
    concurrency_group: ConcurrencyGroup | None = None,
) -> tuple[MachineRequestsReader, MachineHeldRequests]:
    """A reader over workspaces whose agents run on this computer, behind a doorway on ``owner_socket_path``."""
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    held_requests = MachineHeldRequests()
    reader = MachineRequestsReader(
        held_requests=held_requests,
        machine_operator=build_machine_operator_over(latchkey, backend_resolver),
        backend_resolver=backend_resolver,
        local_owner_socket_path=owner_socket_path,
        on_change=on_change,
        concurrency_group=concurrency_group or ConcurrencyGroup(name="machine-requests-test"),
    )
    return reader, held_requests


def _is_signalled(reader: MachineRequestsReader, host_id: HostId) -> bool:
    with reader._condition:
        return host_id in reader._signalled_host_ids


def _is_due_again_once_its_read_ends(reader: MachineRequestsReader, host_id: HostId) -> bool:
    with reader._condition:
        return host_id in reader._is_next_read_owed_by_host_id


def _is_being_read(reader: MachineRequestsReader, host_id: HostId) -> bool:
    with reader._condition:
        return host_id in reader._host_ids_being_read


@contextmanager
def _started_local_reader_owing_no_read(
    tmp_path: Path,
    doorway: LocalDoorwayStandIn,
    agent_id: AgentId,
    host_id: HostId,
    changes: list[str],
    concurrency_group: ConcurrencyGroup,
) -> Generator[tuple[MachineRequestsReader, MachineHeldRequests], None, None]:
    """A started reader over one local workspace that owes its host no read, having told of two changes.

    A reader that starts reads its host in its first pass and for the stream's
    opening, in one pass or in two, whichever thread runs first. So the first
    pass is held where it tells of the host being served, until the stream has
    opened and carried one change. The pass that follows then takes everything
    the reader was told meanwhile, and what it tells of is a request the
    doorway kept by then. From there on the host is read only for what the
    stream says next.
    """
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
    )
    is_reader_let_past_its_first_change = threading.Event()

    def tell_of_change() -> None:
        changes.append("changed")
        is_reader_let_past_its_first_change.wait()

    reader, held_requests = _local_reader(
        tmp_path, doorway.owner_socket_path, resolver, tell_of_change, concurrency_group=concurrency_group
    )
    reader.start()
    try:
        doorway.wait_for_follower()
        wait_for(lambda: len(changes) == 1, timeout=10.0, error_message="The reader did not read the host it serves")
        doorway.requests_by_host_id[str(host_id)] = _requests_answer([_pending("req-while-starting", agent_id, "*")])
        doorway.announce_change(host_id)
        wait_for(
            lambda: _is_signalled(reader, host_id),
            timeout=10.0,
            error_message="The reader was not told of the change the stream carried",
        )
        is_reader_let_past_its_first_change.set()
        wait_for(
            lambda: len(changes) == 2,
            timeout=10.0,
            error_message="The reader did not read the host for the stream's opening and its first change",
        )
        yield reader, held_requests
    finally:
        is_reader_let_past_its_first_change.set()
        reader.stop()


def test_an_answer_of_the_requests_operation_is_read_with_what_it_does_not_know_left_out() -> None:
    agent_id = AgentId()
    body = _requests_answer([_pending("req-1", agent_id, devices="*")], [_verdict("req-0", agent_id)])
    cast(list, body["pending"])[0]["a_member_of_a_newer_doorway"] = True

    reading = parse_machine_requests(200, json.dumps(body).encode())

    assert [(request.request_id, request.kind, request.devices) for request in reading.pending] == [
        ("req-1", "accounts", "*")
    ]
    assert [(verdict.request_id, verdict.verdict) for verdict in reading.resolved] == [("req-0", RequestStatus.DENIED)]


@pytest.mark.parametrize(
    ("status_code", "body"),
    [(404, b'{"code": "NOT_FOUND"}'), (200, b"not json"), (200, b'{"pending": [{"request_id": 3}]}')],
)
def test_an_answer_that_is_not_the_operations_is_unreadable(status_code: int, body: bytes) -> None:
    with pytest.raises(MachineRequestsUnreadableError):
        parse_machine_requests(status_code, body)


@pytest.mark.parametrize(
    ("devices", "is_for_this_computer"),
    [(None, True), ("*", True), (["device-here"], True), (["device-elsewhere"], False), ([], False)],
)
def test_a_request_is_for_a_computer_it_names_for_every_computer_or_for_any_client(
    devices: JsonValue, is_for_this_computer: bool
) -> None:
    reading = parse_machine_requests(
        200, json.dumps(_requests_answer([_pending("req-1", AgentId(), devices)])).encode()
    )

    assert reading.pending[0].is_for_computer("device-here") is is_for_this_computer


def test_a_request_is_filed_elsewhere_as_its_agent_sent_it() -> None:
    agent_id = AgentId()
    reading = parse_machine_requests(200, json.dumps(_requests_answer([_pending("req-1", agent_id)])).encode())

    assert reading.pending[0].as_filed() == {
        "agent_id": str(agent_id),
        "rationale": "To read the channel.",
        "type": "predefined",
        "payload": {"scope": "slack-api", "permissions": ["slack-read-all"]},
    }


def test_a_host_is_held_from_when_it_is_served_and_keeps_its_last_reading() -> None:
    held_requests = MachineHeldRequests()
    host_id, other_host_id = HostId.generate(), HostId.generate()
    reading = parse_machine_requests(200, json.dumps(_requests_answer([_pending("req-1", AgentId())])).encode())

    is_changed_by_serving = held_requests.serve(frozenset({host_id}))
    is_changed_by_serving_again = held_requests.serve(frozenset({host_id}))
    is_changed_by_the_first_reading = held_requests.record(host_id, reading)
    is_changed_by_the_same_reading = held_requests.record(host_id, reading)
    is_changed_for_a_host_not_served = held_requests.record(other_host_id, reading)

    assert (is_changed_by_serving, is_changed_by_serving_again) == (True, False)
    assert (is_changed_by_the_first_reading, is_changed_by_the_same_reading) == (True, False)
    assert not is_changed_for_a_host_not_served
    assert held_requests.readings() == {host_id: reading}
    assert held_requests.serve(frozenset())
    assert held_requests.readings() == {}


def test_a_remote_machine_that_keeps_its_requests_is_read_through_its_doorway(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(
                status_code=200,
                body=_requests_answer([_pending("req-1", agent_id)], [_verdict("req-0", agent_id)]),
            ),
        }
    )
    changes: list[str] = []
    reader, held_requests, operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)

    reader.read_once(is_every_host=False)

    reading = held_requests.readings()[host_id]
    assert [request.request_id for request in reading.pending] == ["req-1"]
    assert [verdict.request_id for verdict in reading.resolved] == ["req-0"]
    assert changes == ["changed"]
    # The first meeting with the machine is also when this computer makes its policy for the host its own.
    assert [(request.method, request.path) for request in machine.received] == [
        ("GET", "doorway/v1/snapshot"),
        ("GET", "doorway/v1/requests"),
    ]
    assert has_taken_over_computer_policy(operator.access.latchkey.plugin_data_dir, host_id)


def test_a_machine_is_read_again_only_when_it_is_signalled_or_every_host_is_read(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=200, body=_requests_answer([])),
        }
    )
    changes: list[str] = []
    reader, held_requests, _operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)
    reader.read_once(is_every_host=False)
    read_count_after_the_first_pass = len(machine.received)

    reader.read_once(is_every_host=False)
    read_count_after_a_pass_with_nothing_new = len(machine.received)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
        status_code=200, body=_requests_answer([_pending("req-2", agent_id)])
    )
    reader.notice_change_on(host_id)
    reader.read_once(is_every_host=False)
    read_count_after_a_signal = len(machine.received)
    reader.read_once(is_every_host=True)

    assert read_count_after_a_pass_with_nothing_new == read_count_after_the_first_pass
    assert read_count_after_a_signal == read_count_after_the_first_pass + 1
    assert len(machine.received) == read_count_after_a_signal + 1
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-2"]
    # Being served, and then the request that appeared: a read that finds nothing new tells nobody.
    assert changes == ["changed", "changed"]


def test_every_machine_is_read_once_more_after_the_stream_opened(tmp_path: Path) -> None:
    """The stream keeps nothing for a follower that was not there, so what it said meanwhile is read."""
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=200, body=_requests_answer([])),
        }
    )
    changes: list[str] = []
    reader, held_requests, _operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)
    reader.read_once(is_every_host=False)
    read_count_after_the_first_pass = len(machine.received)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
        status_code=200, body=_requests_answer([_pending("req-3", agent_id)])
    )

    reader.notice_stream_opened()
    reader.read_once(is_every_host=False)
    read_count_after_the_stream_opened = len(machine.received)
    reader.read_once(is_every_host=False)

    assert read_count_after_the_stream_opened == read_count_after_the_first_pass + 1
    assert len(machine.received) == read_count_after_the_stream_opened
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-3"]


def test_a_machine_that_cannot_be_read_keeps_its_last_reading(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(
                status_code=200, body=_requests_answer([_pending("req-1", agent_id)])
            ),
        }
    )
    changes: list[str] = []
    reader, held_requests, _operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)
    reader.read_once(is_every_host=True)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"})

    reader.read_once(is_every_host=True)

    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-1"]
    assert changes == ["changed"]


def _requests_read_count(machine: DoorwayMachine) -> int:
    return len([request for request in machine.received if request.path == "doorway/v1/requests"])


def test_a_machine_whose_first_read_failed_is_read_again_once_the_retry_interval_has_passed(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"}),
        }
    )
    changes: list[str] = []
    seconds_now = [51_730.0]
    reader, held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, changes, clock=lambda: seconds_now[0]
    )
    reader.read_once(is_every_host=False)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
        status_code=200, body=_requests_answer([_pending("req-4", agent_id)])
    )

    seconds_now[0] += 29.0
    reader.read_once(is_every_host=False)
    read_count_before_the_interval_passed = _requests_read_count(machine)
    pending_before_the_interval_passed = held_requests.readings()[host_id].pending
    seconds_now[0] += 2.0
    reader.read_once(is_every_host=False)
    read_count_once_the_interval_passed = _requests_read_count(machine)
    reader.read_once(is_every_host=False)

    assert read_count_before_the_interval_passed == 1
    assert pending_before_the_interval_passed == ()
    assert read_count_once_the_interval_passed == 2
    assert _requests_read_count(machine) == 2
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-4"]


@pytest.mark.parametrize("is_asked_for_by_the_stream_opening", [False, True])
def test_a_read_a_machine_was_owed_that_failed_is_made_again_once_the_retry_interval_has_passed(
    tmp_path: Path, is_asked_for_by_the_stream_opening: bool
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=200, body=_requests_answer([])),
        }
    )
    changes: list[str] = []
    seconds_now = [73_940.0]
    reader, held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, changes, clock=lambda: seconds_now[0]
    )
    reader.read_once(is_every_host=False)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"})
    if is_asked_for_by_the_stream_opening:
        reader.notice_stream_opened()
    else:
        reader.notice_change_on(host_id)
    reader.read_once(is_every_host=False)
    read_count_after_the_read_that_failed = _requests_read_count(machine)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
        status_code=200, body=_requests_answer([_pending("req-5", agent_id)])
    )

    seconds_now[0] += 29.0
    reader.read_once(is_every_host=False)
    read_count_before_the_interval_passed = _requests_read_count(machine)
    seconds_now[0] += 2.0
    reader.read_once(is_every_host=False)
    read_count_once_the_interval_passed = _requests_read_count(machine)
    reader.read_once(is_every_host=False)

    assert read_count_after_the_read_that_failed == 2
    assert read_count_before_the_interval_passed == 2
    assert read_count_once_the_interval_passed == 3
    assert _requests_read_count(machine) == 3
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-5"]


def test_a_periodic_read_that_failed_waits_for_the_next_one(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=200, body=_requests_answer([])),
        }
    )
    seconds_now = [28_415.0]
    reader, _held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, [], clock=lambda: seconds_now[0]
    )
    reader.read_once(is_every_host=False)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"})
    reader.read_once(is_every_host=True)
    read_count_after_the_read_that_failed = _requests_read_count(machine)

    seconds_now[0] += 31.0
    reader.read_once(is_every_host=False)
    read_count_once_the_retry_interval_passed = _requests_read_count(machine)
    reader.read_once(is_every_host=True)

    assert read_count_after_the_read_that_failed == 2
    assert read_count_once_the_retry_interval_passed == 2
    assert _requests_read_count(machine) == 3


def _machine_keeping_one_request(agent_id: AgentId, request_id: str) -> DoorwayMachine:
    return DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(
                status_code=200, body=_requests_answer([_pending(request_id, agent_id)])
            ),
        }
    )


def _resolver_reporting_host_state(
    agent_id: AgentId, host_id: HostId, host_state: HostState | None
) -> OneMachineBackendResolver:
    resolver = OneMachineBackendResolver(url_by_agent_and_service={str(agent_id): {}}, host_id=host_id)
    resolver.set_host_state(host_state)
    return resolver


@pytest.mark.parametrize(
    "down_state", [HostState.STOPPED, HostState.PAUSED, HostState.CRASHED, HostState.STARTING, HostState.STOPPING]
)
def test_a_remote_machine_that_is_down_is_not_read_until_it_is_up_again(tmp_path: Path, down_state: HostState) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    resolver = _resolver_reporting_host_state(agent_id, host_id, down_state)
    seconds_now = [64_205.0]
    reader, held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, [], clock=lambda: seconds_now[0], backend_resolver=resolver
    )

    reader.read_once(is_every_host=True)
    reader.notice_change_on(host_id)
    reader.read_once(is_every_host=False)
    reader.notice_stream_opened()
    reader.read_once(is_every_host=False)
    seconds_now[0] += 601.0
    reader.read_once(is_every_host=True)
    received_while_down = list(machine.received)
    pending_while_down = held_requests.readings()[host_id].pending
    resolver.set_host_state(HostState.RUNNING)
    reader.read_once(is_every_host=False)
    reader.read_once(is_every_host=False)

    assert received_while_down == []
    assert pending_while_down == ()
    assert _requests_read_count(machine) == 1
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-1"]


@pytest.mark.parametrize("host_state", [None, HostState.RUNNING, HostState.UNKNOWN, HostState.UNAUTHENTICATED])
def test_a_remote_machine_that_is_not_known_to_be_down_is_read(tmp_path: Path, host_state: HostState | None) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    resolver = _resolver_reporting_host_state(agent_id, host_id, host_state)
    reader, held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, [], backend_resolver=resolver
    )

    reader.read_once(is_every_host=False)

    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-1"]


def test_a_remote_machine_that_goes_down_keeps_its_last_reading_and_is_read_once_it_is_up_again(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    resolver = _resolver_reporting_host_state(agent_id, host_id, HostState.RUNNING)
    changes: list[str] = []
    reader, held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, changes, backend_resolver=resolver
    )
    reader.read_once(is_every_host=False)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
        status_code=200, body=_requests_answer([_pending("req-2", agent_id)])
    )

    resolver.set_host_state(HostState.STOPPED)
    reader.notice_change_on(host_id)
    reader.read_once(is_every_host=False)
    reader.read_once(is_every_host=True)
    read_count_while_down = _requests_read_count(machine)
    pending_while_down = [request.request_id for request in held_requests.readings()[host_id].pending]
    changes_while_down = list(changes)
    resolver.set_host_state(HostState.RUNNING)
    reader.read_once(is_every_host=False)
    reader.read_once(is_every_host=False)

    assert read_count_while_down == 1
    assert pending_while_down == ["req-1"]
    assert changes_while_down == ["changed"]
    assert _requests_read_count(machine) == 2
    assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-2"]


def test_a_local_workspace_whose_host_is_stopped_is_still_read_from_this_computers_doorway(tmp_path: Path) -> None:
    """The doorway of this computer keeps its requests, and answers whether the workspace runs or not."""
    agent_id, host_id = AgentId(), HostId.generate()
    resolver = _resolver_reporting_host_state(agent_id, host_id, HostState.STOPPED)
    changes: list[str] = []
    with running_local_doorway_stand_in(
        tmp_path, ("snapshot", "requests"), {str(host_id): _requests_answer([_pending("req-1", agent_id, "*")])}
    ) as doorway:
        reader, held_requests = _local_reader(
            tmp_path, doorway.owner_socket_path, resolver, lambda: changes.append("changed")
        )

        reader.read_once(is_every_host=False)

        assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-1"]


def test_a_machine_whose_owed_read_keeps_failing_is_left_alone_for_longer_each_time(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"}),
        }
    )
    seconds_now = [39_170.0]
    reader, _held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, [], clock=lambda: seconds_now[0]
    )
    reader.read_once(is_every_host=False)

    read_counts_around_each_delay: list[tuple[int, int]] = []
    for delay_seconds in (30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0):
        seconds_now[0] += delay_seconds - 1.0
        reader.read_once(is_every_host=False)
        read_count_before_the_delay_passed = _requests_read_count(machine)
        seconds_now[0] += 2.0
        reader.read_once(is_every_host=False)
        read_counts_around_each_delay.append((read_count_before_the_delay_passed, _requests_read_count(machine)))

    assert read_counts_around_each_delay == [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7), (7, 8)]


def test_a_read_that_succeeds_has_the_next_failure_left_alone_for_the_first_delay_again(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    failure = DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"})
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None}),
            "doorway/v1/requests": failure,
        }
    )
    seconds_now = [82_660.0]
    reader, _held_requests, _operator = _remote_reader(
        tmp_path, machine, agent_id, host_id, [], clock=lambda: seconds_now[0]
    )
    reader.read_once(is_every_host=False)
    seconds_now[0] += 31.0
    reader.read_once(is_every_host=False)
    machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(status_code=200, body=_requests_answer([]))
    seconds_now[0] += 61.0
    reader.read_once(is_every_host=False)
    read_count_once_a_read_succeeded = _requests_read_count(machine)
    machine.answer_by_path["doorway/v1/requests"] = failure

    reader.notice_change_on(host_id)
    reader.read_once(is_every_host=False)
    seconds_now[0] += 29.0
    reader.read_once(is_every_host=False)
    read_count_before_the_first_delay_passed = _requests_read_count(machine)
    seconds_now[0] += 2.0
    reader.read_once(is_every_host=False)

    assert read_count_once_a_read_succeeded == 3
    assert read_count_before_the_first_delay_passed == 4
    assert _requests_read_count(machine) == 5


def _answer_reads_of_the_requests_in_turn(machine: DoorwayMachine, answers: Sequence[DoorwayAnswer]) -> None:
    """Have ``machine`` answer its reads of the requests with ``answers`` in turn, and each later one as the last."""

    def answer_this_read(request: ReceivedDoorwayRequest) -> None:
        if request.path == "doorway/v1/requests":
            answer_idx = min(_requests_read_count(machine), len(answers)) - 1
            machine.answer_by_path["doorway/v1/requests"] = answers[answer_idx]

    machine.on_request = answer_this_read


def test_the_reader_wakes_by_itself_to_make_a_read_it_owes_again(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={"doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None})}
    )
    _answer_reads_of_the_requests_in_turn(
        machine,
        [
            DoorwayAnswer(status_code=200, body=_requests_answer([])),
            DoorwayAnswer(status_code=500, body={"code": "INTERNAL_ERROR"}),
            DoorwayAnswer(status_code=200, body=_requests_answer([_pending("req-6", agent_id)])),
        ],
    )
    changes: list[str] = []
    with ConcurrencyGroup(name="machine-requests-retry-test") as concurrency_group:
        reader, held_requests, _operator = _remote_reader(
            tmp_path,
            machine,
            agent_id,
            host_id,
            changes,
            failed_read_retry_seconds=0.05,
            concurrency_group=concurrency_group,
        )
        with _started(reader):
            wait_for(lambda: len(changes) == 1, timeout=10.0, error_message="The reader did not serve its host")

            # The read this asks for fails, and nothing tells the reader of the host again.
            reader.notice_change_on(host_id)

            wait_for(
                lambda: len(changes) == 2,
                timeout=10.0,
                error_message="The reader did not make the read that failed again",
            )
            assert _requests_read_count(machine) == 3
            assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-6"]


def test_a_remote_machine_that_takes_whole_policies_is_not_read(tmp_path: Path) -> None:
    """Its requests are in this computer's own gateway's queue."""
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(answer_by_path={})
    changes: list[str] = []
    reader, held_requests, operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)
    record_operations_named_by_machine(
        operator.access.latchkey.plugin_data_dir, host_id, frozenset({"snapshot", "policy.grant"})
    )

    reader.read_once(is_every_host=True)

    assert held_requests.readings() == {}
    assert machine.received == []
    assert changes == []


def test_the_requests_of_a_local_workspace_are_read_from_this_computers_doorway(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
    )
    changes: list[str] = []
    with running_local_doorway_stand_in(
        tmp_path, ("snapshot", "requests"), {str(host_id): _requests_answer([_pending("req-1", agent_id, "*")])}
    ) as doorway:
        reader, held_requests = _local_reader(
            tmp_path, doorway.owner_socket_path, resolver, lambda: changes.append("changed")
        )

        reader.read_once(is_every_host=True)

        assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-1"]
        assert changes == ["changed"]
        assert [(request.path, request.doorway_host) for request in doorway.received] == [
            ("/doorway/v1/status", None),
            ("/doorway/v1/requests", str(host_id)),
        ]


def test_a_remote_machine_first_read_from_this_computers_doorway_is_read_once_its_key_is_recorded(
    tmp_path: Path,
) -> None:
    """A new remote workspace's host has no machine on record here for its first seconds, and reads as a local one."""
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    data_dir = latchkey.plugin_data_dir
    operator, resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    held_requests = MachineHeldRequests()
    with running_local_doorway_stand_in(tmp_path, ("requests",), {str(host_id): _requests_answer([])}) as doorway:
        reader = MachineRequestsReader(
            held_requests=held_requests,
            machine_operator=operator,
            backend_resolver=resolver,
            local_owner_socket_path=doorway.owner_socket_path,
            on_change=lambda: None,
            concurrency_group=ConcurrencyGroup(name="machine-requests-test"),
        )
        reader.read_once(is_every_host=False)
        assert host_id in held_requests.readings()
        assert machine.received == []

        store_machine_encryption_key(data_dir, host_id, SecretStr(MACHINE_KEY))
        materialize_machine_store(latchkey.latchkey_directory, data_dir, host_id)
        record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)
        reader.read_once(is_every_host=False)

        assert _pending_request_ids(held_requests, host_id) == ["req-1"]
        assert has_taken_over_computer_policy(data_dir, host_id)


def test_a_local_workspace_is_not_served_this_way_by_a_doorway_that_lists_no_requests(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
    )
    changes: list[str] = []
    with running_local_doorway_stand_in(tmp_path, ("snapshot", "policy.grant"), {}) as doorway:
        reader, held_requests = _local_reader(
            tmp_path, doorway.owner_socket_path, resolver, lambda: changes.append("changed")
        )

        reader.read_once(is_every_host=True)
        reader.read_once(is_every_host=False)

        assert held_requests.readings() == {}
        assert changes == []
        # Asked once: a pass that reads only what is new does not ask the doorway again so soon.
        assert [request.path for request in doorway.received] == ["/doorway/v1/status"]


def test_reading_a_host_this_computers_doorway_keeps_nothing_for_is_unreadable(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path, ("requests",), {}) as doorway:
        with pytest.raises(MachineRequestsUnreadableError, match="HTTP 409"):
            read_requests_from_local_doorway(doorway.owner_socket_path, HostId.generate())


def test_reading_from_a_doorway_that_is_not_there_is_unreadable(tmp_path: Path) -> None:
    with pytest.raises(MachineRequestsUnreadableError, match="could not be asked"):
        read_requests_from_local_doorway(tmp_path / "no-doorway.sock", HostId.generate())


def test_following_a_doorway_that_is_not_there_is_unreadable(tmp_path: Path) -> None:
    with pytest.raises(MachineRequestsUnreadableError, match="broke"):
        next(follow_local_doorway_request_changes(tmp_path / "no-doorway.sock"))


def test_the_stream_says_when_it_is_open_and_names_the_host_of_each_change(tmp_path: Path) -> None:
    host_id = HostId.generate()
    with running_local_doorway_stand_in(tmp_path, ("requests",), {}) as doorway:
        stream = follow_local_doorway_request_changes(doorway.owner_socket_path)

        said_once_open = next(stream)
        doorway.wait_for_follower()
        doorway.send_quiet_line()
        doorway.announce_change(host_id)
        said_afterwards = [next(stream), next(stream)]
        doorway.drop_followers()

        assert said_once_open is None
        assert said_afterwards == [None, host_id]
        with pytest.raises(MachineRequestsUnreadableError, match="ended its stream"):
            next(stream)


def test_a_change_the_doorway_reports_has_the_named_host_read_again(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    changes: list[str] = []
    with (
        ConcurrencyGroup(name="machine-requests-follow-test") as concurrency_group,
        running_local_doorway_stand_in(tmp_path, ("requests",), {str(host_id): _requests_answer([])}) as doorway,
        _started_local_reader_owing_no_read(tmp_path, doorway, agent_id, host_id, changes, concurrency_group) as (
            _reader,
            held_requests,
        ),
    ):
        doorway.requests_by_host_id[str(host_id)] = _requests_answer([_pending("req-9", agent_id, "*")])

        doorway.announce_change(host_id)

        wait_for(
            lambda: len(changes) == 3,
            timeout=10.0,
            error_message="The reader did not read the host the doorway said had changed",
        )
        assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-9"]


def test_what_changed_while_nothing_followed_is_read_once_the_stream_is_followed_again(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    changes: list[str] = []
    with (
        ConcurrencyGroup(name="machine-requests-refollow-test") as concurrency_group,
        running_local_doorway_stand_in(tmp_path, ("requests",), {str(host_id): _requests_answer([])}) as doorway,
        _started_local_reader_owing_no_read(tmp_path, doorway, agent_id, host_id, changes, concurrency_group) as (
            _reader,
            held_requests,
        ),
    ):
        # A change no follower is told of: the stream ends before its line could be written.
        doorway.requests_by_host_id[str(host_id)] = _requests_answer([_pending("req-7", agent_id, "*")])

        doorway.drop_followers()

        wait_for(
            lambda: len(changes) == 3,
            timeout=10.0,
            error_message="The reader did not read the host again once it followed the stream again",
        )
        assert [request.request_id for request in held_requests.readings()[host_id].pending] == ["req-7"]


class _HostPerAgentResolver(StaticBackendResolver):
    """A static resolver that places each agent it knows on a host of its own, and knows the agents a test gives it."""

    host_id_by_agent_id: dict[AgentId, HostId] = Field(description="The host of each known agent")

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return tuple(self.host_id_by_agent_id)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        host_id = self.host_id_by_agent_id.get(agent_id)
        return None if host_id is None else AgentDisplayInfo(agent_name=str(agent_id), host_id=str(host_id))


class _MachinePerHostProvider(MutableModel):
    """A provider whose every host has an outer machine of its own."""

    machine_by_host_id: dict[HostId, DoorwayMachine] = Field(description="The outer machine of each host")

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        yield cast(OuterHostInterface, self.machine_by_host_id[host_id])


def _reader_over_machines(
    tmp_path: Path,
    # The machine of each remote workspace, which keeps its own policy and requests.
    machine_by_agent_id: Mapping[AgentId, DoorwayMachine],
    # The workspaces whose agents run on this computer.
    local_agent_ids: Sequence[AgentId],
    local_owner_socket_path: Path | None,
    held_requests: MachineHeldRequests,
    on_change: Callable[[], None],
    concurrency_group: ConcurrencyGroup,
) -> tuple[MachineRequestsReader, _HostPerAgentResolver]:
    """A reader over several workspaces, each on a host of its own; and the resolver that places them."""
    resolver = _HostPerAgentResolver(
        url_by_agent_and_service={},
        host_id_by_agent_id={agent_id: HostId.generate() for agent_id in (*machine_by_agent_id, *local_agent_ids)},
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    for agent_id in machine_by_agent_id:
        host_id = resolver.host_id_by_agent_id[agent_id]
        store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr(MACHINE_KEY))
        materialize_machine_store(latchkey.latchkey_directory, latchkey.plugin_data_dir, host_id)
        record_operations_named_by_machine(
            latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
        )
    provider = _MachinePerHostProvider(
        machine_by_host_id={
            resolver.host_id_by_agent_id[agent_id]: machine for agent_id, machine in machine_by_agent_id.items()
        }
    )
    operator = MachineOperator(
        access=PinnedProviderMachineAccess(
            latchkey=latchkey,
            device_id=device_id_for_test("stand-in-desktop"),
            concurrency_group=ConcurrencyGroup(name="stand-in-desktop"),
            backend_resolver=resolver,
            pinned_provider=cast(ProviderInstanceInterface, provider),
        )
    )
    reader = MachineRequestsReader(
        held_requests=held_requests,
        machine_operator=operator,
        backend_resolver=resolver,
        local_owner_socket_path=local_owner_socket_path,
        on_change=on_change,
        concurrency_group=concurrency_group,
    )
    return reader, resolver


@contextmanager
def _holding_reads_of_the_requests(
    machine: DoorwayMachine,
) -> Generator[tuple[threading.Event, threading.Event], None, None]:
    """Have ``machine`` hold every read of its requests until it is let through, which the end of the block does too.

    Yields the event that is set once a read is held, and the event that lets reads through.
    """
    is_read_held = threading.Event()
    is_let_through = threading.Event()

    def hold_read(request: ReceivedDoorwayRequest) -> None:
        if request.path == "doorway/v1/requests":
            is_read_held.set()
            is_let_through.wait()

    machine.on_request = hold_read
    try:
        yield is_read_held, is_let_through
    finally:
        is_let_through.set()


def _pending_request_ids(held_requests: MachineHeldRequests, host_id: HostId) -> list[str]:
    reading = held_requests.readings().get(host_id)
    return [] if reading is None else [request.request_id for request in reading.pending]


def test_a_remote_machine_that_does_not_answer_holds_back_no_read_of_another_remote_machine(tmp_path: Path) -> None:
    slow_agent_id, quick_agent_id = AgentId(), AgentId()
    slow_machine = _machine_keeping_one_request(slow_agent_id, "req-slow")
    quick_machine = _machine_keeping_one_request(quick_agent_id, "req-quick-1")
    held_requests = MachineHeldRequests()
    # What the windows could list each time they were told of a change.
    told: list[dict[HostId, list[str]]] = []
    with (
        ConcurrencyGroup(name="machine-requests-two-machines-test") as concurrency_group,
        _holding_reads_of_the_requests(slow_machine) as (is_slow_read_held, is_slow_read_let_through),
    ):
        reader, resolver = _reader_over_machines(
            tmp_path,
            {slow_agent_id: slow_machine, quick_agent_id: quick_machine},
            (),
            None,
            held_requests,
            lambda: told.append(
                {host_id: _pending_request_ids(held_requests, host_id) for host_id in held_requests.readings()}
            ),
            concurrency_group,
        )
        slow_host_id = resolver.host_id_by_agent_id[slow_agent_id]
        quick_host_id = resolver.host_id_by_agent_id[quick_agent_id]
        with _started(reader):
            assert is_slow_read_held.wait(timeout=10.0)
            wait_for(
                lambda: any(listed.get(quick_host_id) == ["req-quick-1"] for listed in told),
                timeout=10.0,
                error_message="The windows were not told of the first read of the machine that answers",
            )
            quick_machine.answer_by_path["doorway/v1/requests"] = DoorwayAnswer(
                status_code=200, body=_requests_answer([_pending("req-quick-2", quick_agent_id)])
            )

            reader.notice_change_on(quick_host_id)

            wait_for(
                lambda: any(listed.get(quick_host_id) == ["req-quick-2"] for listed in told),
                timeout=10.0,
                error_message="The read of one machine waited for the read of another to end",
            )
            assert not is_slow_read_let_through.is_set()
            assert _requests_read_count(slow_machine) == 1
            assert _requests_read_count(quick_machine) == 2
            assert all(listed.get(slow_host_id) == [] for listed in told)

            is_slow_read_let_through.set()
            wait_for(
                lambda: any(listed.get(slow_host_id) == ["req-slow"] for listed in told),
                timeout=10.0,
                error_message="The windows were not told of the read that was held",
            )


def test_a_remote_machine_that_does_not_answer_holds_back_no_read_of_a_local_workspace(tmp_path: Path) -> None:
    slow_agent_id, local_agent_id = AgentId(), AgentId()
    slow_machine = _machine_keeping_one_request(slow_agent_id, "req-slow")
    held_requests = MachineHeldRequests()
    told: list[dict[HostId, list[str]]] = []
    with (
        ConcurrencyGroup(name="machine-requests-machine-and-local-test") as concurrency_group,
        running_local_doorway_stand_in(tmp_path / "doorway", ("requests",), {}) as doorway,
        _holding_reads_of_the_requests(slow_machine) as (is_slow_read_held, is_slow_read_let_through),
    ):
        reader, resolver = _reader_over_machines(
            tmp_path,
            {slow_agent_id: slow_machine},
            (local_agent_id,),
            doorway.owner_socket_path,
            held_requests,
            lambda: told.append(
                {host_id: _pending_request_ids(held_requests, host_id) for host_id in held_requests.readings()}
            ),
            concurrency_group,
        )
        slow_host_id = resolver.host_id_by_agent_id[slow_agent_id]
        local_host_id = resolver.host_id_by_agent_id[local_agent_id]
        doorway.requests_by_host_id[str(local_host_id)] = _requests_answer(
            [_pending("req-local-1", local_agent_id, "*")]
        )
        with _started(reader):
            assert is_slow_read_held.wait(timeout=10.0)
            wait_for(
                lambda: any(listed.get(local_host_id) == ["req-local-1"] for listed in told),
                timeout=10.0,
                error_message="The windows were not told of the first read of the local workspace",
            )
            doorway.requests_by_host_id[str(local_host_id)] = _requests_answer(
                [_pending("req-local-2", local_agent_id, "*")]
            )

            reader.notice_change_on(local_host_id)

            wait_for(
                lambda: any(listed.get(local_host_id) == ["req-local-2"] for listed in told),
                timeout=10.0,
                error_message="The read of a local workspace waited for the read of a remote machine to end",
            )
            assert not is_slow_read_let_through.is_set()
            assert _requests_read_count(slow_machine) == 1
            assert all(listed.get(slow_host_id) == [] for listed in told)


def test_a_machine_said_to_have_changed_twice_while_it_is_read_is_read_once_more(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    changes: list[str] = []
    with (
        ConcurrencyGroup(name="machine-requests-read-again-test") as concurrency_group,
        _holding_reads_of_the_requests(machine) as (is_read_held, is_read_let_through),
    ):
        reader, held_requests, _operator = _remote_reader(
            tmp_path, machine, agent_id, host_id, changes, concurrency_group=concurrency_group
        )
        with _started(reader):
            assert is_read_held.wait(timeout=10.0)
            reader.notice_change_on(host_id)
            wait_for(
                lambda: _is_due_again_once_its_read_ends(reader, host_id),
                timeout=10.0,
                error_message="The reader did not take the first change while the machine was being read",
            )
            reader.notice_change_on(host_id)
            wait_for(
                lambda: not _is_signalled(reader, host_id),
                timeout=10.0,
                error_message="The reader did not take the second change while the machine was being read",
            )

            is_read_let_through.set()

            # The windows are told once, when the thread that reads the machine has no read of it left to make.
            wait_for(lambda: len(changes) == 2, timeout=10.0, error_message="The machine's reads did not end")
            assert _requests_read_count(machine) == 2
            assert _pending_request_ids(held_requests, host_id) == ["req-1"]


def test_stopping_while_a_machine_is_read_starts_no_other_read(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    with ConcurrencyGroup(name="machine-requests-stop-test") as concurrency_group:
        reader, _held_requests, _operator = _remote_reader(
            tmp_path, machine, agent_id, host_id, [], concurrency_group=concurrency_group
        )
        with _holding_reads_of_the_requests(machine) as (is_read_held, _is_read_let_through), _started(reader):
            assert is_read_held.wait(timeout=10.0)
            reader.notice_change_on(host_id)
            wait_for(
                lambda: _is_due_again_once_its_read_ends(reader, host_id),
                timeout=10.0,
                error_message="The reader did not take the change while the machine was being read",
            )

            reader.stop()

    # The group has waited for the read that was held, which was let through once the reader was stopped.
    assert _requests_read_count(machine) == 1
    assert not _is_being_read(reader, host_id)


def test_a_read_that_ends_after_its_host_is_no_longer_served_is_not_kept(tmp_path: Path) -> None:
    agent_id = AgentId()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    held_requests = MachineHeldRequests()
    changes: list[str] = []
    with (
        ConcurrencyGroup(name="machine-requests-unserved-test") as concurrency_group,
        _holding_reads_of_the_requests(machine) as (is_read_held, is_read_let_through),
    ):
        reader, resolver = _reader_over_machines(
            tmp_path,
            {agent_id: machine},
            (),
            None,
            held_requests,
            lambda: changes.append("changed"),
            concurrency_group,
        )
        host_id = resolver.host_id_by_agent_id[agent_id]
        with _started(reader):
            assert is_read_held.wait(timeout=10.0)
            resolver.host_id_by_agent_id = {}
            reader.notice_topology_change()
            wait_for(lambda: held_requests.readings() == {}, timeout=10.0, error_message="The host stayed served")

            is_read_let_through.set()
            wait_for(lambda: not _is_being_read(reader, host_id), timeout=10.0, error_message="The read did not end")
            readings_once_the_read_ended = held_requests.readings()
            resolver.host_id_by_agent_id = {agent_id: host_id}
            reader.notice_topology_change()

            wait_for(
                lambda: _pending_request_ids(held_requests, host_id) == ["req-1"],
                timeout=10.0,
                error_message="The host was not read once it was served again",
            )
            assert readings_once_the_read_ended == {}
            assert _requests_read_count(machine) == 2


class _UnexpectedReadFailure(Exception):
    """A failure of a read that the reader knows no reason for, and so does not catch."""


def test_a_read_that_raises_what_the_reader_does_not_catch_leaves_its_host_readable(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = _machine_keeping_one_request(agent_id, "req-1")
    is_first_read = [True]

    def fail_the_first_read(received: ReceivedDoorwayRequest) -> None:
        if received.path == "doorway/v1/requests" and is_first_read[0]:
            is_first_read[0] = False
            raise _UnexpectedReadFailure("the read broke in a way nothing expects")

    machine.on_request = fail_the_first_read
    changes: list[str] = []
    reader, held_requests, _operator = _remote_reader(tmp_path, machine, agent_id, host_id, changes)

    with pytest.raises(_UnexpectedReadFailure):
        reader.read_once(is_every_host=False)
    assert not _is_being_read(reader, host_id)
    reader.read_once(is_every_host=True)

    assert _pending_request_ids(held_requests, host_id) == ["req-1"]
