import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn
from socketserver import UnixStreamServer
from typing import cast

import pytest
from flask.testing import FlaskClient
from pydantic import ConfigDict
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.conftest import SHARED_TEST_WORKSPACE_ID
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_store_listing_the_shared_test_workspace
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorwayAddresses
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReader
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.latchkey.testing import build_local_doorway_for_test
from imbue.minds.desktop_client.latchkey.testing import local_doorway_latchkey_directory_for_test
from imbue.minds.desktop_client.latchkey.testing import machine_access_over_one_remote_workspace
from imbue.minds.desktop_client.shared_with_me_gate import NOT_OWNED_ERROR_CODE
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import OneMachineProvider
from imbue.minds.desktop_client.testing import PASSTHROUGH_REQUEST_HEADERS
from imbue.minds.desktop_client.testing import assert_passthrough_own_answer
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import passthrough_answer_json
from imbue.minds.desktop_client.ui_api_passthrough import DOORWAY_HOST_HEADER
from imbue.minds.desktop_client.ui_api_passthrough import PASSTHROUGH_UPSTREAM_HEADER
from imbue.minds.desktop_client.ui_api_passthrough import PassthroughErrorCode
from imbue.minds.desktop_client.ui_api_passthrough import answer_for_machine_exchange_failure
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import SERVICES_CATALOG_FILENAME
from imbue.mngr_latchkey.core import gateway_extensions_directory
from imbue.mngr_latchkey.core import write_custom_service_registration
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_NO_DOORWAY_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_TIMED_OUT_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import doorway_owner_request_command
from imbue.mngr_latchkey.remote.mock_outer_host_test import AnsweringVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_owner_answer_stdout

_STATUS_BODY = json.dumps({"role": "machine", "generation": 2}).encode()


def _route(agent_id: str, path: str = "doorway/v1/status") -> str:
    return f"/ui/api/passthrough/machine/{agent_id}/{path}"


def _answered(stdout: str, success: bool = True, stderr: str = "") -> CommandResult:
    return CommandResult(stdout=stdout, stderr=stderr, success=success)


def _doorway_answer(status_code: int, content_type: str, body: bytes) -> CommandResult:
    return _answered(doorway_owner_answer_stdout(status_code, content_type, body))


