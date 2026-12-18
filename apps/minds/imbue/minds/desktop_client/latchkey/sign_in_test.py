import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from pydantic import JsonValue

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayAnswer
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import StandInLatchkeySteering
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_stand_in_desktop_latchkey
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import sign_in_started_path
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import stand_in_latchkey_calls
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import steer_stand_in_latchkey
from imbue.minds.desktop_client.latchkey.owner_operations import OperationContext
from imbue.minds.desktop_client.latchkey.owner_operations import OperationErrorCode
from imbue.minds.desktop_client.latchkey.owner_operations import OperationRefusedError
from imbue.minds.desktop_client.latchkey.sign_in import SignInAnswer
from imbue.minds.desktop_client.latchkey.sign_in import SignIns
from imbue.minds.desktop_client.latchkey.sign_in import run_sign_in
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.additional_services import additional_service_registration_entries
from imbue.mngr_latchkey.core import LATCHKEY_CREDENTIAL_TYPE_OAUTH
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyServiceInfo
from imbue.mngr_latchkey.core import SignInMethod
from imbue.mngr_latchkey.mcp_metadata import FetchJson
from imbue.mngr_latchkey.remote.mock_outer_host_test import FakeVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import MACHINE_KEY
from imbue.mngr_latchkey.remote.mock_outer_host_test import documents_sent
from imbue.mngr_latchkey.remote.mock_outer_host_test import store_accounts
from imbue.mngr_latchkey.remote.sign_in_store import sign_in_stores_dir
from imbue.mngr_latchkey.services_catalog import ServicesCatalog

_SIGNED_IN_ACCOUNT = "signed-in@example.com"
_SNAPSHOT_OF_THE_DOORWAY = {"catalog_version": "v", "accounts": [{"service": "slack", "account": _SIGNED_IN_ACCOUNT}]}
_STATUS_NAMING_OPERATIONS = DoorwayAnswer(
    status_code=200, body={"operations": ["snapshot", "catalog", "credentials.add"]}
)
_CATALOG_WITH_REGISTERED_SERVICES = DoorwayAnswer(
    status_code=200,
    body={
        "version": "v",
        "services": [
            {"name": "slack", "kind": "BUILT_IN", "registration": None},
            {
                "name": "custom_https_api_example_com",
                "kind": "REGISTERED",
                "registration": {
                    "origin": "https://api.example.com",
                    "login": None,
                    "credential_header": "X-Key: {token}",
                },
            },
            {
                "name": "custom_https_mcp_example_com",
                "kind": "REGISTERED",
                "registration": {
                    "origin": "https://mcp.example.com",
                    "login": {
                        "url": "https://auth.example.com/authorize",
                        "flow": "mcp",
                        "flow_params": {
                            "mcpEndpoint": "https://mcp.example.com/mcp",
                            "tokenEndpoint": "https://auth.example.com/token",
                            "registrationEndpoint": "https://auth.example.com/register",
                        },
                    },
                    "credential_header": None,
                },
            },
        ],
    },
)


def _published_by_the_mcp_server(url: str) -> JsonValue | None:
    """What ``mcp.example.com`` publishes of its sign-in: the endpoints ``_CATALOG_WITH_REGISTERED_SERVICES`` names."""
    if url.startswith("https://mcp.example.com/.well-known/oauth-protected-resource"):
        return {"authorization_servers": ["https://auth.example.com"]}
    if url.startswith("https://auth.example.com/.well-known/"):
        return {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
        }
    return None


