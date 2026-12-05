"""Unit tests for the T3 /ui/api options-data endpoint and its pure helpers."""

import json
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient
from pydantic import Field

from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import ServiceShareKind
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import add_modal_connection_for_test
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_connection_store_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import unlock_account_with_master_password_for_test
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import timezone_program_answer
from imbue.minds.desktop_client.ui_api_options import _workspace_host_coordinate_for_options
from imbue.minds.desktop_client.ui_api_options import accepted_service_icon
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_color import WORKSPACE_PALETTE
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSessionExpiredError

_AGENT_ID = "agent-" + "a" * 32
_HOST_ID = "host-" + "f" * 32


class _OptionsSeededResolver(StaticBackendResolver):
    """Static resolver carrying the display info, labels, icons, display names, and share kinds the options reads."""

    display_info_by_agent_id: dict[str, AgentDisplayInfo] = Field(default_factory=dict, frozen=True)
    color_by_agent_id: dict[str, str] = Field(default_factory=dict, frozen=True)
    labels_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    icons_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    display_names_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    share_kinds_by_agent_id: dict[str, dict[str, ServiceShareKind]] = Field(default_factory=dict, frozen=True)
    # provider name -> the type name of the error its last discovery poll raised
    error_type_by_provider: dict[str, str] = Field(default_factory=dict, frozen=True)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return self.display_info_by_agent_id.get(str(agent_id))

    def get_workspace_color(self, agent_id: AgentId) -> str | None:
        return self.color_by_agent_id.get(str(agent_id))

    def list_service_labels_for_agent(self, agent_id: AgentId) -> dict:
        return dict(self.labels_by_agent_id.get(str(agent_id), {}))

    def list_service_icons_for_agent(self, agent_id: AgentId) -> dict:
        return dict(self.icons_by_agent_id.get(str(agent_id), {}))

    def list_service_display_names_for_agent(self, agent_id: AgentId) -> dict:
        return dict(self.display_names_by_agent_id.get(str(agent_id), {}))

    def list_service_share_kinds_for_agent(self, agent_id: AgentId) -> dict:
        return dict(self.share_kinds_by_agent_id.get(str(agent_id), {}))

    def get_provider_errors(self) -> dict:
        return {
            ProviderInstanceName(name): DiscoveryError(
                type_name=type_name, message="discovery failed", provider_name=ProviderInstanceName(name)
            )
            for name, type_name in self.error_type_by_provider.items()
        }


def _seeded_resolver() -> _OptionsSeededResolver:
    return _OptionsSeededResolver(
        url_by_agent_and_service={
            _AGENT_ID: {
                "system_interface": "http://127.0.0.1:9001",
                "web": "http://127.0.0.1:9002",
                "terminal": "http://127.0.0.1:9003",
                "bad_name": "http://127.0.0.1:9004",
            }
        },
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(agent_name="sunny", host_id=_HOST_ID, provider_name="local")
        },
        color_by_agent_id={_AGENT_ID: "#9fbbd3"},
        labels_by_agent_id={_AGENT_ID: {"web": "web-r4nd", "system_interface": "shell-r4nd"}},
        display_names_by_agent_id={_AGENT_ID: {"web": "Web", "system_interface": "Workspace"}},
    )


def test_options_data_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=False, backend_resolver=_seeded_resolver()
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    assert response.status_code == 401


def test_options_data_rejects_malformed_agent_ids(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=_seeded_resolver()
    )

    response = client.get("/ui/api/workspaces/not-an-agent-id/options")

    assert response.status_code == 404


