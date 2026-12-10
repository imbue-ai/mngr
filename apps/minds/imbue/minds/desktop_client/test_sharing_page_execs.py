import json
import queue
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2
from flask import Flask
from flask.testing import FlaskClient
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field
from werkzeug.test import TestResponse

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import SucceedingCreateShareCli
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_service_log
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.share_materials_injection import build_share_env_text
from imbue.minds.desktop_client.share_materials_injection import render_grants_toml
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import WorkspaceDirectoryMngrCaller
from imbue.minds.desktop_client.testing import make_share_workspace
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.polling import poll_until

_OWNER_USER_ID: Final[str] = "44444444-4444-4444-4444-444444444444"
_OWNER_EMAIL: Final[str] = "owner-3917@example.com"
_FRIEND_EMAIL: Final[str] = "friend-8412@example.com"
_GRANTEE_EMAIL: Final[str] = "grantee-5021@example.com"
_SHELL_LABEL: Final[str] = "system_interface-sh7c"
_RELAY_TOKEN: Final[str] = "relay-token-6630"

_SHARE_ENV_PATH: Final[str] = "data/.secrets/share.env"
_GRANTS_PATH: Final[str] = "data/.secrets/share_grants.toml"


class _SharingPage(FrozenModel):
    """The backend a Sharing page talks to, the workspace its execs reach, and the connector behind it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    app: Flask = Field(description="The desktop client the page's requests go to")
    session_cookie: str = Field(description="The page's session, which every request carries")
    workspace: WorkspaceDirectoryMngrCaller = Field(description="The workspace, played by a local directory")
    connector: SucceedingCreateShareCli = Field(description="Imbue Cloud, as the backend's CLI reaches it")
    agent_id: AgentId = Field(description="The workspace's id")

    @property
    def sharing_path(self) -> str:
        return f"/api/v1/workspace-sharing/{self.agent_id}"

    @property
    def workspace_root(self) -> Path:
        return self.workspace.work_dir

    def client(self) -> FlaskClient:
        """A fresh client carrying the page's session: one per request in flight, as a browser's connections are."""
        client = self.app.test_client()
        client.set_cookie(SESSION_COOKIE_NAME, self.session_cookie)
        return client

    def exec_count(self) -> int:
        return len(self.workspace.exec_commands)


def _refuse_every_request(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("the share's address does not answer yet", request=request)


def _sharing_page(tmp_path: Path, *, is_shared: bool, grants_toml_text: str | None) -> _SharingPage:
    """A workspace on a template from before the workspace routes, the Sharing page's backend, and Imbue Cloud."""
    agent_id = AgentId.generate()
    resolver = make_resolver_with_data(
        make_agents_json(agent_id),
        service_logs={str(agent_id): make_service_log("system_interface", "http://localhost:8000", _SHELL_LABEL)},
    )
    display_info = resolver.get_agent_display_info(agent_id)
    assert display_info is not None
    host_id = str(display_info.host_id)

    workspace = make_share_workspace(
        tmp_path / "workspace",
        is_gateway_present=True,
        grants_toml_text=grants_toml_text,
        share_env_text=build_share_env_text(
            workspace_domain=f"{host_id}.owner1234.us1.shares.example",
            relay_token=_RELAY_TOKEN,
            connector_url=str(FAKE_CONNECTOR_URL),
            broker_url="https://accounts.shares.example",
            chrome_origin="",
        )
        if is_shared
        else None,
    )
    connector = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, mngr_caller=workspace)
    connector.add_account(user_id=_OWNER_USER_ID, email=_OWNER_EMAIL)
    if is_shared:
        connector.add_share(_OWNER_EMAIL, host_id)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=connector)
    session_store.associate_created_workspace(
        user_id=_OWNER_USER_ID,
        agent_id=str(agent_id),
        host_id=host_id,
        display_name="",
        color=None,
        is_cloud_row=False,
    )
    _client, app, auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=resolver,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        imbue_cloud_cli=connector,
        session_store=session_store,
        client_env_config=ClientEnvConfig(
            connector_url=FAKE_CONNECTOR_URL, litellm_proxy_url=AnyUrl("https://llm.shares.example")
        ),
        http_client=httpx2.Client(transport=httpx2.MockTransport(_refuse_every_request)),
    )
    return _SharingPage(
        app=app,
        session_cookie=create_session_cookie(signing_key=auth_store.get_signing_key()),
        workspace=workspace,
        connector=connector,
        agent_id=agent_id,
    )


