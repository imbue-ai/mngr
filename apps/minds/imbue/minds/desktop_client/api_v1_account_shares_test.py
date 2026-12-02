import json
from pathlib import Path

from flask.testing import FlaskClient

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import associate_hosted_workspace
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId

_USER_ID = "44444444-4444-4444-4444-444444444444"
_EMAIL = "sharer@example.com"
_SHARES_URL = f"/api/v1/account-shares/{_USER_ID}"
_HOSTED_URL = f"{_SHARES_URL}/hosted"


def _api_paths(tmp_path: Path) -> InstallationPaths:
    """The install paths that mount the ``/api/v1`` blueprint on the test app."""
    return InstallationPaths(data_dir=tmp_path / "minds")


def _signed_in_client(
    tmp_path: Path, resolver: BackendResolverInterface, cli: FakeImbueCloudCli
) -> tuple[FlaskClient, MultiAccountSessionStore]:
    """A cookie-authenticated client whose session store has the test account signed in on ``cli``."""
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=resolver,
        imbue_cloud_cli=cli,
        session_store=store,
        paths=_api_paths(tmp_path),
    )
    return client, store


def _hosted_workspace(store: MultiAccountSessionStore, agent_id: AgentId, resolver: BackendResolverInterface) -> str:
    """Associate the discovered workspace ``agent_id`` with the test account; returns its host id."""
    return associate_hosted_workspace(store, agent_id, resolver, _USER_ID)


def test_hosted_names_the_account_and_the_workspaces_this_device_runs_for_it(tmp_path: Path) -> None:
    own_agent_id, unlinked_agent_id = AgentId(), AgentId()
    cli = make_fake_imbue_cloud_cli()
    resolver = make_resolver_with_data(make_agents_json(own_agent_id, unlinked_agent_id))
    client, store = _signed_in_client(tmp_path, resolver, cli)
    _hosted_workspace(store, own_agent_id, resolver)

    response = client.get(_HOSTED_URL)

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {
        "account_id": _USER_ID,
        "email": _EMAIL,
        "workspace_ids": [str(own_agent_id)],
    }


def test_hosted_asks_the_connector_nothing(tmp_path: Path) -> None:
    """What this device runs is known without Imbue Cloud, so the page's listing fails only for its own reasons."""
    cli = make_fake_imbue_cloud_cli()
    client, _store = _signed_in_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}), cli)
    cli.is_share_lookup_failing = True

    response = client.get(_HOSTED_URL)

    assert response.status_code == 200
    assert json.loads(response.data)["workspace_ids"] == []


def test_account_shares_routes_404_for_an_account_not_signed_in_here(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        paths=_api_paths(tmp_path),
    )

    listed = client.get(_HOSTED_URL)
    removed = client.delete(f"{_SHARES_URL}/host-{'a' * 32}")

    assert (listed.status_code, json.loads(listed.data)["reason"]) == (404, "NOT_SIGNED_IN")
    assert (removed.status_code, json.loads(removed.data)["reason"]) == (404, "NOT_SIGNED_IN")


def test_account_shares_routes_require_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=False,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        paths=_api_paths(tmp_path),
    )

    assert client.get(_HOSTED_URL).status_code == 401
    assert client.delete(f"{_SHARES_URL}/host-{'a' * 32}").status_code == 401


def test_remove_account_share_leaves_a_share_whose_workspace_is_elsewhere_to_the_page(tmp_path: Path) -> None:
    gone_host = "host-" + "b" * 32
    cli = make_fake_imbue_cloud_cli()
    cli.add_share(_EMAIL, gone_host)
    client, _store = _signed_in_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}), cli)

    response = client.delete(f"{_SHARES_URL}/{gone_host}")

    # The status and the reason are what the page reads before it removes the share at the connector itself.
    assert response.status_code == 404, response.data
    assert json.loads(response.data)["reason"] == "NOT_HOSTED_HERE"
    assert cli.deleted_share_host_ids == []


def test_remove_account_share_answers_a_connector_failure_with_its_reason_and_its_words(tmp_path: Path) -> None:
    """The page words its own sentence from the reason; the connector's words are kept for its details."""
    agent_id = AgentId()
    cli = make_fake_imbue_cloud_cli()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client, store = _signed_in_client(tmp_path, resolver, cli)
    host_id = _hosted_workspace(store, agent_id, resolver)
    cli.add_share(_EMAIL, host_id)
    cli.is_share_lookup_failing = True

    response = client.delete(f"{_SHARES_URL}/{host_id}")

    assert response.status_code == 502
    body = json.loads(response.data)
    assert body["reason"] == "CONNECTOR_FAILED"
    assert "fake transient share lookup failure" in body["error"]
    assert cli.deleted_share_host_ids == []


def test_remove_account_share_unpublishes_a_workspace_this_device_runs(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = make_fake_imbue_cloud_cli()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client, store = _signed_in_client(tmp_path, resolver, cli)
    host_id = _hosted_workspace(store, agent_id, resolver)
    cli.add_share(_EMAIL, host_id)

    response = client.delete(f"{_SHARES_URL}/{host_id}")

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {"host_id": host_id, "outcome": "stopped_sharing"}
    assert cli.deleted_share_host_ids == [host_id]
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert any(call and call[0] == "exec" and "share.env" in call[2] for call in caller.calls)
