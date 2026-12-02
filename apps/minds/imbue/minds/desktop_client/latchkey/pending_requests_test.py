"""Tests for the pending-requests views: the gateway's own queue, and the one that adds what machines keep."""

import json
from pathlib import Path

import httpx2

from imbue.minds.desktop_client.latchkey.gateway_client import AccountsRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReading
from imbue.minds.desktop_client.latchkey.machine_requests import MachineVerdict
from imbue.minds.desktop_client.latchkey.pending_requests import GatewayPendingRequests
from imbue.minds.desktop_client.latchkey.pending_requests import MachineAwarePendingRequests
from imbue.minds.desktop_client.latchkey.pending_requests import host_of_policy_path
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.latchkey.response_events import append_response_event
from imbue.minds.desktop_client.latchkey.response_events import create_request_response_event
from imbue.minds.desktop_client.latchkey.testing import MACHINE_REQUEST_FILED_AT
from imbue.minds.desktop_client.latchkey.testing import build_machine_request
from imbue.minds.desktop_client.latchkey.testing import link_permissions_handle_to_host
from imbue.minds.desktop_client.latchkey.testing import machine_requests_held_for
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.store import permissions_path_for_host


def _streamed_record(request_id: str, agent_id: str = "agent-abc") -> dict[str, object]:
    return {
        "request_id": request_id,
        "agent_id": agent_id,
        "rationale": "why",
        "request_type": "predefined",
        "payload": {"scope": "slack-api", "permissions": ["slack-read-all"]},
        "target": "/tmp/permissions.json",
        "effect": {"rules": [{"slack-api": ["slack-read-all"]}]},
    }