def test_options_data_returns_workspace_context(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=_seeded_resolver()
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    assert response.status_code == 200
    data = json.loads(response.get_data(as_text=True))
    assert data["agent_id"] == _AGENT_ID
    assert data["host_id"] == _HOST_ID
    assert data["name"] == "sunny"
    # The agent's own name is what the page shows for want of a better one, and never what a grantee is told.
    assert data["workspace_name"] is None
    assert data["color"] == "#9fbbd3"
    assert data["palette"] == dict(WORKSPACE_PALETTE)
    assert data["is_stale"] is False
    assert data["leased_owner_email"] == ""
    assert data["is_account_owned_provider"] is False
    # No session store in this minimal app: unassociated, no accounts offered.
    assert data["has_account"] is False
    assert data["account_email"] == ""
    assert data["account_display_name"] is None
    assert data["account_profile_picture_url"] is None
    assert data["accounts"] == []
    # With no accounts to read, whether the workspace is shared is not known.
    assert data["sharing_owner_absence"] == "UNREADABLE"
    assert data["sharing_owner_failure"] == "UNAVAILABLE"
    # The shell is no per-app target, and the terminal is a system app, listed
    # apart. A name that could never be a hostname label is a target like any
    # other: the link comes from the service's own origin label, not its name.
    assert data["app_services"] == ["bad_name", "web"]
    assert data["system_services"] == ["terminal"]
    assert data["service_labels"] == {"web": "web-r4nd", "system_interface": "shell-r4nd"}
    # Never the shell's: the whole-machine target is named for what it grants.
    assert data["service_display_names"] == {"web": "Web"}
    assert data["whole_service"] == "system_interface"
    assert data["ssh_command"] == ""


def test_options_data_carries_the_ssh_command_for_a_remote_machine(tmp_path: Path) -> None:
    base = _seeded_resolver()
    resolver = base.model_copy_update(
        to_update(
            base.field_ref().ssh_info_by_agent_id,
            {_AGENT_ID: RemoteSSHInfo(user="root", host="203.0.113.7", port=2222, key_path=Path("/k/id"))},
        )
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    data = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/options").get_data(as_text=True))

    assert data["ssh_command"] == "ssh -i /k/id -p 2222 root@203.0.113.7"


def _client_for_owner_account(
    tmp_path: Path, email: str, display_name: str | None = None, profile_picture_url: str | None = None
) -> FlaskClient:
    """A client whose one signed-in account, with the given identity, owns the seeded workspace."""
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    user_id = "44444444-4444-4444-4444-444444444444"
    cli.add_account(user_id=user_id, email=email, display_name=display_name, profile_picture_url=profile_picture_url)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    session_store.associate_created_workspace(
        user_id=user_id, agent_id=_AGENT_ID, host_id=_HOST_ID, display_name="", color=None, is_cloud_row=False
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=_seeded_resolver(),
        imbue_cloud_cli=cli,
        session_store=session_store,
    )
    return client


def test_options_data_carries_the_owning_accounts_name_and_profile_picture(tmp_path: Path) -> None:
    # The Share tab's owner row renders from these fields alone (no connector
    # fetch), so the payload must carry exactly what the signed-in account says.
    client = _client_for_owner_account(
        tmp_path,
        "owner@example.com",
        display_name="Owner Person",
        profile_picture_url="https://pictures.example/owner.png",
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    assert response.status_code == 200
    data = json.loads(response.get_data(as_text=True))
    assert data["has_account"] is True
    assert data["account_email"] == "owner@example.com"
    assert data["account_display_name"] == "Owner Person"
    assert data["account_profile_picture_url"] == "https://pictures.example/owner.png"
    assert data["sharing_owner_absence"] is None
    assert data["sharing_owner_failure"] is None


def test_options_data_says_nobody_is_signed_in_when_that_is_why_no_account_can_share_the_workspace(
    tmp_path: Path,
) -> None:
    # The workspace then reads as plainly unshared, and what is refused of it says to sign in.
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=_seeded_resolver(),
        imbue_cloud_cli=cli,
        session_store=session_store,
    )

    signed_out = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/options").get_data(as_text=True))
    cli.add_account(user_id="44444444-4444-4444-4444-444444444444", email="someone@example.com")
    session_store.invalidate_identity_cache()
    unlinked = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/options").get_data(as_text=True))

    assert signed_out["sharing_owner_absence"] is None
    assert signed_out["sharing_owner_failure"] == "NOT_SIGNED_IN"
    assert unlinked["sharing_owner_absence"] is None
    assert unlinked["sharing_owner_failure"] == "NOT_LINKED"


def test_options_data_carries_what_the_panel_refuses_a_grant_by(tmp_path: Path) -> None:
    # The share panel refuses an entry before it becomes a row, so it needs the
    # public-provider list and the granter's own address.
    client = _client_for_owner_account(tmp_path, "owner@example.com")

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    assert response.status_code == 200
    data = json.loads(response.get_data(as_text=True))
    assert "gmail.com" in data["public_email_domains"]
    assert "example.com" not in data["public_email_domains"]
    # Sorted, so a diff of the payload is stable.
    assert data["public_email_domains"] == sorted(data["public_email_domains"])
    assert data["account_email"] == "owner@example.com"
    # A domain grant may only name the granter's own domain.
    assert data["grantable_email_domain"] == "example.com"


def test_options_data_advertises_no_grantable_domain_for_a_public_provider_account(tmp_path: Path) -> None:
    # A public provider's domain can never be granted, so the panel must not
    # offer it as the one domain the account may grant.
    client = _client_for_owner_account(tmp_path, "owner@gmail.com")

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    assert response.status_code == 200
    data = json.loads(response.get_data(as_text=True))
    assert data["account_email"] == "owner@gmail.com"
    assert data["grantable_email_domain"] == ""


def test_options_data_flags_stale_and_leased_workspaces(tmp_path: Path) -> None:
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={_AGENT_ID: {}},
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(agent_name="leased", host_id=_HOST_ID, provider_name="imbue_cloud_alice")
        },
        error_type_by_provider={"imbue_cloud_alice": "ImbueCloudUnreachableError"},
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    data = json.loads(response.get_data(as_text=True))
    assert data["is_stale"] is True
    # Discovery failed for a reason other than a lapsed sign-in.
    assert data["is_provider_signed_out"] is False
    # No linked account and no signed-in account's provider hosts it: the owner is not known.
    assert data["leased_owner_email"] == ""
    assert data["is_account_owned_provider"] is True
    # No stored color label: the default is reported.
    assert data["color"] == DEFAULT_WORKSPACE_COLOR


@pytest.mark.parametrize("error_type_name", [ImbueCloudSessionExpiredError.__name__, ImbueCloudAuthError.__name__])
def test_options_data_tells_an_expired_imbue_cloud_sign_in_apart(tmp_path: Path, error_type_name: str) -> None:
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={_AGENT_ID: {}},
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(agent_name="leased", host_id=_HOST_ID, provider_name="imbue_cloud_alice")
        },
        error_type_by_provider={"imbue_cloud_alice": error_type_name},
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    data = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/options").get_data(as_text=True))

    assert data["is_stale"] is True
    assert data["is_provider_signed_out"] is True