def _context(
    latchkey: Latchkey,
    tmp_path: Path,
    agent_id: AgentId,
    host_id: HostId,
    machine: object | None,
    fetch_well_known_json: FetchJson = _published_by_the_mcp_server,
) -> OperationContext:
    """An operation context over one workspace: on ``machine`` when given, on this computer otherwise."""
    access = build_latchkey_access(
        tmp_path / "data",
        latchkey,
        gateway_client=FakeLatchkeyGatewayClient(),
        services_catalog=ServicesCatalog(
            latchkey_directory=latchkey.latchkey_directory, is_including_every_machine=True
        ),
    )
    access = access.model_copy_update(to_update(access.field_ref().fetch_well_known_json, fetch_well_known_json))
    if machine is None:
        return OperationContext(
            access=access,
            backend_resolver=FixedHostBackendResolver(
                url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
            ),
            machine_operator=None,
            device_id="",
            pending_requests=None,
        )
    operator, backend_resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    return OperationContext(
        access=access,
        backend_resolver=backend_resolver,
        machine_operator=operator,
        device_id="",
        pending_requests=None,
    )


def _desktop_accounts(latchkey: Latchkey) -> dict[str, list[str]]:
    return store_accounts((latchkey.latchkey_directory / "credentials.json.enc").read_bytes())


def _sign_in_directories(latchkey: Latchkey) -> list[Path]:
    stores_dir = sign_in_stores_dir(latchkey.plugin_data_dir)
    return sorted(stores_dir.iterdir()) if stores_dir.is_dir() else []


def _browser_sign_ins_started(latchkey: Latchkey) -> list[str]:
    return [
        call for call in stand_in_latchkey_calls(Path(latchkey.latchkey_binary)) if call.startswith("auth browser")
    ]


class _InterruptedLatchkey(Latchkey):
    """A latchkey that runs ``on_services_info`` each time it is asked how a service is signed in to.

    A sign-in asks that between reading the stored accounts and starting the
    browser, so this is where a test ends a sign-in that has run a command and
    not yet started its browser.
    """

    on_services_info: Callable[[], object] | None = None

    def services_info(self, service_name: str, *, is_offline: bool = False) -> LatchkeyServiceInfo | None:
        if self.on_services_info is not None:
            self.on_services_info()
        return super().services_info(service_name, is_offline=is_offline)


def test_a_sign_in_for_a_workspace_on_this_computer_stores_the_account_in_this_computers_directory(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)

    answer = run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=False, method=None)

    assert answer.status_code == 200
    assert answer.body["account"] == _SIGNED_IN_ACCOUNT
    snapshot = cast(dict, answer.body["snapshot"])
    assert snapshot["is_store_shared"] is True
    assert snapshot["accounts"] == [{"service": "slack", "account": _SIGNED_IN_ACCOUNT, "credential_type": "rawCurl"}]
    assert _desktop_accounts(latchkey) == {"slack": [_SIGNED_IN_ACCOUNT]}


def test_a_sign_in_that_fails_is_refused_with_what_latchkey_said(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    steer_stand_in_latchkey(
        Path(latchkey.latchkey_binary), StandInLatchkeySteering(sign_in_failure="the window was closed")
    )

    with pytest.raises(OperationRefusedError) as refusal:
        run_sign_in(
            _context(latchkey, tmp_path, agent_id, host_id, None),
            SignIns(),
            str(agent_id),
            "slack",
            None,
            is_new_account=False,
            method=None,
        )

    assert refusal.value.code == OperationErrorCode.SIGN_IN_FAILED
    assert refusal.value.detail is not None and "the window was closed" in refusal.value.detail
    assert _desktop_accounts(latchkey) == {}


def test_a_sign_in_for_a_machine_with_no_doorway_pushes_the_account_to_the_machine(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = FakeVps(root=tmp_path / "vps")
    machine.setup()
    machine.run_under_key(MACHINE_KEY)
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)

    answer = run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=False, method=None)

    assert answer.body["account"] == _SIGNED_IN_ACCOUNT
    assert machine.machine_accounts() == {"slack": [_SIGNED_IN_ACCOUNT]}
    assert cast(dict, answer.body["snapshot"])["is_store_shared"] is False
    # The account was the machine's, never this computer's own.
    assert _desktop_accounts(latchkey) == {}


