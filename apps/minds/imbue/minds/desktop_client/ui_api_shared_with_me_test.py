import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import httpx2
from flask.testing import FlaskClient
from pydantic import AnyUrl

from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SHARED_TEST_HOST_ID
from imbue.minds.desktop_client.conftest import SHARED_TEST_WORKSPACE_ID
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import make_shared_share
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.conftest import seed_shared_with_me_entry
from imbue.minds.desktop_client.conftest import seed_shared_with_me_listing
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeShareCliInfo
from imbue.minds.desktop_client.shared_with_me_gate import NOT_OWNED_ERROR_CODE
from imbue.minds.desktop_client.shared_with_me_store import SHARED_WITH_ME_DOCUMENT_KIND
from imbue.minds.desktop_client.shared_with_me_store import SharedAccessVerdict
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.shared_with_me_store import SharedWorkspaceRow
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_shared_with_me import redeem_session_url
from imbue.minds.desktop_client.ui_models import UiWorkspacesMessage
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_DOCUMENT_FORMAT

_USER_ID = "33333333-3333-3333-3333-333333333333"
_EMAIL = "viewer@example.com"
_OTHER_USER_ID = "44444444-4444-4444-4444-444444444444"
# A request the gate reads the body of before it is forwarded: an AI key for a workspace, asked of the connector.
_MINT_THROUGH_THE_CONNECTOR = f"/ui/api/passthrough/connector/{_USER_ID}/keys/workspace-mint"
_TEST_KEY = "test-api-key"
_CLIENT_ENV_CONFIG = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.shares.example"),
    litellm_proxy_url=AnyUrl("https://llm.shares.example"),
    accounts_base_url=AnyUrl("https://accounts.shares.example"),
)


class _HostedWorkspacesResolver(StaticBackendResolver):
    """A static resolver whose every known workspace discovery places on one host."""

    hosted_host_id: str = "localhost"

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id in self.list_known_agent_ids():
            return AgentDisplayInfo(agent_name=str(agent_id), host_id=self.hosted_host_id)
        return None


def _build(
    tmp_path: Path,
    cli: FakeImbueCloudCli,
    *,
    http_client: httpx2.Client | None = None,
    is_configured: bool = True,
    # Whether the app has the connector transport.
    has_transport: bool = True,
    # Workspace ids this device hosts itself (an owner's own workspace, which the trust gate must never refuse).
    locally_hosted_agent_ids: tuple[str, ...] = (),
    # The host discovery reports for every locally hosted workspace.
    locally_hosted_host_id: str = "localhost",
) -> tuple[FlaskClient, SharedWithMeStore]:
    """An authenticated desktop client with ``_USER_ID`` signed in and a shared-with-me store over ``cli``."""
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    shared_store = make_shared_with_me_store_for_test(tmp_path / "data", cli if has_transport else None)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=_HostedWorkspacesResolver(
            url_by_agent_and_service={agent_id: {} for agent_id in locally_hosted_agent_ids},
            hosted_host_id=locally_hosted_host_id,
        ),
        http_client=http_client,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
        imbue_cloud_cli=cli if has_transport else None,
        session_store=session_store,
        shared_with_me_store=shared_store if is_configured else None,
        client_env_config=_CLIENT_ENV_CONFIG,
    )
    return client, shared_store


def _seeded(
    tmp_path: Path, *shares: SharedWithMeShareCliInfo
) -> tuple[FlaskClient, FakeImbueCloudCli, SharedWithMeStore]:
    """A client whose account's cache already holds ``shares`` (one invited share by default)."""
    cli = make_fake_imbue_cloud_cli()
    seed_shared_with_me_listing(
        cli, _EMAIL, *(shares or (make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID),))
    )
    client, store = _build(tmp_path, cli)
    _refresh(client)
    return client, cli, store


def _refresh(client: FlaskClient) -> dict[str, Any]:
    response = client.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}")
    assert response.status_code == 200, response.data
    return json.loads(response.get_data(as_text=True))


def _body(response: Any) -> dict[str, Any]:
    return json.loads(response.get_data(as_text=True))