def _leased_machine_options_data(
    tmp_path: Path,
    hosting_user_id: str,
    cli: FakeImbueCloudCli,
    session_store: MultiAccountSessionStore,
    provider_name: str | None = None,
    connection_store: ConnectionStore | None = None,
) -> dict[str, Any]:
    """The options data for a machine on ``provider_name`` (default: ``hosting_user_id``'s Imbue Cloud instance)."""
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={_AGENT_ID: {}},
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(
                agent_name="leased",
                host_id=_HOST_ID,
                provider_name=provider_name or imbue_cloud_provider_name_for_user(hosting_user_id),
            )
        },
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=resolver,
        imbue_cloud_cli=cli,
        session_store=session_store,
        connection_store=connection_store,
    )
    return json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/options").get_data(as_text=True))


def test_options_data_names_a_leased_machines_owner_from_its_provider_when_it_has_no_link(tmp_path: Path) -> None:
    """The owner line a leased machine shows needs no association record: the provider instance
    it runs under is the one Imbue Studio registered for its account."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-bob", email="bob@example.com")
    cli.add_account(user_id="user-alice", email="alice@example.com")
    session_store = make_session_store_for_test(tmp_path / "session-store", cli)

    data = _leased_machine_options_data(tmp_path, "user-alice", cli, session_store)
    assert data["current_account"] is None
    assert data["leased_owner_email"] == "alice@example.com"


def test_options_data_names_the_owner_of_a_machine_on_an_account_owned_connection(tmp_path: Path) -> None:
    """A machine on a connection instance belongs to the signed-in account that owns the connection."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-bob", email="bob@example.com")
    cli.add_account(user_id="user-alice", email="alice@example.com")
    session_store = make_session_store_for_test(tmp_path / "session-store", cli)
    connection_store = make_connection_store_for_test(tmp_path / "connections", cli)
    unlock_account_with_master_password_for_test(connection_store.paths, "user-alice")
    connection_id = add_modal_connection_for_test(connection_store, "user-alice", "team modal")
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)

    data = _leased_machine_options_data(
        tmp_path, "user-bob", cli, session_store, provider_name=instance_name, connection_store=connection_store
    )
    assert data["current_account"] is None
    assert data["leased_owner_email"] == "alice@example.com"
    assert data["is_account_owned_provider"] is True