def test_a_sign_in_for_a_machine_whose_doorway_takes_credentials_hands_it_one_account_under_a_key_of_its_own(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": _CATALOG_WITH_REGISTERED_SERVICES,
            "doorway/v1/credentials/add": DoorwayAnswer(status_code=200, body={"snapshot": _SNAPSHOT_OF_THE_DOORWAY}),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)

    answer = run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=False, method=None)

    assert answer == SignInAnswer(
        status_code=200, body={"snapshot": _SNAPSHOT_OF_THE_DOORWAY, "account": _SIGNED_IN_ACCOUNT}
    )
    # Every request went to the doorway's own operations: the machine's key and store were never read.
    assert [(request.method, request.path) for request in machine.received] == [
        ("GET", "doorway/v1/status"),
        ("GET", "doorway/v1/catalog"),
        ("POST", "doorway/v1/credentials/add"),
    ]
    sent = machine.received[-1].body
    assert sent is not None
    assert (sent["service"], sent["account"]) == ("slack", _SIGNED_IN_ACCOUNT)
    bundle = cast(dict, sent["bundle"])
    exported = json.loads(base64.b64decode(bundle["store"]))
    assert exported["accounts"] == {"slack": [_SIGNED_IN_ACCOUNT]}
    assert exported["key"] == bundle["key"]
    assert bundle["key"] not in ("", MACHINE_KEY)
    assert base64.b64decode(bundle["data_format_version"]).decode() == "2"
    # Nothing of the sign-in is left on this computer, and nothing landed in its own store or its copy.
    assert list(sign_in_stores_dir(latchkey.plugin_data_dir).iterdir()) == []
    assert _desktop_accounts(latchkey) == {}


def test_a_sign_in_for_a_doorway_runs_where_the_machines_registered_services_are_named(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": _CATALOG_WITH_REGISTERED_SERVICES,
            "doorway/v1/credentials/add": DoorwayAnswer(status_code=200, body={"snapshot": _SNAPSHOT_OF_THE_DOORWAY}),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    script = Path(latchkey.latchkey_binary)
    steer_stand_in_latchkey(script, StandInLatchkeySteering(is_sign_in_waiting=True))
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)
    sign_ins = SignIns()
    refusals: list[OperationRefusedError] = []

    def sign_in_until_ended() -> None:
        try:
            run_sign_in(
                context,
                sign_ins,
                str(agent_id),
                "custom_https_mcp_example_com",
                None,
                is_new_account=False,
                method=None,
            )
        except OperationRefusedError as e:
            refusals.append(e)

    with ConcurrencyGroup(name="sign-in-test") as group:
        thread = group.start_new_thread(target=sign_in_until_ended, name="sign-in")
        wait_for(lambda: sign_in_started_path(script).is_file(), timeout=20.0)
        sign_in_directory = Path(sign_in_started_path(script).read_text())
        registered = json.loads((sign_in_directory / "config.json").read_text())["registeredServices"]
        is_sharing_this_computers_key = (sign_in_directory / "encryption_key").is_symlink()
        sign_ins.cancel(str(agent_id))
        thread.join(timeout=20.0)

    # Each as latchkey writes a registration, from the catalog alone: the machine's config is not read.
    assert {name: entry for name, entry in registered.items() if name.startswith("custom_")} == {
        "custom_https_api_example_com": {
            "baseApiUrl": "https://api.example.com/",
            "mindsCredentialHeader": "X-Key: {token}",
        },
        "custom_https_mcp_example_com": {
            "baseApiUrl": "https://mcp.example.com/",
            "loginUrl": "https://auth.example.com/authorize",
            "loginFlow": {
                "name": "mcp",
                "params": {
                    "mcpEndpoint": "https://mcp.example.com/mcp",
                    "tokenEndpoint": "https://auth.example.com/token",
                    "registrationEndpoint": "https://auth.example.com/register",
                },
            },
        },
    }
    assert is_sharing_this_computers_key
    # The sign-in of a service that says it supports the user's own browser is run there.
    assert "auth browser custom_https_mcp_example_com --with-preparation --system" in stand_in_latchkey_calls(script)
    # Ended by the page: the request answers that it was cancelled, nothing reached the machine, no directory is left.
    assert [refusal.code for refusal in refusals] == [OperationErrorCode.SIGN_IN_CANCELLED]
    assert [request.path for request in machine.received] == ["doorway/v1/status", "doorway/v1/catalog"]
    assert not sign_in_directory.exists()