class _RemoteWorkspace(FrozenModel):
    """A desktop client that knows one workspace whose machine is ``machine``, answering every command alike."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: SkipValidation[FlaskClient]
    machine: SkipValidation[AnsweringVps]
    access: SkipValidation[MachineAccess]
    host_id: HostId
    agent_id: str


def _remote_workspace(
    tmp_path: Path,
    canned: CommandResult,
    is_authenticated: bool = True,
    # The workspace's agent id, or None for a new one.
    agent_id: AgentId | None = None,
    shared_with_me_store: SharedWithMeStore | None = None,
) -> _RemoteWorkspace:
    machine = AnsweringVps(root=tmp_path / "vps", canned=canned)
    provider = OneMachineProvider(outer=cast(OuterHostInterface, machine))
    access, host_id, known_agent_id = machine_access_over_one_remote_workspace(
        tmp_path, cast(ProviderInstanceInterface, provider), agent_id
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=is_authenticated,
        machine_operator=MachineOperator(access=access),
        shared_with_me_store=shared_with_me_store,
    )
    return _RemoteWorkspace(client=client, machine=machine, access=access, host_id=host_id, agent_id=known_agent_id)


def test_a_remote_machines_doorway_is_asked_by_one_command_and_its_answer_comes_back_marked(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))

    response = workspace.client.get(
        _route(workspace.agent_id) + "?verbose=1",
        headers={**PASSTHROUGH_REQUEST_HEADERS, "Accept": "application/json"},
    )

    assert response.status_code == 200
    assert response.get_data() == _STATUS_BODY
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    (recorded,) = workspace.machine.recorded
    assert recorded.command == doorway_owner_request_command(
        DoorwayOwnerRequest(
            method="GET", path="doorway/v1/status", query="verbose=1", headers={"Accept": "application/json"}
        )
    )


def test_a_remote_request_carries_its_method_body_and_content_type_and_nothing_else_the_page_sent(
    tmp_path: Path,
) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(404, "application/json", b'{"code": "NOT_FOUND"}'))
    workspace.client.set_cookie("other", "not-forwarded")

    response = workspace.client.post(
        _route(workspace.agent_id, "doorway/v1/some-operation"),
        data=b'{"a": 1}',
        headers={**PASSTHROUGH_REQUEST_HEADERS, "Content-Type": "application/json", "X-Custom": "dropped"},
    )

    # A status of the doorway's own comes back as the doorway's, marked as forwarded.
    assert response.status_code == 404
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    (recorded,) = workspace.machine.recorded
    assert recorded.command == doorway_owner_request_command(
        DoorwayOwnerRequest(
            method="POST",
            path="doorway/v1/some-operation",
            headers={"Content-Type": "application/json"},
            body=b'{"a": 1}',
        )
    )


def _remote_workspace_whose_requests_are_read(
    tmp_path: Path, canned: CommandResult
) -> tuple[_RemoteWorkspace, MachineRequestsReader]:
    """A remote workspace as :func:`_remote_workspace` builds it, in an app that reads the requests its machine keeps.

    The reader has made its first pass, so a later pass asks the machine only when it was told of a change there.
    """
    machine = AnsweringVps(root=tmp_path / "vps", canned=canned)
    provider = OneMachineProvider(outer=cast(OuterHostInterface, machine))
    access, host_id, agent_id = machine_access_over_one_remote_workspace(
        tmp_path, cast(ProviderInstanceInterface, provider), None
    )
    record_operations_named_by_machine(
        access.latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    operator = MachineOperator(access=access)
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app", is_authenticated=True, machine_operator=operator
    )
    reader = MachineRequestsReader(
        held_requests=MachineHeldRequests(),
        machine_operator=operator,
        backend_resolver=access.backend_resolver,
        local_owner_socket_path=None,
        on_change=lambda: None,
        concurrency_group=access.concurrency_group,
    )
    get_state(app).machine_requests_reader = reader
    reader.read_once(is_every_host=False)
    workspace = _RemoteWorkspace(client=client, machine=machine, access=access, host_id=host_id, agent_id=agent_id)
    return workspace, reader


def _is_machine_read_on_the_next_pass(workspace: _RemoteWorkspace, reader: MachineRequestsReader) -> bool:
    """Whether the reader's next pass asks the workspace's machine for anything, as it does a machine said to have changed."""
    asked_before_the_pass = len(workspace.machine.recorded)
    reader.read_once(is_every_host=False)
    return len(workspace.machine.recorded) > asked_before_the_pass


@pytest.mark.parametrize("verdict_operation", ["requests/resolve", "requests/grant-limited"])
def test_a_verdict_a_machines_doorway_took_has_that_machines_requests_read_again(
    tmp_path: Path, verdict_operation: str
) -> None:
    """A computer that runs no doorway of its own is never told by the machine that its requests changed."""
    workspace, reader = _remote_workspace_whose_requests_are_read(
        tmp_path, _doorway_answer(200, "application/json", b'{"verdict": "DENIED"}')
    )
    headers = {**PASSTHROUGH_REQUEST_HEADERS, "Content-Type": "application/json"}

    workspace.client.get(_route(workspace.agent_id, "doorway/v1/requests"), headers=PASSTHROUGH_REQUEST_HEADERS)
    workspace.client.post(_route(workspace.agent_id, "doorway/v1/policy/grant"), data=b"{}", headers=headers)
    is_read_before_the_verdict = _is_machine_read_on_the_next_pass(workspace, reader)
    workspace.client.post(_route(workspace.agent_id, f"doorway/v1/{verdict_operation}"), data=b"{}", headers=headers)

    assert not is_read_before_the_verdict
    assert _is_machine_read_on_the_next_pass(workspace, reader)


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (409, b'{"code": "REQUEST_RESOLVED", "verdict": "GRANTED"}'),
        (404, b'{"code": "UNKNOWN_REQUEST"}'),
    ],
)
def test_a_verdict_a_machines_doorway_refused_has_that_machines_requests_read_again(
    tmp_path: Path, status_code: int, body: bytes
) -> None:
    """A request another client answered first, or one that was withdrawn, is one the machine no longer holds."""
    workspace, reader = _remote_workspace_whose_requests_are_read(
        tmp_path, _doorway_answer(status_code, "application/json", body)
    )

    response = workspace.client.post(
        _route(workspace.agent_id, "doorway/v1/requests/resolve"),
        data=b"{}",
        headers={**PASSTHROUGH_REQUEST_HEADERS, "Content-Type": "application/json"},
    )

    assert response.status_code == status_code
    assert _is_machine_read_on_the_next_pass(workspace, reader)


def test_a_verdict_that_did_not_reach_a_machines_doorway_has_nothing_read_again(tmp_path: Path) -> None:
    workspace, reader = _remote_workspace_whose_requests_are_read(
        tmp_path, _answered("", success=False, stderr="curl: (7) Couldn't connect")
    )

    response = workspace.client.post(
        _route(workspace.agent_id, "doorway/v1/requests/resolve"),
        data=b"{}",
        headers={**PASSTHROUGH_REQUEST_HEADERS, "Content-Type": "application/json"},
    )

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502)
    assert not _is_machine_read_on_the_next_pass(workspace, reader)


def test_a_remote_machine_that_runs_no_doorway_is_no_doorway(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _answered(f"{OUTCOME_NO_DOORWAY_MARKER}\n"))

    response = workspace.client.get(_route(workspace.agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NO_DOORWAY, 409)


def test_a_remote_machine_found_to_be_newer_is_answered_with_the_update_remedy(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _answered("MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER\n"))

    response = workspace.client.get(_route(workspace.agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 502
    assert passthrough_answer_json(response)["error"] == MACHINE_NEWER_FAILURE.message
    assert passthrough_answer_json(response)["remedy"] == str(MACHINE_NEWER_FAILURE.remedy)
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers


def test_a_remote_machine_recorded_as_newer_is_answered_the_same_way_without_being_asked(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))
    record_machine_as_newer(workspace.access.latchkey.plugin_data_dir, workspace.host_id)

    response = workspace.client.get(_route(workspace.agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 502
    assert passthrough_answer_json(response)["remedy"] == str(MACHINE_NEWER_FAILURE.remedy)
    assert workspace.machine.recorded == []


def test_a_remote_machine_whose_doorway_does_not_answer_is_unreachable(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _answered("", success=False, stderr="curl: (7) Couldn't connect"))

    response = workspace.client.get(_route(workspace.agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502)
    assert "Couldn't connect" in str(passthrough_answer_json(response)["detail"])


def test_a_remote_machine_whose_doorway_does_not_answer_in_time_is_a_timeout(tmp_path: Path) -> None:
    workspace = _remote_workspace(
        tmp_path, _answered(f"{OUTCOME_TIMED_OUT_MARKER}\n", stderr="curl: (28) Operation timed out")
    )

    response = workspace.client.get(_route(workspace.agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_TIMEOUT, 504)
    assert "Operation timed out" in str(passthrough_answer_json(response)["detail"])


def test_an_operation_of_the_backends_own_whose_doorway_does_not_answer_in_time_is_a_timeout(tmp_path: Path) -> None:
    """The operator wraps what its exchange failed with, and the answer is the pass-through's for the same failure."""
    workspace = _remote_workspace(
        tmp_path, _answered(f"{OUTCOME_TIMED_OUT_MARKER}\n", stderr="curl: (28) Operation timed out")
    )
    operator = MachineOperator(access=workspace.access)

    with pytest.raises(MachineOperationError) as raised:
        operator.send_doorway_request(workspace.agent_id, DoorwayOwnerRequest(method="GET", path="doorway/v1/catalog"))
    response = answer_for_machine_exchange_failure(raised.value)

    assert response.status_code == 504
    assert response.get_json()["code"] == str(PassthroughErrorCode.UPSTREAM_TIMEOUT)
    assert "Operation timed out" in response.get_json()["detail"]