def test_options_data_names_a_leased_machines_linked_account_as_its_owner(tmp_path: Path) -> None:
    """A stored account link names the owner even when another signed-in account's provider matches."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-owner", email="owner@example.com")
    cli.add_account(user_id="user-other", email="other@example.com")
    session_store = make_session_store_for_test(tmp_path / "session-store", cli)
    session_store.associate_created_workspace(
        user_id="user-owner", agent_id=_AGENT_ID, host_id=_HOST_ID, display_name="", color=None, is_cloud_row=True
    )

    data = _leased_machine_options_data(tmp_path, "user-other", cli, session_store)
    assert data["leased_owner_email"] == "owner@example.com"


def test_options_data_serves_only_gate_passing_app_icons(tmp_path: Path) -> None:
    # The icons are workspace-authored markup headed for the trusted shell's
    # DOM: only well-shaped, non-executable svg reaches the payload, and only
    # for the rendered app targets.
    good_icon = '<svg viewBox="0 0 24 24"><path d="M2 2h20"/></svg>'
    base = _seeded_resolver()
    resolver = base.model_copy_update(
        to_update(
            base.field_ref().icons_by_agent_id,
            {
                _AGENT_ID: {
                    "web": good_icon,
                    "terminal": good_icon,
                    "system_interface": '<svg onload="x()"></svg>',
                }
            },
        )
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    data = json.loads(response.get_data(as_text=True))
    # system_interface's markup fails the gate; the terminal, a system app, is
    # still listed, so its icon is served beside web's.
    assert data["service_icons"] == {"web": good_icon, "terminal": good_icon}


def test_options_data_share_targets_follow_the_workspaces_announced_share_kinds(tmp_path: Path) -> None:
    # An announcement decides over the legacy name lists, whichever way it goes.
    base = _seeded_resolver()
    share_kinds = {
        "web": ServiceShareKind.SYSTEM,
        "terminal": ServiceShareKind.APP,
        "bad_name": ServiceShareKind.INTERNAL,
    }
    resolver = base.model_copy_update(to_update(base.field_ref().share_kinds_by_agent_id, {_AGENT_ID: share_kinds}))
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/options")

    data = json.loads(response.get_data(as_text=True))
    assert data["app_services"] == ["terminal"]
    assert data["system_services"] == ["web"]
    assert data["service_labels"] == {"web": "web-r4nd", "system_interface": "shell-r4nd"}


def test_accepted_service_icon_refuses_anything_executable() -> None:
    good = '<svg viewBox="0 0 24 24"><path d="M2 2h20"/></svg>'
    assert accepted_service_icon(good) == good
    assert accepted_service_icon("  " + good + "  ") == good
    assert accepted_service_icon("") == ""
    assert accepted_service_icon("not an svg") == ""
    assert accepted_service_icon('<div><svg viewBox="0 0 24 24"></svg></div>') == ""
    assert accepted_service_icon('<svg onload="x()"></svg>') == ""
    assert accepted_service_icon("<svg><script>1</script></svg>") == ""
    assert accepted_service_icon('<svg><a href="javascript:alert(1)">x</a></svg>') == ""
    assert accepted_service_icon("<svg><style>svg{}</style></svg>") == ""
    assert accepted_service_icon("<svg><foreignObject/></svg>") == ""
    assert accepted_service_icon("<svg>" + "a" * 16400 + "</svg>") == ""


def test_workspace_host_coordinate_prefers_discovery() -> None:
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={},
        display_info_by_agent_id={_AGENT_ID: AgentDisplayInfo(agent_name="sunny", host_id=_HOST_ID)},
    )
    assert _workspace_host_coordinate_for_options(resolver, None, _AGENT_ID) == _HOST_ID


def test_workspace_host_coordinate_empty_for_undiscovered_agent_without_records() -> None:
    resolver = _OptionsSeededResolver(url_by_agent_and_service={})
    assert _workspace_host_coordinate_for_options(resolver, None, _AGENT_ID) == ""


def test_workspace_host_coordinate_ignores_non_host_shaped_coordinates() -> None:
    # A local workspace's coordinate is not a host-<hex> id; the sharing API
    # has nothing to key by, so the pane must get '' rather than 'localhost'.
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={},
        display_info_by_agent_id={_AGENT_ID: AgentDisplayInfo(agent_name="sunny", host_id="localhost")},
    )
    assert _workspace_host_coordinate_for_options(resolver, None, _AGENT_ID) == ""


def test_machine_size_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=False, backend_resolver=_seeded_resolver()
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size")

    assert response.status_code == 401


def test_machine_size_rejects_malformed_agent_ids(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=_seeded_resolver()
    )

    response = client.get("/ui/api/workspaces/not-an-agent-id/machine-size")

    assert response.status_code == 404


@pytest.mark.witnesses(
    "machine-size.unknown-size-named", partial="the page's rendering is covered by the frontend tests"
)
def test_machine_size_is_unavailable_when_discovery_recorded_no_size(tmp_path: Path) -> None:
    # The seeded resolver carries no size for the workspace's host, so the
    # section says the machine does not report one.
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=_seeded_resolver()
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size")

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["is_available"] is False
    assert body["is_read_failed"] is False
    assert body["memory_gb"] is None


@pytest.mark.witnesses("machine-size.recorded-size-shown")
@pytest.mark.parametrize(
    ("provider_name", "is_resizable", "is_disk_resizable"),
    [("docker", True, False), ("lima", True, True), ("modal", False, False), ("aws_" + "0" * 32, False, False)],
)
def test_machine_size_reports_the_size_discovery_recorded_for_any_provider(
    tmp_path: Path, provider_name: str, is_resizable: bool, is_disk_resizable: bool
) -> None:
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={_AGENT_ID: {}},
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(agent_name="sized", host_id=_HOST_ID, provider_name=provider_name)
        },
        host_size_by_host_id={_HOST_ID: DiscoveredHostSize(cpu_count=4, memory_gb=8.0, disk_gb=100.0)},
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, backend_resolver=resolver
    )

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size")

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["is_available"] is True
    assert body["cpu_count"] == 4
    assert body["memory_gb"] == 8.0
    assert body["disk_gb"] == 100.0
    assert body["is_resizable"] is is_resizable
    assert body["is_disk_resizable"] is is_disk_resizable
    # This app answers the size itself: the page is sent nowhere else for it.
    assert body["connector_machine"] is None
    assert body["is_restart_in_progress"] is False


_OWNER_USER_ID = "33333333-3333-3333-3333-333333333333"


def _leased_machine_size_client(tmp_path: Path, is_linked_to_account: bool) -> FlaskClient:
    """A client whose one workspace is a leased Imbue Cloud machine, linked to ``owner@example.com`` or to nobody."""
    resolver = _OptionsSeededResolver(
        url_by_agent_and_service={_AGENT_ID: {}},
        display_info_by_agent_id={
            _AGENT_ID: AgentDisplayInfo(agent_name="leased", host_id=_HOST_ID, provider_name="imbue_cloud_alice")
        },
    )
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    cli.add_account(user_id=_OWNER_USER_ID, email="owner@example.com")
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    if is_linked_to_account:
        session_store.associate_created_workspace(
            user_id=_OWNER_USER_ID,
            agent_id=_AGENT_ID,
            host_id=_HOST_ID,
            display_name="",
            color=None,
            is_cloud_row=False,
        )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=resolver,
        imbue_cloud_cli=cli,
        session_store=session_store,
    )
    return client


@pytest.mark.witnesses(
    "machine-size.imbue-cloud-size-and-pending-change",
    partial="this app only names whom the page asks; the read from the connector is covered by the frontend tests",
)
def test_machine_size_names_whom_the_page_asks_the_connector_as_for_a_leased_machine(tmp_path: Path) -> None:
    client = _leased_machine_size_client(tmp_path, is_linked_to_account=True)

    response = client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size")

    assert response.status_code == 200
    body = json.loads(response.data)
    # The connector is asked as the associated account, about the machine's
    # host coordinate (not the agent id), and this app answers no size itself.
    assert body["connector_machine"] == {"account_id": _OWNER_USER_ID, "host_id": _HOST_ID}
    assert body["is_available"] is False
    assert body["is_read_failed"] is False
    assert body["memory_gb"] is None


@pytest.mark.witnesses(
    "machine-size.unread-size-named", partial="the page's rendering is covered by the frontend tests"
)
def test_machine_size_says_a_leased_machines_size_could_not_be_read_with_no_account_to_ask_as(tmp_path: Path) -> None:
    # A leased machine always has a size, so with nobody to ask the connector
    # as the page is told the size could not be read, not that the machine
    # reports none.
    client = _leased_machine_size_client(tmp_path, is_linked_to_account=False)

    body = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size").data)

    assert body["is_available"] is False
    assert body["is_read_failed"] is True
    assert body["connector_machine"] is None


def test_machine_size_reports_the_restart_this_app_is_running(tmp_path: Path) -> None:
    """A host recovery under way is reported so the page offers no second restart until it ends."""
    client = _leased_machine_size_client(tmp_path, is_linked_to_account=True)
    registry = get_state(client.application).workspace_operation_registry

    before = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size").data)
    assert before["is_restart_in_progress"] is False

    registry.start(AgentId(_AGENT_ID), WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    during = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size").data)
    assert during["is_restart_in_progress"] is True

    registry.complete(AgentId(_AGENT_ID))
    after = json.loads(client.get(f"/ui/api/workspaces/{_AGENT_ID}/machine-size").data)
    assert after["is_restart_in_progress"] is False

    # A size that cannot be shown still answers it: the page follows the
    # answer to know when a restart it dispatched is over.
    unknown_agent_id = "agent-" + "b" * 32
    registry.start(AgentId(unknown_agent_id), WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    unavailable = json.loads(client.get(f"/ui/api/workspaces/{unknown_agent_id}/machine-size").data)
    assert unavailable["is_available"] is False
    assert unavailable["is_restart_in_progress"] is True


class _HostStateResolver(StaticBackendResolver):
    """Static resolver whose one workspace's host is in a known state."""

    host_state: HostState = Field(frozen=True)

    def list_active_workspace_host_states(self) -> Mapping[AgentId, HostState | None]:
        return {agent_id: self.host_state for agent_id in self.list_active_workspace_ids()}