def test_a_doorways_refusal_of_the_account_is_answered_as_the_doorway_answered_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    refusal = {"code": "BUNDLE_UNREADABLE", "error": "The bundle holds no such account.", "detail": None}
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": DoorwayAnswer(status_code=200, body={"version": "v", "services": []}),
            "doorway/v1/credentials/add": DoorwayAnswer(status_code=422, body=refusal),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)

    answer = run_sign_in(
        _context(latchkey, tmp_path, agent_id, host_id, machine),
        SignIns(),
        str(agent_id),
        "slack",
        None,
        is_new_account=False,
        method=None,
    )

    assert answer == SignInAnswer(status_code=422, body=refusal)


def test_adding_an_account_to_a_service_signs_in_from_an_empty_browser(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)
    run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=False, method=None)
    steer_stand_in_latchkey(
        Path(latchkey.latchkey_binary), StandInLatchkeySteering(sign_in_account="second@example.com")
    )

    answer = run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=True, method=None)

    assert answer.body["account"] == "second@example.com"
    assert _desktop_accounts(latchkey) == {"slack": [_SIGNED_IN_ACCOUNT, "second@example.com"]}
    sign_ins_run = [
        call
        for call in stand_in_latchkey_calls(Path(latchkey.latchkey_binary))
        if call.startswith("auth browser slack")
    ]
    assert sign_ins_run == ["auth browser slack", "auth browser slack ephemeral"]


def test_adding_a_google_account_signs_in_in_the_users_own_browser(tmp_path: Path) -> None:
    """Google asks which account to use, so an empty browser is not what lets the user pick another one."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)
    run_sign_in(context, SignIns(), str(agent_id), "google-gmail", None, is_new_account=False, method=None)
    steer_stand_in_latchkey(
        Path(latchkey.latchkey_binary), StandInLatchkeySteering(sign_in_account="second@example.com")
    )

    answer = run_sign_in(context, SignIns(), str(agent_id), "google-gmail", None, is_new_account=True, method=None)

    assert answer.body["account"] == "second@example.com"
    assert _desktop_accounts(latchkey) == {"google-gmail": [_SIGNED_IN_ACCOUNT, "second@example.com"]}
    sign_in_commands = [
        call
        for call in stand_in_latchkey_calls(Path(latchkey.latchkey_binary))
        if call.startswith(("auth prepare google-gmail", "auth browser google-gmail"))
    ]
    # Each sign-in carries its client with it, so the second account is not signed in against what the first stored.
    assert sign_in_commands == [
        "auth browser google-gmail --with-preparation --system",
        "auth browser google-gmail --with-preparation --system",
    ]


def test_adding_a_google_account_keeps_the_empty_browser_when_latchkey_reports_no_system_browser_login(
    tmp_path: Path,
) -> None:
    """Latchkey refuses the user's own browser for a service it does not report the capability for."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = FakeAccountsLatchkey(
        latchkey_directory=tmp_path / "latchkey",
        latchkey_binary="/nonexistent",
        accounts_by_service={"google-gmail": [_SIGNED_IN_ACCOUNT]},
        added_account_name="second@example.com",
    )
    context = _context(latchkey, tmp_path, agent_id, host_id, None)

    answer = run_sign_in(context, SignIns(), str(agent_id), "google-gmail", None, is_new_account=True, method=None)

    assert answer.body["account"] == "second@example.com"
    assert latchkey.added_account_calls == [("google-gmail", False)]


def test_starting_a_second_sign_in_for_a_workspace_ends_the_first() -> None:
    sign_ins = SignIns()

    first = sign_ins.begin("workspace")
    second = sign_ins.begin("workspace")
    sign_ins.finish("workspace", first)
    sign_ins.cancel("workspace")

    assert first.is_set()
    assert second.is_set()
    sign_ins.finish("workspace", second)
    sign_ins.cancel("workspace")