@pytest.mark.parametrize(
    "path",
    [
        "doorway/v1/legacy/read-state",
        "doorway/v1/legacy/apply-state",
        "doorway/v1/legacy",
    ],
)
def test_the_documents_are_refused_and_nothing_is_sent(tmp_path: Path, path: str) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "text/plain", b"a machine's key"))

    for method in ("GET", "POST"):
        response = workspace.client.open(
            _route(workspace.agent_id, path), method=method, headers=PASSTHROUGH_REQUEST_HEADERS
        )
        assert_passthrough_own_answer(response, PassthroughErrorCode.REFUSED, 403)

    assert workspace.machine.recorded == []


@pytest.mark.parametrize(
    "path",
    [
        # Anything but the owner side's own paths.
        "permission-requests",
        "doorway/v2/status",
        "doorway/v1",
        "doorway/v1/",
        "gateway/doorway/v1/status",
        # A path the doorway or curl would resolve to another: a dot segment, however it is written.
        "doorway/v1/x/../legacy/read-state",
        "doorway/v1/x/%2e%2e/legacy/read-state",
        "doorway/v1/%2e%2e/v1/legacy/read-state",
        "doorway/v1/./status",
        "doorway/v1/.hidden",
        "doorway/v1//status",
        "doorway/v1/status/",
        "doorway/v1/status%3Fa=1",
        "doorway/v1/st atus",
        "doorway/v1/x%5C..%5Clegacy",
    ],
)
def test_a_path_that_is_not_an_operation_of_the_owner_side_is_refused_and_nothing_is_sent(
    tmp_path: Path, path: str
) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))

    response = workspace.client.get(_route(workspace.agent_id, path), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.REFUSED, 403)
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert workspace.machine.recorded == []