def _timezone_client(
    tmp_path: Path, caller: RecordingMngrCaller, resolver: StaticBackendResolver | None = None
) -> FlaskClient:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=resolver or StaticBackendResolver(url_by_agent_and_service={_AGENT_ID: {}}),
        mngr_caller=caller,
    )
    return client


def _read_timezone(
    tmp_path: Path, caller: RecordingMngrCaller, resolver: StaticBackendResolver | None = None
) -> dict[str, Any]:
    return json.loads(
        _timezone_client(tmp_path, caller, resolver).get(f"/ui/api/workspaces/{_AGENT_ID}/timezone").data
    )


def test_workspace_timezone_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=False, backend_resolver=StaticBackendResolver(url_by_agent_and_service={})
    )

    assert client.get(f"/ui/api/workspaces/{_AGENT_ID}/timezone").status_code == 401


def test_workspace_timezone_offers_a_switch_when_an_inherited_zone_differs_from_this_computers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    caller = RecordingMngrCaller(result=timezone_program_answer())

    body = _read_timezone(tmp_path, caller)

    assert body["is_available"] is True
    assert body["timezone"] == "Asia/Tokyo"
    assert body["computer_timezone"] == "America/New_York"
    assert body["is_different_from_computer"] is True
    assert body["is_switch_offered"] is True
    assert body["timezone_name"] == "Tokyo, Seoul"
    assert body["computer_timezone_name"] == "Eastern Time — New York, Toronto"
    assert body["selected_timezone_choice"] == "Asia/Tokyo"
    assert {"zone": "Asia/Tokyo", "label": "(UTC+09:00) Tokyo, Seoul"} in body["timezone_choices"]
    assert "--no-start" in caller.calls[0]