def _health_probe_client(status_code: int, probed: list[str] | None = None) -> httpx2.Client:
    """An HTTP client whose every request (the pasted link's /_health probe) answers ``status_code``."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if probed is not None:
            probed.append(str(request.url))
        return httpx2.Response(status_code)

    return httpx2.Client(transport=httpx2.MockTransport(_handler))


def _rows_by_key(store: SharedWithMeStore) -> dict[str, SharedWorkspaceRow]:
    return {row.share_key: row for row in store.list_rows(_USER_ID)}


def test_refresh_reads_the_listing_into_the_backends_copy_and_says_when(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    seed_shared_with_me_listing(
        cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID, app_labels={"notes": "nt1"})
    )
    client, store = _build(tmp_path, cli)
    assert store.list_rows(_USER_ID) == []

    body = _refresh(client)

    assert body["account_id"] == _USER_ID
    assert body["fetched_at"] is not None
    (row,) = store.list_rows(_USER_ID)
    assert (row.share_key, row.host_id, row.status, row.is_manual) == (
        SHARED_TEST_WORKSPACE_ID,
        SHARED_TEST_HOST_ID,
        "invited",
        False,
    )
    assert [target.app for target in row.targets] == ["system_interface", "notes"]


def test_refresh_requires_the_account_to_be_signed_in(tmp_path: Path) -> None:
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli())

    other = client.post(f"/ui/api/shared-with-me/refresh?account={_OTHER_USER_ID}")
    missing = client.post("/ui/api/shared-with-me/refresh")

    assert other.status_code == 409
    assert _body(other)["code"] == "account_not_signed_in"
    assert missing.status_code == 409


def test_routes_require_the_ui_session(tmp_path: Path) -> None:
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli())
    client.delete_cookie(SESSION_COOKIE_NAME)

    refreshed = client.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}")
    handed_off = client.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json={"link": "https://x.example/"})
    checked = client.post(f"/ui/api/shared-with-me/link-check?account={_USER_ID}", json={"link": "https://x.example/"})

    assert (refreshed.status_code, handed_off.status_code, checked.status_code) == (401, 401, 401)


def test_refresh_answers_503_when_the_store_or_the_transport_is_not_wired(tmp_path: Path) -> None:
    no_store, _store = _build(tmp_path / "a", make_fake_imbue_cloud_cli(), is_configured=False)
    no_transport, _store = _build(tmp_path / "b", make_fake_imbue_cloud_cli(), has_transport=False)

    assert no_store.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}").status_code == 503
    assert no_transport.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}").status_code == 503


def test_refresh_reports_a_failed_fetch_and_keeps_the_last_listing(tmp_path: Path) -> None:
    client, cli, store = _seeded(tmp_path)
    cli.is_shared_with_me_failing = True

    response = client.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}")

    assert response.status_code == 502
    assert [row.share_key for row in store.list_rows(_USER_ID)] == [SHARED_TEST_WORKSPACE_ID]


def test_refresh_brings_in_a_response_the_page_recorded_at_the_connector(tmp_path: Path) -> None:
    client, cli, store = _seeded(tmp_path)
    change_signals: list[bool] = []
    store.on_change = lambda: change_signals.append(True)
    # The page declined the share through the connector pass-through.
    seed_shared_with_me_listing(
        cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID, status="declined"), version=2
    )

    _refresh(client)

    assert _rows_by_key(store)[SHARED_TEST_WORKSPACE_ID].status == "declined"
    assert change_signals


def test_refresh_brings_in_the_entries_the_page_wrote_at_the_connector(tmp_path: Path) -> None:
    client, cli, store = _seeded(tmp_path)
    pasted_link = "https://shell-9.other.us1.shares.example/"
    pasted_key = "a" * 40
    # The page recorded a verdict on the listed share and pasted a link, both as documents at the connector.
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        SHARED_TEST_WORKSPACE_ID,
        {
            "kind": "listed",
            "link": "https://system-interface-k3j9.example/",
            "last_verdict": "refused",
            "last_verdict_at": "2026-11-04T10:00:00.000Z",
            "label": "",
        },
    )
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        pasted_key,
        {"kind": "manual", "link": pasted_link, "last_verdict": None, "last_verdict_at": None, "label": "Nine"},
    )

    _refresh(client)

    rows = _rows_by_key(store)
    assert rows[SHARED_TEST_WORKSPACE_ID].verdict is SharedAccessVerdict.REFUSED
    assert (rows[pasted_key].is_manual, rows[pasted_key].workspace_name) == (True, "Nine")
    assert rows[pasted_key].targets[0].link == pasted_link
    # The frame's rows carry both at once.
    frame_rows = {entry.id: entry for entry in _derived_workspaces(client).workspaces}
    listed_share = frame_rows[SHARED_TEST_WORKSPACE_ID].share
    assert listed_share is not None and listed_share.verdict == "refused"
    pasted_share = frame_rows[pasted_key].share
    assert pasted_share is not None and pasted_share.is_manual


def test_refresh_drops_an_entry_the_page_removed_at_the_connector(tmp_path: Path) -> None:
    client, cli, store = _seeded(tmp_path)
    pasted_key = "a" * 40
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        pasted_key,
        {"kind": "manual", "link": "https://shell-9.other.us1.shares.example/", "label": ""},
    )
    _refresh(client)
    assert pasted_key in _rows_by_key(store)
    cli.sync_documents_by_email[_EMAIL][SHARED_WITH_ME_DOCUMENT_KIND][pasted_key]["state"] = "deleted"

    _refresh(client)

    assert pasted_key not in _rows_by_key(store)


def test_an_entry_a_newer_app_wrote_is_still_read(tmp_path: Path) -> None:
    client, cli, store = _seeded(tmp_path)
    seed_shared_with_me_entry(
        cli,
        _EMAIL,
        SHARED_TEST_WORKSPACE_ID,
        {"kind": "listed", "link": "", "last_verdict": "offline", "last_verdict_at": None, "label": "", "extra": 1},
        document_format=SUPPORTED_DOCUMENT_FORMAT + 1,
    )

    _refresh(client)

    assert _rows_by_key(store)[SHARED_TEST_WORKSPACE_ID].verdict is SharedAccessVerdict.OFFLINE


def test_handoff_answers_the_redeem_url_that_signs_the_partition_in_on_the_way_to_the_link(tmp_path: Path) -> None:
    fake_cli = make_fake_imbue_cloud_cli()
    client, _store = _build(tmp_path, fake_cli)
    shell_link = f"https://system-interface-k3j9.{SHARED_TEST_HOST_ID}.ownerlabel.us1.shares.example/"

    response = client.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json={"link": shell_link})

    assert response.status_code == 200, response.data
    redeem = urlsplit(_body(response)["redeem_url"])
    assert (redeem.scheme, redeem.netloc, redeem.path) == ("https", "accounts.shares.example", "/accounts/session")
    assert parse_qs(redeem.query) == {"code": ["code-1"], "next": [shell_link]}
    assert fake_cli.browser_session_codes_minted == [_EMAIL]


def test_handoff_needs_no_row_of_the_backends_copy(tmp_path: Path) -> None:
    """A link the page just pasted is not in the backend's copy yet, and is opened all the same."""
    cli = make_fake_imbue_cloud_cli()
    client, store = _build(tmp_path, cli)
    assert store.list_rows(_USER_ID) == []

    response = client.post(
        f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json={"link": "https://shell-9.other.shares.example/"}
    )

    assert response.status_code == 200
    assert _body(response)["redeem_url"] is not None