def test_another_spelling_of_the_documents_path_is_an_operation_name_like_any_other(tmp_path: Path) -> None:
    """The doorway routes by the exact name, so only ``legacy`` as it is spelled is the documents' path."""
    workspace = _remote_workspace(tmp_path, _doorway_answer(404, "application/json", b'{"code": "NOT_FOUND"}'))

    response = workspace.client.get(
        _route(workspace.agent_id, "doorway/v1/Legacy/read-state"), headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 404
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert len(workspace.machine.recorded) == 1


def test_the_machine_route_runs_the_pass_through_check_before_anything_else(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))
    signed_out = _remote_workspace(tmp_path / "signed-out", _answered(""), is_authenticated=False)
    # An id that is not one is a 404 once the route reads it, which the check comes before.
    url = _route("not-an-id")

    assert_passthrough_own_answer(workspace.client.get(url), PassthroughErrorCode.REFUSED, 403)
    assert_passthrough_own_answer(
        workspace.client.get(url, headers={**PASSTHROUGH_REQUEST_HEADERS, "Origin": "https://evil.example"}),
        PassthroughErrorCode.REFUSED,
        403,
    )
    assert_passthrough_own_answer(
        signed_out.client.get(url, headers=PASSTHROUGH_REQUEST_HEADERS),
        PassthroughErrorCode.NOT_AUTHENTICATED,
        401,
    )
    assert workspace.machine.recorded == []
    assert signed_out.machine.recorded == []