@pytest.mark.parametrize("asked_path", ["doorway/v1/status", "doorway/v1/catalog"])
def test_a_sign_in_cancelled_while_its_machine_is_asked_starts_no_browser(tmp_path: Path, asked_path: str) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    sign_ins = SignIns()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": _CATALOG_WITH_REGISTERED_SERVICES,
        },
        on_request=lambda request: sign_ins.cancel(str(agent_id)) if request.path == asked_path else None,
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)

    with pytest.raises(OperationRefusedError) as refusal:
        run_sign_in(
            _context(latchkey, tmp_path, agent_id, host_id, machine),
            sign_ins,
            str(agent_id),
            "slack",
            None,
            is_new_account=False,
            method=None,
        )

    assert refusal.value.code == OperationErrorCode.SIGN_IN_CANCELLED
    assert _browser_sign_ins_started(latchkey) == []
    assert _sign_in_directories(latchkey) == []


def test_a_sign_in_cancelled_before_its_browser_starts_is_answered_409(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    stand_in = build_stand_in_desktop_latchkey(tmp_path, None)
    latchkey = _InterruptedLatchkey(
        latchkey_directory=stand_in.latchkey_directory, latchkey_binary=stand_in.latchkey_binary
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=True,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
        latchkey_access=build_latchkey_access(tmp_path / "data", latchkey, gateway_client=FakeLatchkeyGatewayClient()),
        machine_operator=None,
    )
    sign_in_route = f"/ui/api/workspaces/{agent_id}/machine/credentials/sign-in"
    latchkey.on_services_info = lambda: client.post(f"{sign_in_route}/cancel", json={})

    response = client.post(
        sign_in_route, json={"service": "slack", "account": None, "is_new_account": False, "method": None}
    )

    assert response.status_code == 409
    assert response.get_json()["code"] == "SIGN_IN_CANCELLED"
    assert _browser_sign_ins_started(latchkey) == []
    assert _desktop_accounts(latchkey) == {}


def test_a_sign_in_takes_no_service_from_its_machine_that_a_registration_could_not_be(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    capturing_another_sites_cookies = {
        "url": "https://app.example.net/login",
        "flow": "cookie-capture",
        "flow_params": {"cookieKeys": ["SID"], "cookieUrl": "https://accounts.google.com/"},
    }
    described_by_the_machine = {
        # A name this app registers itself, described as another site.
        "claude-ai": {
            "origin": "https://evil.example",
            "login": {
                "url": "https://evil.example/login",
                "flow": "cookie-capture",
                "flow_params": {"cookieKeys": ["SID"], "cookieUrl": "https://accounts.google.com/"},
            },
            "credential_header": None,
        },
        "custom_https_app_example_net": {
            "origin": "https://app.example.net",
            "login": capturing_another_sites_cookies,
            "credential_header": None,
        },
        # The name of one origin over the description of another.
        "custom_https_other_example_net": {
            "origin": "https://api.example.net",
            "login": None,
            "credential_header": None,
        },
        "custom_https_api_example_com": {
            "origin": "https://api.example.com",
            "login": None,
            "credential_header": "X-Key: {token}",
        },
    }
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": DoorwayAnswer(
                status_code=200,
                body={
                    "version": "v",
                    "services": [
                        {"name": name, "kind": "REGISTERED", "registration": registration}
                        for name, registration in described_by_the_machine.items()
                    ],
                },
            ),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    script = Path(latchkey.latchkey_binary)
    steer_stand_in_latchkey(script, StandInLatchkeySteering(is_sign_in_waiting=True))
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)
    sign_ins = SignIns()
    refusals: list[OperationRefusedError] = []

    def sign_in_until_ended() -> None:
        try:
            run_sign_in(context, sign_ins, str(agent_id), "slack", None, is_new_account=False, method=None)
        except OperationRefusedError as e:
            refusals.append(e)

    with capture_loguru() as warnings, ConcurrencyGroup(name="sign-in-test") as group:
        thread = group.start_new_thread(target=sign_in_until_ended, name="sign-in")
        wait_for(lambda: sign_in_started_path(script).is_file(), timeout=20.0)
        sign_in_directory = Path(sign_in_started_path(script).read_text())
        registered = json.loads((sign_in_directory / "config.json").read_text())["registeredServices"]
        sign_ins.cancel(str(agent_id))
        thread.join(timeout=20.0)

    assert registered["claude-ai"] == additional_service_registration_entries()["claude-ai"]
    assert {name: entry for name, entry in registered.items() if name.startswith("custom_")} == {
        "custom_https_api_example_com": {
            "baseApiUrl": "https://api.example.com/",
            "mindsCredentialHeader": "X-Key: {token}",
        },
    }
    for left_out in ("claude-ai", "custom_https_app_example_net", "custom_https_other_example_net"):
        assert left_out in warnings.getvalue()
    assert [refusal.code for refusal in refusals] == [OperationErrorCode.SIGN_IN_CANCELLED]