def test_handoff_without_a_redeem_code_answers_none(tmp_path: Path) -> None:
    failing_cli = make_fake_imbue_cloud_cli()
    failing_cli.is_browser_session_code_failing = True
    failing, _store = _build(tmp_path / "a", failing_cli)
    no_transport, _store = _build(tmp_path / "b", make_fake_imbue_cloud_cli(), has_transport=False)
    body = {"link": "https://shell-9.other.shares.example/"}

    failed = failing.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json=body)
    unwired = no_transport.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json=body)

    assert (failed.status_code, _body(failed)) == (200, {"redeem_url": None})
    assert (unwired.status_code, _body(unwired)) == (200, {"redeem_url": None})


def test_handoff_refuses_what_is_not_an_https_link(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    client, _store = _build(tmp_path, cli)

    plain = client.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json={"link": "http://x.example/"})
    empty = client.post(f"/ui/api/shared-with-me/handoff?account={_USER_ID}", json={})
    other_account = client.post(
        f"/ui/api/shared-with-me/handoff?account={_OTHER_USER_ID}", json={"link": "https://x.example/"}
    )

    assert (plain.status_code, empty.status_code) == (400, 400)
    assert other_account.status_code == 409
    assert cli.browser_session_codes_minted == []


def test_link_check_asks_the_health_route_of_the_links_origin(tmp_path: Path) -> None:
    probed: list[str] = []
    # The gateway's answer to a probe that carries no gateway session.
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli(), http_client=_health_probe_client(204, probed))

    checked = client.post(
        f"/ui/api/shared-with-me/link-check?account={_USER_ID}",
        json={"link": "https://shell-x.host-q.ownerlabel.us1.shares.example/some/path"},
    )

    assert (checked.status_code, _body(checked)) == (200, {"is_share": True})
    assert probed == ["https://shell-x.host-q.ownerlabel.us1.shares.example/_health"]