class _RequestInFlight(FrozenModel):
    """One request sent from its own thread, as a browser sends the page's requests side by side."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    thread: threading.Thread = Field(description="The thread the request runs on")
    answers: queue.Queue = Field(description="Receives the response once the request has answered")

    def answer(self) -> TestResponse:
        response = self.answers.get(timeout=5.0)
        self.thread.join(timeout=5.0)
        return response


def _send_in_flight(send: Callable[[], TestResponse]) -> _RequestInFlight:
    answers: queue.Queue[TestResponse] = queue.Queue()
    thread = threading.Thread(target=lambda: answers.put(send()), daemon=True)
    thread.start()
    return _RequestInFlight(thread=thread, answers=answers)


def _reads_waiting_on_the_one_in_flight(page: _SharingPage) -> int:
    reader = get_state(page.app).share_state_reader
    return reader.count_reads_waiting(build_agent_address(page.agent_id, get_state(page.app).backend_resolver))


def _open_the_sharing_page(page: _SharingPage) -> tuple[TestResponse, TestResponse]:
    """The page's two opening reads, sent as the page sends them: the local read, and the full read beside it.

    Each read is an exec of several seconds in production, so the second always arrives while the first is in
    flight; holding the workspace's execs makes that so here.
    """
    execs_before = page.exec_count()
    page.workspace.hold()
    local_read = _send_in_flight(lambda: page.client().get(f"{page.sharing_path}/local"))
    assert poll_until(lambda: page.exec_count() == execs_before + 1, timeout=5.0, poll_interval=0.01)
    full_read = _send_in_flight(lambda: page.client().get(page.sharing_path))
    assert poll_until(
        lambda: page.exec_count() == execs_before + 2 or _reads_waiting_on_the_one_in_flight(page) == 1,
        timeout=5.0,
        poll_interval=0.01,
    )
    page.workspace.let_go()
    return local_read.answer(), full_read.answer()


def _poll_readiness_once(page: _SharingPage) -> dict[str, object]:
    response = page.client().get(f"{page.sharing_path}/readiness")
    assert response.status_code == 200, response.data
    return json.loads(response.data)


def _friend_grants_toml() -> str:
    return render_grants_toml({"users": [], "emails": [_FRIEND_EMAIL], "email_domains": []}, {})


def test_opening_the_sharing_page_of_an_unshared_workspace_reads_the_workspace_once(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=False, grants_toml_text=_friend_grants_toml())

    local_read, full_read = _open_the_sharing_page(page)

    assert page.exec_count() == 1
    assert local_read.status_code == 200, local_read.data
    assert full_read.status_code == 200, full_read.data
    local_document = json.loads(local_read.data)
    full_document = json.loads(full_read.data)
    assert local_document["is_connector_pending"] is True
    assert full_document["is_connector_pending"] is False
    for document in (local_document, full_document):
        assert document["enabled"] is False
        assert document["grants"]["workspace"]["emails"] == [_FRIEND_EMAIL]


def test_opening_the_sharing_page_of_a_shared_workspace_reads_the_workspace_once(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=True, grants_toml_text=_friend_grants_toml())

    local_read, full_read = _open_the_sharing_page(page)

    assert page.exec_count() == 1
    full_document = json.loads(full_read.data)
    assert full_document["enabled"] is True
    assert full_document["grants_synced"] is True
    assert full_document["grants"]["workspace"]["emails"] == [_FRIEND_EMAIL]
    assert json.loads(local_read.data)["enabled"] is True
    # The full read told Imbue Cloud the grants the workspace holds, read by the exec the two reads shared.
    [(_account, _host_id, pushed_document)] = page.connector.pushed_grants_documents
    assert pushed_document["workspace"]["emails"] == [_FRIEND_EMAIL]


def test_enabling_sharing_writes_the_workspace_once_and_reads_its_gateway_once_per_poll(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=False, grants_toml_text=None)
    _open_the_sharing_page(page)
    execs_before_enabling = page.exec_count()

    response = page.client().put(page.sharing_path)
    readiness = _poll_readiness_once(page)

    assert page.exec_count() - execs_before_enabling == 2
    assert response.status_code == 200, response.data
    document = json.loads(response.data)
    assert document["enabled"] is True
    assert document["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}
    assert readiness["ready"] is False
    # The workspace holds the share's materials, and the empty grants document the gateway needs beside them.
    assert "export SHARE_RELAY_TOKEN=relay-token-xyz\n" in (page.workspace_root / _SHARE_ENV_PATH).read_text()
    assert (page.workspace_root / _GRANTS_PATH).read_text() == render_grants_toml({}, {})


def test_granting_one_address_writes_the_workspace_in_one_exec(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=True, grants_toml_text=_friend_grants_toml())
    _open_the_sharing_page(page)
    execs_before_granting = page.exec_count()

    response = page.client().put(
        f"{page.sharing_path}/grants",
        json={"grants": {"workspace": {"emails": [_FRIEND_EMAIL, _GRANTEE_EMAIL]}}},
    )

    assert page.exec_count() - execs_before_granting == 1
    assert response.status_code == 200, response.data
    document = json.loads(response.data)
    assert document["grants"]["workspace"]["emails"] == [_FRIEND_EMAIL, _GRANTEE_EMAIL]
    assert document["enabled"] is True
    assert document["grants_synced"] is True
    assert (page.workspace_root / _GRANTS_PATH).read_text() == render_grants_toml(
        {"users": [], "emails": [_FRIEND_EMAIL, _GRANTEE_EMAIL], "email_domains": []}, {}
    )


def test_disabling_sharing_clears_and_reads_the_workspace_in_one_exec(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=True, grants_toml_text=_friend_grants_toml())
    _open_the_sharing_page(page)
    execs_before_disabling = page.exec_count()

    response = page.client().delete(page.sharing_path)

    assert page.exec_count() - execs_before_disabling == 1
    assert response.status_code == 200, response.data
    document = json.loads(response.data)
    assert document["enabled"] is False
    assert document["url"] is None
    # The list outlives the publication, so the reply carries it for the panel to keep showing.
    assert document["grants"]["workspace"]["emails"] == [_FRIEND_EMAIL]
    assert not (page.workspace_root / _SHARE_ENV_PATH).exists()
    assert (page.workspace_root / _GRANTS_PATH).read_text() == _friend_grants_toml()


def test_granting_right_after_enabling_writes_the_workspace_in_one_exec(tmp_path: Path) -> None:
    page = _sharing_page(tmp_path, is_shared=False, grants_toml_text=None)
    _open_the_sharing_page(page)
    page.client().put(page.sharing_path)
    execs_before_granting = page.exec_count()

    response = page.client().put(
        f"{page.sharing_path}/grants", json={"grants": {"workspace": {"emails": [_GRANTEE_EMAIL]}}}
    )

    assert page.exec_count() - execs_before_granting == 1
    assert response.status_code == 200, response.data
    assert json.loads(response.data)["grants"]["workspace"]["emails"] == [_GRANTEE_EMAIL]
    assert (page.workspace_root / _GRANTS_PATH).read_text() == render_grants_toml(
        {"users": [], "emails": [_GRANTEE_EMAIL], "email_domains": []}, {}
    )