def test_workspace_timezone_offers_nothing_for_a_zone_the_user_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    caller = RecordingMngrCaller(result=timezone_program_answer(is_chosen_by_user=True))

    body = _read_timezone(tmp_path, caller)

    assert body["is_chosen_by_user"] is True
    assert body["is_different_from_computer"] is True
    assert body["is_switch_offered"] is False


def test_workspace_timezone_offers_nothing_when_the_clocks_agree_under_another_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Calcutta")
    caller = RecordingMngrCaller(result=timezone_program_answer(timezone="Asia/Kolkata"))

    body = _read_timezone(tmp_path, caller)

    assert body["is_different_from_computer"] is False
    assert body["is_switch_offered"] is False


def test_workspace_timezone_does_not_exec_into_a_stopped_workspace(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=timezone_program_answer())
    resolver = _HostStateResolver(url_by_agent_and_service={_AGENT_ID: {}}, host_state=HostState.STOPPED)

    body = _read_timezone(tmp_path, caller, resolver)

    assert body["is_available"] is False
    assert body["is_switch_offered"] is False
    assert caller.calls == []


def test_workspace_timezone_is_unknown_for_a_workspace_the_app_does_not_know(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=timezone_program_answer())

    response = _timezone_client(tmp_path, caller).get(f"/ui/api/workspaces/agent-{'b' * 32}/timezone")

    assert response.status_code == 404
    assert caller.calls == []