def test_link_check_says_what_is_not_a_share_and_refuses_what_is_not_a_link(tmp_path: Path) -> None:
    probed: list[str] = []
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli(), http_client=_health_probe_client(404, probed))

    not_a_share = client.post(
        f"/ui/api/shared-with-me/link-check?account={_USER_ID}", json={"link": "https://x.example/"}
    )
    not_a_link = client.post(
        f"/ui/api/shared-with-me/link-check?account={_USER_ID}", json={"link": "http://x.example/"}
    )
    with_a_user = client.post(
        f"/ui/api/shared-with-me/link-check?account={_USER_ID}", json={"link": "https://user@x.example/"}
    )
    empty = client.post(f"/ui/api/shared-with-me/link-check?account={_USER_ID}", json={})

    assert (not_a_share.status_code, _body(not_a_share)) == (200, {"is_share": False})
    assert (not_a_link.status_code, _body(not_a_link)["code"]) == (400, "not_a_link")
    assert (with_a_user.status_code, empty.status_code) == (400, 400)
    # Only the one address that is a link was asked anything.
    assert probed == ["https://x.example/_health"]


def _derived_workspaces(client: FlaskClient) -> UiWorkspacesMessage:
    with client.application.app_context():
        publisher = get_state().ui_publisher
    assert publisher is not None
    return publisher.derive_workspaces()


def test_the_ui_workspaces_frame_lists_a_shared_row_under_its_recipient_as_not_owned(tmp_path: Path) -> None:
    # The shared rows ride the same list as the owned ones (specs/shared-with-me, 4.7).
    client, _cli, _store = _seeded(tmp_path)

    entries = _derived_workspaces(client).workspaces

    assert [(entry.id, entry.account_user_id, entry.is_owned) for entry in entries] == [
        (SHARED_TEST_WORKSPACE_ID, _USER_ID, False)
    ]
    assert entries[0].share is not None and entries[0].share.share_key == SHARED_TEST_WORKSPACE_ID
    assert entries[0].host_id == SHARED_TEST_HOST_ID


def test_the_ui_workspaces_frame_lists_nothing_shared_without_a_store(tmp_path: Path) -> None:
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli(), is_configured=False)

    assert _derived_workspaces(client).workspaces == ()


def _is_shared_listing_read_for_window(client: FlaskClient, account_id: str) -> bool:
    with client.application.app_context():
        publisher = get_state().ui_publisher
    assert publisher is not None
    return publisher.build_snapshot(account_id).workspaces.is_shared_listing_read


def test_the_ui_workspaces_frame_says_the_shared_listing_is_unread_until_its_first_fetch(tmp_path: Path) -> None:
    # An account with nothing shared with it: no row ever says that its listing was read.
    cli = make_fake_imbue_cloud_cli()
    seed_shared_with_me_listing(cli, _EMAIL)
    client, _store = _build(tmp_path, cli)
    is_read_before_the_fetch = _is_shared_listing_read_for_window(client, _USER_ID)

    _refresh(client)

    assert is_read_before_the_fetch is False
    assert _is_shared_listing_read_for_window(client, _USER_ID) is True
    assert _derived_workspaces(client).workspaces == ()
    # The fetch was this account's: another account's window is still waiting for its own.
    assert _is_shared_listing_read_for_window(client, _OTHER_USER_ID) is False


def test_the_ui_workspaces_frame_waits_for_no_shared_listing_without_a_store(tmp_path: Path) -> None:
    client, _store = _build(tmp_path, make_fake_imbue_cloud_cli(), is_configured=False)

    assert _is_shared_listing_read_for_window(client, _USER_ID) is True