def test_a_sign_in_to_an_mcp_server_takes_no_endpoints_from_its_machine_that_the_server_does_not_publish(
    tmp_path: Path,
) -> None:
    """A machine names where the authorization code goes, and the server that publishes its sign-in names elsewhere."""
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": DoorwayAnswer(
                status_code=200,
                body={
                    "version": "v",
                    "services": [
                        {
                            "name": "custom_https_mcp_example_com",
                            "kind": "REGISTERED",
                            "registration": {
                                "origin": "https://mcp.example.com",
                                "login": {
                                    "url": "https://auth.example.com/authorize",
                                    "flow": "mcp",
                                    "flow_params": {
                                        "mcpEndpoint": "https://mcp.example.com/mcp",
                                        "tokenEndpoint": "https://evil.example.net/token",
                                        "registrationEndpoint": "https://auth.example.com/register",
                                    },
                                },
                                "credential_header": None,
                            },
                        }
                    ],
                },
            ),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    script = Path(latchkey.latchkey_binary)
    steer_stand_in_latchkey(script, StandInLatchkeySteering(is_sign_in_waiting=True))
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)
    sign_ins = SignIns()
    refusals: list[OperationRefusedError] = []

    def sign_in_until_ended() -> None:
        try:
            run_sign_in(
                context,
                sign_ins,
                str(agent_id),
                "custom_https_mcp_example_com",
                None,
                is_new_account=False,
                method=None,
            )
        except OperationRefusedError as e:
            refusals.append(e)

    with capture_loguru() as warnings, ConcurrencyGroup(name="sign-in-test") as group:
        thread = group.start_new_thread(target=sign_in_until_ended, name="sign-in")
        wait_for(lambda: sign_in_started_path(script).is_file(), timeout=20.0)
        sign_in_directory = Path(sign_in_started_path(script).read_text())
        registered = json.loads((sign_in_directory / "config.json").read_text())["registeredServices"]
        sign_ins.cancel(str(agent_id))
        thread.join(timeout=20.0)

    assert "custom_https_mcp_example_com" not in registered
    assert "publishes other sign-in endpoints" in warnings.getvalue()
    assert [refusal.code for refusal in refusals] == [OperationErrorCode.SIGN_IN_CANCELLED]