def test_the_machine_route_refuses_a_workspace_shared_with_an_account_here_without_asking_its_machine(
    tmp_path: Path,
) -> None:
    store = make_store_listing_the_shared_test_workspace(tmp_path / "minds", make_fake_imbue_cloud_cli())
    # A machine this app could reach, so only the refusal keeps the request from it.
    workspace = _remote_workspace(
        tmp_path,
        _doorway_answer(200, "application/json", _STATUS_BODY),
        agent_id=AgentId(SHARED_TEST_WORKSPACE_ID),
        shared_with_me_store=store,
    )

    response = workspace.client.get(_route(SHARED_TEST_WORKSPACE_ID), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 403
    assert passthrough_answer_json(response)["code"] == NOT_OWNED_ERROR_CODE
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert workspace.machine.recorded == []


def test_a_workspace_whose_machine_this_app_has_not_located_is_answered_with_a_code_of_its_own(
    tmp_path: Path,
) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))

    response = workspace.client.get(_route(str(AgentId())), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.WORKSPACE_NOT_LOCATED, 404)
    assert workspace.machine.recorded == []


def test_an_id_that_is_no_workspaces_is_a_404(tmp_path: Path) -> None:
    workspace = _remote_workspace(tmp_path, _doorway_answer(200, "application/json", _STATUS_BODY))

    response = workspace.client.get(_route("not-an-id"), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 404
    assert passthrough_answer_json(response) == {"error": "Unknown workspace"}
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert workspace.machine.recorded == []


def test_an_app_that_can_reach_no_machine_is_not_configured(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get(_route(str(AgentId())), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NOT_CONFIGURED, 503)


class _OwnerRequest(FrozenModel):
    method: str
    target: str
    password: str | None
    token: str | None
    cookie: str | None
    # Every value of the header that names the host, so one the page sent would be seen beside the backend's.
    doorway_hosts: tuple[str, ...]
    body: bytes


class _ThreadingUnixHttpServer(ThreadingMixIn, UnixStreamServer):
    """An HTTP server on a Unix socket, as the owner side of this computer's doorway is."""

    daemon_threads = True


@contextmanager
def _owner_socket(directory: Path) -> Generator[tuple[Path, list[_OwnerRequest]], None, None]:
    """A stand-in for the owner side of this computer's doorway, answering every request with a status body."""
    received: list[_OwnerRequest] = []
    socket_path = directory / "owner.sock"

    class _Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            received.append(
                _OwnerRequest(
                    method=self.command,
                    target=self.path,
                    password=self.headers.get("X-Latchkey-Gateway-Password"),
                    token=self.headers.get("X-Latchkey-Gateway-Permissions-Override"),
                    cookie=self.headers.get("Cookie"),
                    doorway_hosts=tuple(self.headers.get_all(DOORWAY_HOST_HEADER, [])),
                    body=self.rfile.read(int(self.headers.get("Content-Length", "0"))),
                )
            )
            body = json.dumps({"role": "desktop", "generation": None}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "doorway=never-passed-back")
            self.end_headers()
            self.wfile.write(body)

        do_GET = _answer
        do_POST = _answer

        def log_message(self, format: str, *args: object) -> None:
            pass

    with _ThreadingUnixHttpServer(str(socket_path), _Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield socket_path, received
        finally:
            server.shutdown()
            thread.join()


def _local_workspace_client(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    owner_socket_path: Path | None,
) -> tuple[FlaskClient, str, HostId]:
    """A desktop client that knows one workspace whose agents run on this computer; its agent and its host.

    With ``owner_socket_path``, this computer runs a doorway whose owner side listens there.
    """
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    agent_id = AgentId()
    host_id = HostId.generate()
    access = MachineAccess(
        latchkey=FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent"),
        device_id=device_id_for_test("machine-passthrough"),
        concurrency_group=concurrency_group,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
    )
    local_doorway = (
        None
        if owner_socket_path is None
        else build_local_doorway_for_test(
            tmp_path,
            concurrency_group,
            "doorway",
            addresses=LocalDoorwayAddresses(agent_port=1, signed_port=2, owner_socket_path=owner_socket_path),
        )
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=True,
        machine_operator=MachineOperator(access=access),
        local_doorway=local_doorway,
    )
    return client, str(agent_id), host_id


def test_this_computers_doorway_is_asked_on_its_owner_socket_and_told_which_host_the_request_is_about(
    tmp_path: Path, short_tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    with _owner_socket(short_tmp_path) as (owner_socket_path, received):
        client, agent_id, host_id = _local_workspace_client(tmp_path, root_concurrency_group, owner_socket_path)

        response = client.get(_route(agent_id) + "?a=1", headers=PASSTHROUGH_REQUEST_HEADERS)

        assert response.status_code == 200
        assert passthrough_answer_json(response) == {"role": "desktop", "generation": None}
        assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
        # The doorway's own cookie is dropped; the backend renews the window's session cookie on every answer.
        assert all(cookie.startswith(f"{SESSION_COOKIE_NAME}=") for cookie in response.headers.getlist("Set-Cookie"))
        # Reaching the socket is what makes the request the owner's: no credential of the gateway's is
        # sent with it, and nothing of the page's own. The doorway holds a policy for each local
        # workspace's host, so the request names the one it is about.
        assert received == [
            _OwnerRequest(
                method="GET",
                target="/doorway/v1/status?a=1",
                password=None,
                token=None,
                cookie=None,
                doorway_hosts=(str(host_id),),
                body=b"",
            )
        ]


def test_the_host_a_page_names_for_this_computers_doorway_is_dropped_for_the_workspaces_own(
    tmp_path: Path, short_tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The doorway holds a policy for each local workspace's host, so a page must not choose which one it reaches."""
    with _owner_socket(short_tmp_path) as (owner_socket_path, received):
        client, agent_id, host_id = _local_workspace_client(tmp_path, root_concurrency_group, owner_socket_path)

        response = client.post(
            _route(agent_id, "doorway/v1/policy/grant"),
            data=b"{}",
            headers={
                **PASSTHROUGH_REQUEST_HEADERS,
                "Content-Type": "application/json",
                DOORWAY_HOST_HEADER: str(HostId.generate()),
            },
        )

        assert response.status_code == 200
        assert [request.doorway_hosts for request in received] == [(str(host_id),)]


@pytest.mark.parametrize(
    ("method", "operation", "is_written_again"),
    [
        ("POST", "services/register", True),
        ("POST", "services/remove", True),
        ("POST", "credentials/clear", True),
        ("POST", "policy/grant", False),
        ("GET", "catalog", False),
    ],
)
def test_the_extension_files_catalog_is_written_again_once_this_computers_doorway_answers_a_change_to_its_services(
    method: str,
    operation: str,
    is_written_again: bool,
    tmp_path: Path,
    short_tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    latchkey_directory = local_doorway_latchkey_directory_for_test(tmp_path)
    catalog_path = gateway_extensions_directory(latchkey_directory) / SERVICES_CATALOG_FILENAME
    with _owner_socket(short_tmp_path) as (owner_socket_path, _received):
        client, agent_id, _host_id = _local_workspace_client(tmp_path, root_concurrency_group, owner_socket_path)
        # What the doorway does with a registration: it writes latchkey's config and nothing else.
        write_custom_service_registration(
            latchkey_directory, "custom_https_api_example_com", {"baseApiUrl": "https://api.example.com/"}
        )

        response = client.open(
            _route(agent_id, f"doorway/v1/{operation}"),
            method=method,
            data=b"{}" if method == "POST" else None,
            headers={**PASSTHROUGH_REQUEST_HEADERS, "Content-Type": "application/json"},
        )

    assert response.status_code == 200
    assert catalog_path.is_file() == is_written_again
    if is_written_again:
        assert "custom_https_api_example_com" in json.loads(catalog_path.read_text(encoding="utf-8"))


def test_a_local_workspace_is_no_doorway_while_this_computer_runs_the_gateway(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    client, agent_id, _host_id = _local_workspace_client(tmp_path, root_concurrency_group, owner_socket_path=None)

    response = client.get(_route(agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NO_DOORWAY, 409)


def test_this_computers_doorway_not_answering_is_unreachable(
    tmp_path: Path, short_tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    client, agent_id, _host_id = _local_workspace_client(
        tmp_path, root_concurrency_group, owner_socket_path=short_tmp_path / "no-doorway-listens-here.sock"
    )

    response = client.get(_route(agent_id), headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502)