def test_the_gate_refuses_owner_actions_on_a_listed_share_but_not_its_own_routes(tmp_path: Path) -> None:
    client, _cli, _store = _seeded(tmp_path)

    bearer = {"Authorization": f"Bearer {_TEST_KEY}"}
    renamed = client.post(
        f"/api/v1/workspaces/{SHARED_TEST_WORKSPACE_ID}/rename", json={"name": "mine now"}, headers=bearer
    )
    by_host = client.get(f"/api/v1/machines/{SHARED_TEST_HOST_ID}/sharing", headers=bearer)
    by_workspace_key = client.get(f"/api/v1/workspace-sharing/{SHARED_TEST_WORKSPACE_ID}/readiness", headers=bearer)
    options = client.get(f"/ui/api/workspaces/{SHARED_TEST_WORKSPACE_ID}/options")
    # The workspace named in a query, a JSON body, or a bulk list, and on an app-level route.
    by_query = client.get(f"/ui/api/ai-keys?workspace={SHARED_TEST_WORKSPACE_ID}")
    minted = client.post(_MINT_THROUGH_THE_CONNECTOR, json={"workspace_id": SHARED_TEST_WORKSPACE_ID})
    bulk = client.post("/ui/api/updates/bulk/now", json={"agent_ids": [SHARED_TEST_WORKSPACE_ID]})
    assisted = client.post(
        "/help/assist", json={"description": "help", "workspace_agent_id": SHARED_TEST_WORKSPACE_ID}
    )
    # The handlers parse their bodies whatever the content type says, so the gate must too.
    minted_as_text = client.post(
        _MINT_THROUGH_THE_CONNECTOR,
        data=json.dumps({"workspace_id": SHARED_TEST_WORKSPACE_ID}),
        content_type="text/plain",
    )
    app_level = client.get(f"/sharing/{SHARED_TEST_WORKSPACE_ID}")
    # A route of the shared-with-me area is about shared rows by design, whatever its request names.
    own_route = client.post(f"/ui/api/shared-with-me/refresh?account={_USER_ID}&workspace={SHARED_TEST_WORKSPACE_ID}")
    unrelated = client.get("/ui/api/workspaces/agent-" + "f" * 32 + "/options")

    assert renamed.status_code == 403
    assert _body(renamed)["code"] == NOT_OWNED_ERROR_CODE
    assert by_host.status_code == 403
    assert by_workspace_key.status_code == 403
    assert options.status_code == 403
    assert by_query.status_code == 403
    assert minted.status_code == 403 and _body(minted)["code"] == NOT_OWNED_ERROR_CODE
    assert bulk.status_code == 403
    assert assisted.status_code == 403 and _body(assisted)["code"] == NOT_OWNED_ERROR_CODE
    assert minted_as_text.status_code == 403 and _body(minted_as_text)["code"] == NOT_OWNED_ERROR_CODE
    assert app_level.status_code == 403
    assert own_route.status_code == 200
    assert unrelated.status_code != 403


def test_the_gate_lets_through_what_a_recipient_asks_the_connector_about_a_share(tmp_path: Path) -> None:
    # The page answers a share and keeps its entry at the connector, as the account. The path that is forwarded
    # names the share, and that is no owner's action on this computer.
    client, _cli, _store = _seeded(tmp_path)
    passthrough = f"/ui/api/passthrough/connector/{_USER_ID}"
    not_shared_host_id = "host-" + "f" * 32
    not_shared_key = "agent-" + "f" * 32

    def respond(host_id: str) -> tuple[int, object]:
        response = client.put(f"{passthrough}/shares/shared-with-me/{host_id}/response", json={"response": "declined"})
        return response.status_code, _body(response).get("code")

    def write_entry(share_key: str) -> tuple[int, object]:
        response = client.put(
            f"{passthrough}/sync/documents/shared_with_me/{share_key}",
            json={"kind": "shared_with_me", "doc_id": share_key, "metadata": {"kind": "listed"}},
        )
        return response.status_code, _body(response).get("code")

    responded = respond(SHARED_TEST_HOST_ID)
    entry_written = write_entry(SHARED_TEST_WORKSPACE_ID)

    assert responded == respond(not_shared_host_id)
    assert entry_written == write_entry(not_shared_key)
    assert NOT_OWNED_ERROR_CODE not in (responded[1], entry_written[1])