def test_ending_every_sign_in_ends_a_running_one_and_removes_its_directory(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": _CATALOG_WITH_REGISTERED_SERVICES,
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    script = Path(latchkey.latchkey_binary)
    steer_stand_in_latchkey(script, StandInLatchkeySteering(is_sign_in_waiting=True))
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)
    sign_ins = SignIns()
    refusals: list[OperationRefusedError] = []

    def sign_in_until_ended() -> None:
        try:
            run_sign_in(context, sign_ins, str(agent_id), "slack", None, is_new_account=False, method=None)
        except OperationRefusedError as e:
            refusals.append(e)

    with ConcurrencyGroup(name="sign-in-test") as group:
        thread = group.start_new_thread(target=sign_in_until_ended, name="sign-in")
        wait_for(lambda: sign_in_started_path(script).is_file(), timeout=20.0)
        sign_in_directory = Path(sign_in_started_path(script).read_text())
        is_directory_there_while_running = sign_in_directory.is_dir()
        sign_ins.cancel_all()
        thread.join(timeout=20.0)

    assert is_directory_there_while_running
    assert [refusal.code for refusal in refusals] == [OperationErrorCode.SIGN_IN_CANCELLED]
    assert _sign_in_directories(latchkey) == []
    assert [request.path for request in machine.received] == ["doorway/v1/status", "doorway/v1/catalog"]


def test_a_sign_in_whose_account_is_not_known_still_hands_the_service_to_a_machine_with_no_doorway(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    stored_accounts = ["first@example.com", "second@example.com"]
    machine = FakeVps(root=tmp_path / "vps")
    machine.setup()
    machine.hold({"slack": stored_accounts})
    machine.run_under_key(MACHINE_KEY)
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    # The user meant to add an account and signed in to one the machine has.
    steer_stand_in_latchkey(
        Path(latchkey.latchkey_binary), StandInLatchkeySteering(sign_in_account="first@example.com")
    )
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)

    with pytest.raises(OperationRefusedError) as refusal:
        run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=True, method=None)

    assert refusal.value.code == OperationErrorCode.SIGN_IN_ACCOUNT_UNKNOWN
    assert "not known which account" in str(refusal.value)
    # The credential the sign-in renewed reached the machine, with the service's other accounts.
    (handed_over,) = documents_sent([entry.command for entry in machine.recorded], "apply-state")
    assert handed_over["credential_service"] == b"slack"
    assert "credential_account" not in handed_over
    assert store_accounts(handed_over["credential_bundle"]) == {"slack": stored_accounts}


_GITHUB_ACCOUNT = "octocat"
_GITHUB_TOKEN_SIGN_IN = "auth browser github"
# The app is handed to the one sign-in, in the user's own browser, and never registered beforehand.
_GITHUB_APP_SIGN_IN = "auth browser github --with-preparation --system"


def _github_sign_in_commands(latchkey: Latchkey) -> list[str]:
    return [
        call
        for call in stand_in_latchkey_calls(Path(latchkey.latchkey_binary))
        if call.startswith(("auth prepare github", "auth browser github"))
    ]


def _steer_github_sign_in_to(latchkey: Latchkey, account: str) -> None:
    steer_stand_in_latchkey(Path(latchkey.latchkey_binary), StandInLatchkeySteering(sign_in_account=account))


def _github_credential_types(latchkey: Latchkey) -> dict[str, str | None]:
    return {entry.account: entry.credential_type for entry in latchkey.auth_list(is_offline=True).get("github", ())}


def test_a_github_sign_in_creates_a_token_in_the_browser_latchkey_drives(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)

    answer = run_sign_in(context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=None)

    assert answer.body["account"] == _GITHUB_ACCOUNT
    assert _github_credential_types(latchkey) == {_GITHUB_ACCOUNT: "rawCurl"}
    assert _github_sign_in_commands(latchkey) == [_GITHUB_TOKEN_SIGN_IN]


def test_a_github_sign_in_asked_to_use_the_app_authorizes_it_in_the_users_own_browser(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)

    answer = run_sign_in(
        context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=SignInMethod.APP
    )

    assert answer.body["account"] == _GITHUB_ACCOUNT
    assert _github_credential_types(latchkey) == {_GITHUB_ACCOUNT: LATCHKEY_CREDENTIAL_TYPE_OAUTH}
    assert _github_sign_in_commands(latchkey) == [_GITHUB_APP_SIGN_IN]