def _gateway_with(records: list[dict[str, object]], outage: list[bool] | None = None) -> LatchkeyGatewayClient:
    """A stub gateway serving ``records``; flip ``outage[0]`` to make it 502."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        if outage is not None and outage[0]:
            return httpx2.Response(502, content=b"gateway down")
        payload = b"".join(json.dumps(r).encode() + b"\n" for r in records)
        return httpx2.Response(200, content=payload, headers={"Content-Type": "application/x-ndjson"})

    return LatchkeyGatewayClient.from_credentials(
        transport=httpx2.MockTransport(_handler),
        base_url="http://gateway.invalid:1989",
        password="p",
        admin_jwt="jwt",
    )


def test_list_pending_reads_the_gateway_newest_first_and_hides_answered(tmp_path: Path) -> None:
    """One gateway read; recorded verdicts never resurface as pending.

    The gateway keeps listing a request whose deny-time DELETE failed, so the
    verdict index -- not the gateway -- decides what still counts as pending.
    """
    view = GatewayPendingRequests.load(
        gateway_client=_gateway_with([_streamed_record("r-old"), _streamed_record("r-new")]),
        data_dir=tmp_path,
    )

    assert [req.request_id for req in view.list_pending()] == ["r-new", "r-old"]

    view.record_response(
        create_request_response_event(request_event_id="r-old", status=RequestStatus.DENIED, agent_id="agent-abc")
    )
    assert [req.request_id for req in view.list_pending()] == ["r-new"]
    assert view.is_resolved("r-old") is True
    assert view.get_pending("r-old") is None
    assert view.get_pending("r-new") is not None


def test_list_pending_falls_back_to_the_last_good_read_when_the_gateway_errors(tmp_path: Path) -> None:
    """A gateway restart degrades to briefly-stale pending state, not an empty panel."""
    outage = [False]
    view = GatewayPendingRequests.load(
        gateway_client=_gateway_with([_streamed_record("r-1")], outage=outage), data_dir=tmp_path
    )
    assert [req.request_id for req in view.list_pending()] == ["r-1"]

    outage[0] = True
    assert [req.request_id for req in view.list_pending()] == ["r-1"]

    # A verdict recorded during the outage still filters the stale fallback.
    view.record_response(
        create_request_response_event(request_event_id="r-1", status=RequestStatus.GRANTED, agent_id="agent-abc")
    )
    assert view.list_pending() == ()


def test_load_seeds_the_verdict_index_from_the_response_log(tmp_path: Path) -> None:
    """Verdicts recorded by earlier runs count from the first read after a restart."""
    append_response_event(
        tmp_path,
        create_request_response_event(request_event_id="r-done", status=RequestStatus.GRANTED, agent_id="agent-abc"),
    )
    view = GatewayPendingRequests.load(
        gateway_client=_gateway_with([_streamed_record("r-done"), _streamed_record("r-live")]),
        data_dir=tmp_path,
    )

    assert [req.request_id for req in view.list_pending()] == ["r-live"]
    assert view.is_resolved("r-done") is True
    assert [event.request_event_id for event in view.responses()] == ["r-done"]


_DEVICE_ID = "device-41c7e0"
_AGENT_ID = "agent-0123456789abcdef0123456789abcdef"


def _machine_aware_view(
    tmp_path: Path, gateway_records: list[dict[str, object]], held_requests: MachineHeldRequests
) -> MachineAwarePendingRequests:
    return MachineAwarePendingRequests(
        own_queue=GatewayPendingRequests.load(
            gateway_client=_gateway_with(gateway_records), data_dir=tmp_path / "data"
        ),
        held_requests=held_requests,
        plugin_data_dir=tmp_path / "plugin",
        device_id=_DEVICE_ID,
    )


def test_the_requests_a_machine_keeps_are_listed_beside_the_gateways_own(tmp_path: Path) -> None:
    host_id = HostId.generate()
    third_party = build_machine_request(_AGENT_ID, "predefined", {"scope": "slack-api"}, devices=None)
    for_every_computer = build_machine_request(_AGENT_ID, "accounts", {}, devices="*")
    for_this_computer = build_machine_request(_AGENT_ID, "accounts", {}, devices=(_DEVICE_ID,))
    for_another_computer = build_machine_request(_AGENT_ID, "accounts", {}, devices=("device-elsewhere",))
    view = _machine_aware_view(
        tmp_path,
        [_streamed_record("r-own")],
        machine_requests_held_for(
            host_id, pending=(third_party, for_every_computer, for_this_computer, for_another_computer)
        ),
    )

    listed = view.list_pending()

    assert {request.request_id for request in listed} == {
        "r-own",
        third_party.request_id,
        for_every_computer.request_id,
        for_this_computer.request_id,
    }
    held = next(request for request in listed if request.request_id == for_this_computer.request_id)
    assert isinstance(held.payload, AccountsRequestPayload)
    assert held.created_at == MACHINE_REQUEST_FILED_AT
    # A grant of it is written into the policy this computer keeps of its own for the machine's host.
    assert held.target == str(permissions_path_for_host(tmp_path / "plugin", host_id))
    assert view.get_pending(for_another_computer.request_id) is None


def test_the_gateways_record_of_a_request_a_machine_keeps_is_not_listed_a_second_time(tmp_path: Path) -> None:
    """A record from before the machine kept its own requests names the same policy file."""
    host_id = HostId.generate()
    kept_by_machine = build_machine_request(_AGENT_ID, "predefined", {"scope": "slack-api"}, devices=None)
    left_in_the_gateway = {
        **_streamed_record(kept_by_machine.request_id),
        "target": str(permissions_path_for_host(tmp_path / "plugin", host_id)),
    }
    another_hosts = {
        **_streamed_record("r-other-host"),
        "target": str(permissions_path_for_host(tmp_path / "plugin", HostId.generate())),
    }
    view = _machine_aware_view(
        tmp_path, [left_in_the_gateway, another_hosts], machine_requests_held_for(host_id, pending=(kept_by_machine,))
    )

    assert sorted(request.request_id for request in view.list_pending()) == sorted(
        [kept_by_machine.request_id, "r-other-host"]
    )


def test_a_request_a_machine_keeps_is_told_apart_from_one_the_gateway_keeps(tmp_path: Path) -> None:
    host_id = HostId.generate()
    kept_by_machine = build_machine_request(_AGENT_ID, "accounts", {}, devices="*")
    view = _machine_aware_view(
        tmp_path, [_streamed_record("r-own")], machine_requests_held_for(host_id, pending=(kept_by_machine,))
    )

    held = view.held_by_machine(kept_by_machine.request_id)

    assert held is not None and (held.host_id, held.request) == (host_id, kept_by_machine)
    assert view.held_by_machine("r-own") is None
    assert view.own_queue.held_by_machine("r-own") is None


class _HeldRequestsAnsweredElsewhereAfterOneRead(MachineHeldRequests):
    """What a machine keeps, as a reader that runs beside a route leaves it: read once, then with nothing pending."""

    def readings(self) -> dict[HostId, MachineRequestsReading]:
        read = super().readings()
        for host_id in read:
            self.record(host_id, MachineRequestsReading())
        return read


def test_a_request_and_who_keeps_it_are_read_together(tmp_path: Path) -> None:
    """Asked for one after the other, the request is found and its machine, read again in between, is not."""
    host_id = HostId.generate()
    kept_by_machine = build_machine_request(_AGENT_ID, "accounts", {}, devices="*")
    held_requests = _HeldRequestsAnsweredElsewhereAfterOneRead()
    held_requests.serve(frozenset({host_id}))
    held_requests.record(host_id, MachineRequestsReading(pending=(kept_by_machine,)))
    view = _machine_aware_view(tmp_path, [], held_requests)

    found = view.get_pending_with_holder(kept_by_machine.request_id)

    assert found is not None
    assert found.request.request_id == kept_by_machine.request_id
    assert found.held is not None and (found.held.host_id, found.held.request) == (host_id, kept_by_machine)
    assert view.get_pending_with_holder(kept_by_machine.request_id) is None


def test_a_request_the_gateway_keeps_has_no_machine_that_keeps_it(tmp_path: Path) -> None:
    view = _machine_aware_view(tmp_path, [_streamed_record("r-own")], MachineHeldRequests())

    found = view.get_pending_with_holder("r-own")

    assert found is not None and found.held is None
    assert view.own_queue.get_pending_with_holder("r-own") == found
    assert view.get_pending_with_holder("r-unknown") is None


def test_a_handle_linked_to_a_hosts_policy_names_that_host_and_no_other_path_names_one(tmp_path: Path) -> None:
    plugin_data_dir = tmp_path / "plugin"
    host_id, other_host_id = HostId.generate(), HostId.generate()
    handle = link_permissions_handle_to_host(plugin_data_dir, host_id)
    link_permissions_handle_to_host(plugin_data_dir, other_host_id)
    policy_path = permissions_path_for_host(plugin_data_dir, host_id)
    never_linked = handle.with_name("never-linked.json")
    never_linked.write_text("{}")

    assert handle.is_symlink()
    assert host_of_policy_path(plugin_data_dir, handle) == host_id
    assert host_of_policy_path(plugin_data_dir, policy_path) == host_id
    assert host_of_policy_path(plugin_data_dir, never_linked) is None
    assert host_of_policy_path(plugin_data_dir, policy_path.with_name("other.json")) is None
    assert host_of_policy_path(tmp_path / "another-plugin", handle) is None
    assert host_of_policy_path(plugin_data_dir, Path("/tmp/permissions.json")) is None


def test_a_verdict_a_machine_keeps_counts_as_recorded_beside_this_computers_own(tmp_path: Path) -> None:
    host_id = HostId.generate()
    verdict = MachineVerdict(
        request_id="r-on-machine",
        agent_id=_AGENT_ID,
        kind="predefined",
        verdict=RequestStatus.GRANTED,
        resolved_at=MACHINE_REQUEST_FILED_AT,
    )
    view = _machine_aware_view(tmp_path, [], machine_requests_held_for(host_id, resolved=(verdict,)))
    view.record_response(
        create_request_response_event(request_event_id="r-here", status=RequestStatus.DENIED, agent_id=_AGENT_ID)
    )

    assert view.is_resolved("r-on-machine") and view.is_resolved("r-here")
    assert not view.is_resolved("r-nowhere")
    assert [(event.request_event_id, event.status, event.agent_id) for event in view.responses()] == [
        ("r-here", "DENIED", _AGENT_ID),
        ("r-on-machine", "GRANTED", _AGENT_ID),
    ]
    assert view.hosts_keeping_verdicts() == {"r-on-machine": host_id}
    assert view.own_queue.hosts_keeping_verdicts() == {}


def test_a_request_this_build_cannot_read_is_warned_about_once_however_often_it_is_listed(tmp_path: Path) -> None:
    """The pending requests are listed on every pass that tells the windows of them."""
    host_id = HostId.generate()
    without_its_scope = build_machine_request(_AGENT_ID, "predefined", {}, devices=None)
    view = _machine_aware_view(tmp_path, [], machine_requests_held_for(host_id, pending=(without_its_scope,)))

    with capture_loguru(level="WARNING") as log_output:
        first_listing = view.list_pending()
        second_listing = view.list_pending()

    assert (first_listing, second_listing) == ((), ())
    assert log_output.getvalue().count(f"Left out permission request {without_its_scope.request_id}") == 1


def test_a_request_whose_payload_this_build_cannot_read_is_left_out(tmp_path: Path) -> None:
    host_id = HostId.generate()
    readable = build_machine_request(_AGENT_ID, "predefined", {"scope": "slack-api"}, devices=None)
    without_its_scope = build_machine_request(_AGENT_ID, "predefined", {}, devices=None)
    view = _machine_aware_view(tmp_path, [], machine_requests_held_for(host_id, pending=(readable, without_its_scope)))

    assert [request.request_id for request in view.list_pending()] == [readable.request_id]