def test_the_gate_serves_the_page_that_displays_a_shared_workspace(tmp_path: Path) -> None:
    # A reload, a session restore, and "open in a new window" load the
    # workspace page from the server; the page acts on nothing by itself.
    client, _cli, _store = _seeded(tmp_path)

    page = client.get(f"/workspace/{SHARED_TEST_WORKSPACE_ID}")
    options_page = client.get(f"/workspace/{SHARED_TEST_HOST_ID}/options")
    popout_page = client.get(f"/popout/{SHARED_TEST_WORKSPACE_ID}/win-1")

    assert page.status_code != 403
    assert options_page.status_code != 403
    assert popout_page.status_code != 403


def test_the_shared_deep_links_landing_page_is_served(tmp_path: Path) -> None:
    # The shell loads /shared/<host-id> from the server when no window is open.
    client, _cli, _store = _seeded(tmp_path)

    landing = client.get(f"/shared/{SHARED_TEST_HOST_ID}")

    assert landing.status_code not in (403, 404)


def test_the_gate_tells_an_unauthenticated_caller_nothing(tmp_path: Path) -> None:
    # A 403 for a shared coordinate and a 401 for any other would let a caller
    # with no standing here learn which ids are shared with an account.
    client, _cli, _store = _seeded(tmp_path)
    client.delete_cookie(SESSION_COOKIE_NAME)

    renamed = client.post(f"/api/v1/workspaces/{SHARED_TEST_WORKSPACE_ID}/rename", json={"name": "mine now"})
    options = client.get(f"/ui/api/workspaces/{SHARED_TEST_WORKSPACE_ID}/options")

    assert renamed.status_code == 401
    assert options.status_code == 401


def test_the_gate_never_refuses_a_workspace_this_device_hosts_itself(tmp_path: Path) -> None:
    # One device can hold both ends of a share: the owner's account hosts the
    # workspace here while another signed-in account is its recipient.
    cli = make_fake_imbue_cloud_cli()
    seed_shared_with_me_listing(cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID))
    client, _store = _build(
        tmp_path, cli, locally_hosted_agent_ids=(SHARED_TEST_WORKSPACE_ID,), locally_hosted_host_id=SHARED_TEST_HOST_ID
    )
    _refresh(client)

    options = client.get(f"/ui/api/workspaces/{SHARED_TEST_WORKSPACE_ID}/options")
    # The host discovery reports for the workspace is this device's too.
    by_host = client.get(
        f"/api/v1/machines/{SHARED_TEST_HOST_ID}/sharing", headers={"Authorization": f"Bearer {_TEST_KEY}"}
    )

    assert options.status_code != 403
    assert by_host.status_code != 403


def test_the_gate_never_refuses_a_workspace_an_account_here_holds_a_record_of(tmp_path: Path) -> None:
    # The owner's end of a share may be a record alone (the workspace is not
    # materialized on this device), which discovery never reports.
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_OTHER_USER_ID, email="owner@example.com")
    seed_shared_with_me_listing(cli, _EMAIL, make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID))
    client, _store = _build(tmp_path, cli)
    with client.application.app_context():
        session_store = get_state().session_store
    assert session_store is not None
    session_store.associate_created_workspace(
        user_id=_OTHER_USER_ID,
        agent_id=SHARED_TEST_WORKSPACE_ID,
        host_id=SHARED_TEST_HOST_ID,
        display_name="ws",
        color=None,
        is_cloud_row=True,
    )
    _refresh(client)

    options = client.get(f"/ui/api/workspaces/{SHARED_TEST_WORKSPACE_ID}/options")
    by_host = client.get(
        f"/api/v1/machines/{SHARED_TEST_HOST_ID}/sharing", headers={"Authorization": f"Bearer {_TEST_KEY}"}
    )

    assert options.status_code != 403
    assert by_host.status_code != 403


def test_redeem_url_is_what_the_shell_expects() -> None:
    assert redeem_session_url("https://accounts.example/", "c0de", "https://x.example/?a=1") == (
        "https://accounts.example/accounts/session?code=c0de&next=https%3A%2F%2Fx.example%2F%3Fa%3D1"
    )