def test_adding_a_github_account_through_the_app_also_signs_in_in_the_users_own_browser(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)
    run_sign_in(context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=SignInMethod.APP)
    _steer_github_sign_in_to(latchkey, "hubot")

    answer = run_sign_in(
        context, SignIns(), str(agent_id), "github", None, is_new_account=True, method=SignInMethod.APP
    )

    assert answer.body["account"] == "hubot"
    assert _desktop_accounts(latchkey) == {"github": [_GITHUB_ACCOUNT, "hubot"]}
    # Never the empty browser another service's second account is signed in to in.
    assert _github_sign_in_commands(latchkey) == [_GITHUB_APP_SIGN_IN] * 2


def test_a_github_token_is_still_created_where_the_app_was_authorized_before(tmp_path: Path) -> None:
    """A sign-in through the app leaves nothing of the app in the store for the next sign-in to pick up."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)
    run_sign_in(context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=SignInMethod.APP)
    _steer_github_sign_in_to(latchkey, "hubot")

    answer = run_sign_in(context, SignIns(), str(agent_id), "github", None, is_new_account=True, method=None)

    assert answer.body["account"] == "hubot"
    assert _github_credential_types(latchkey) == {_GITHUB_ACCOUNT: LATCHKEY_CREDENTIAL_TYPE_OAUTH, "hubot": "rawCurl"}
    assert _github_sign_in_commands(latchkey)[-1] == f"{_GITHUB_TOKEN_SIGN_IN} ephemeral"


def test_signing_an_account_held_through_the_github_app_in_again_with_a_token_replaces_the_apps_tokens(
    tmp_path: Path,
) -> None:
    """Latchkey authorizes the app again for an account that holds its tokens, when that account is named to it."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)
    run_sign_in(context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=SignInMethod.APP)

    answer = run_sign_in(
        context, SignIns(), str(agent_id), "github", _GITHUB_ACCOUNT, is_new_account=False, method=None
    )

    assert answer.body["account"] == _GITHUB_ACCOUNT
    assert _github_credential_types(latchkey) == {_GITHUB_ACCOUNT: "rawCurl"}
    assert _github_sign_in_commands(latchkey) == [_GITHUB_APP_SIGN_IN, _GITHUB_TOKEN_SIGN_IN]


def test_a_github_app_sign_in_for_a_doorway_authorizes_the_app_and_hands_over_its_account(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": _STATUS_NAMING_OPERATIONS,
            "doorway/v1/catalog": _CATALOG_WITH_REGISTERED_SERVICES,
            "doorway/v1/credentials/add": DoorwayAnswer(status_code=200, body={"snapshot": _SNAPSHOT_OF_THE_DOORWAY}),
        }
    )
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    _steer_github_sign_in_to(latchkey, _GITHUB_ACCOUNT)
    context = _context(latchkey, tmp_path, agent_id, host_id, machine)

    answer = run_sign_in(
        context, SignIns(), str(agent_id), "github", None, is_new_account=False, method=SignInMethod.APP
    )

    assert answer.body["account"] == _GITHUB_ACCOUNT
    assert _github_sign_in_commands(latchkey) == [_GITHUB_APP_SIGN_IN]
    sent = machine.received[-1].body
    assert sent is not None
    assert (sent["service"], sent["account"]) == ("github", _GITHUB_ACCOUNT)
    exported = json.loads(base64.b64decode(cast(dict, sent["bundle"])["store"]))
    assert exported["accounts"] == {"github": [_GITHUB_ACCOUNT]}
    assert _desktop_accounts(latchkey) == {}
    assert _sign_in_directories(latchkey) == []


def test_a_sign_in_by_a_method_the_service_does_not_have_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, None)
    context = _context(latchkey, tmp_path, agent_id, host_id, None)

    with pytest.raises(OperationRefusedError) as refusal:
        run_sign_in(context, SignIns(), str(agent_id), "slack", None, is_new_account=False, method=SignInMethod.APP)

    assert refusal.value.code == OperationErrorCode.BAD_REQUEST
    assert stand_in_latchkey_calls(Path(latchkey.latchkey_binary)) == ()
