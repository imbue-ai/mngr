import json
from datetime import datetime
from datetime import timezone
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from pydantic import AnyUrl

from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.host_timezone import read_host_timezone
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import WorkspaceAutoUpdateMode
from imbue.minds.desktop_client.minds_config import WorkspaceAutoUpdateOverride
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_held_settings import HeldSettingsSource
from imbue.minds.desktop_client.ui_api_held_settings import build_initial_data_for_create
from imbue.minds.desktop_client.ui_api_held_settings import held_settings_fingerprint
from imbue.minds.desktop_client.update_channel import UPDATE_CHANNEL_FILENAME
from imbue.minds.desktop_client.workspace_initial_data import InitialDataUpdateSettings
from imbue.minds.desktop_client.workspace_initial_data import initial_data_document
from imbue.minds.desktop_client.workspace_profile_writer import SNAPSHOT_FORMAT
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.primitives import BackupProvider
from imbue.mngr.primitives import AgentId

_DEVICE_ID = "device-under-test"
_ACCOUNT_USER_ID = "user-7c4d"
_FEED_CONFIG = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.example.com"),
    litellm_proxy_url=AnyUrl("https://llm.example.com"),
    update_feed_base_url=AnyUrl("https://updates.example.com"),
)
_NO_FEED_CONFIG = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.example.com"),
    litellm_proxy_url=AnyUrl("https://llm.example.com"),
)


def _client(
    tmp_path: Path,
    is_authenticated: bool = True,
    backend_resolver: BackendResolverInterface | None = None,
    **create_kwargs: object,
) -> FlaskClient:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=is_authenticated,
        backend_resolver=backend_resolver,
        device_id=_DEVICE_ID,
        **create_kwargs,
    )
    return client


def _held_settings(client: FlaskClient, agent_id: AgentId) -> dict[str, object]:
    response = client.get(f"/ui/api/workspaces/{agent_id}/held-settings")
    assert response.status_code == 200, response.get_data(as_text=True)
    return json.loads(response.get_data(as_text=True))


def test_the_source_is_the_owning_accounts_settings_and_this_apps_channel_and_feed(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    minds_config.data_dir.mkdir(parents=True)
    (minds_config.data_dir / UPDATE_CHANNEL_FILENAME).write_text(json.dumps({"channel": "beta"}))
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.apply_settings_values(
        "local",
        {
            "auto_update_workspaces": True,
            "update_window_start_hour": 21,
            "update_window_end_hour": 23,
            "keybindings": {"chat": {"send": ["ctrl+enter"]}},
        },
    )
    client = _client(
        tmp_path, minds_config=minds_config, account_settings_store=settings_store, client_env_config=_FEED_CONFIG
    )

    source = _held_settings(client, agent_id)

    snapshot = source.pop("profile_snapshot")
    assert isinstance(snapshot, dict)
    written_at = snapshot.pop("written_at")
    assert isinstance(written_at, str) and written_at.endswith("+00:00")
    assert snapshot == {
        "snapshot_format": SNAPSHOT_FORMAT,
        "account_id": "local",
        "owner_user_id": "local",
        "written_by": _DEVICE_ID,
        "keybindings": {"chat": {"send": ["ctrl+enter"]}},
    }
    assert source == {
        "channel": "beta",
        # The base as the workspace joins a channel's file onto it, with no trailing slash.
        "feed_base_url": "https://updates.example.com",
        "is_auto_update_enabled": True,
        "window_start_hour": 21,
        "window_end_hour": 23,
        "own_auto_update": None,
        "own_window_start_hour": None,
        "own_window_end_hour": None,
    }


def test_a_workspace_of_a_signed_in_account_is_given_that_accounts_settings(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    other_agent_id = AgentId.generate()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="ws"))
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(_ACCOUNT_USER_ID, "owner@example.com")
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    session_store.associate_workspace(_ACCOUNT_USER_ID, str(agent_id), resolver)
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.apply_settings_values(_ACCOUNT_USER_ID, {"auto_update_workspaces": True})
    settings_store.apply_settings_values("local", {"auto_update_workspaces": False})
    client = _client(
        tmp_path, backend_resolver=resolver, session_store=session_store, account_settings_store=settings_store
    )

    owned = _held_settings(client, agent_id)
    unassociated = _held_settings(client, other_agent_id)

    assert owned["is_auto_update_enabled"] is True
    assert isinstance(owned["profile_snapshot"], dict)
    assert owned["profile_snapshot"]["account_id"] == _ACCOUNT_USER_ID
    assert owned["profile_snapshot"]["owner_user_id"] == _ACCOUNT_USER_ID
    # A workspace associated with no account belongs to the device.
    assert unassociated["is_auto_update_enabled"] is False
    assert isinstance(unassociated["profile_snapshot"], dict)
    assert unassociated["profile_snapshot"]["account_id"] == "local"


def test_a_tier_that_publishes_no_feed_names_none_and_is_on_stable_whatever_the_shell_recorded(
    tmp_path: Path,
) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    minds_config.data_dir.mkdir(parents=True)
    (minds_config.data_dir / UPDATE_CHANNEL_FILENAME).write_text(json.dumps({"channel": "alpha"}))
    client = _client(tmp_path, minds_config=minds_config, client_env_config=_NO_FEED_CONFIG)

    source = _held_settings(client, AgentId.generate())

    assert (source["channel"], source["feed_base_url"]) == ("stable", "")


# this tests: IF the tier's feed address is not an http or https address, which a workspace refuses
# THEN: a workspace is handed no feed, by a window that writes its settings and by a create alike, and an http
# or https address is handed as the base a workspace joins a file's name onto
@pytest.mark.parametrize(
    ("configured_feed", "expected_feed_base_url"),
    [
        ("ftp://updates.example.com/releases", ""),
        ("file:///srv/updates", ""),
        ("s3://updates-bucket/releases", ""),
        ("http://updates.example.com/releases/", "http://updates.example.com/releases"),
        ("https://updates.example.com", "https://updates.example.com"),
    ],
)
def test_a_workspace_is_handed_the_tiers_feed_only_where_it_is_an_http_address(
    tmp_path: Path, configured_feed: str, expected_feed_base_url: str
) -> None:
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        device_id=_DEVICE_ID,
        client_env_config=ClientEnvConfig(
            connector_url=AnyUrl("https://connector.example.com"),
            litellm_proxy_url=AnyUrl("https://llm.example.com"),
            update_feed_base_url=AnyUrl(configured_feed),
        ),
    )

    source = _held_settings(client, AgentId.generate())
    initial_data = build_initial_data_for_create(get_state(app), "", None, datetime(2026, 10, 28, tzinfo=timezone.utc))

    assert source["feed_base_url"] == expected_feed_base_url
    assert initial_data.update_settings is not None
    assert initial_data.update_settings.feed_base_url == expected_feed_base_url


def test_an_app_with_no_configuration_answers_the_declared_defaults(tmp_path: Path) -> None:
    source = _held_settings(_client(tmp_path), AgentId.generate())

    assert (source["channel"], source["feed_base_url"], source["own_auto_update"]) == ("stable", "", None)
    assert source["is_auto_update_enabled"] is False
    assert source["window_start_hour"] != source["window_end_hour"]


@pytest.mark.parametrize(
    ("override", "expected_own_auto_update", "expected_own_window"),
    [
        (WorkspaceAutoUpdateOverride(mode=WorkspaceAutoUpdateMode.MANUAL), False, (None, None)),
        (WorkspaceAutoUpdateOverride(mode=WorkspaceAutoUpdateMode.CUSTOM_WINDOW, window=(1, 4)), True, (1, 4)),
    ],
    ids=["never", "auto"],
)
def test_the_workspaces_own_setting_in_this_apps_configuration_is_answered_apart_from_the_accounts(
    tmp_path: Path,
    override: WorkspaceAutoUpdateOverride,
    expected_own_auto_update: bool,
    expected_own_window: tuple[int | None, int | None],
) -> None:
    agent_id = AgentId.generate()
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    minds_config.set_workspace_auto_update_override(str(agent_id), override)
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.apply_settings_values(
        "local", {"auto_update_workspaces": False, "update_window_start_hour": 21, "update_window_end_hour": 23}
    )
    client = _client(tmp_path, minds_config=minds_config, account_settings_store=settings_store)

    source = _held_settings(client, agent_id)
    other = _held_settings(client, AgentId.generate())

    assert source["own_auto_update"] is expected_own_auto_update
    assert (source["own_window_start_hour"], source["own_window_end_hour"]) == expected_own_window
    # The switch and the window stay the account's: the workspace's own answer does not fold into them.
    assert (source["is_auto_update_enabled"], source["window_start_hour"], source["window_end_hour"]) == (
        False,
        21,
        23,
    )
    assert other["own_auto_update"] is None
    assert (other["own_window_start_hour"], other["own_window_end_hour"]) == (None, None)


def test_the_source_is_refused_without_a_session_and_absent_for_an_id_that_is_no_workspace_id(tmp_path: Path) -> None:
    unauthenticated = _client(tmp_path, is_authenticated=False).get(
        f"/ui/api/workspaces/{AgentId.generate()}/held-settings"
    )
    malformed = _client(tmp_path / "other").get("/ui/api/workspaces/not-an-id/held-settings")

    assert unauthenticated.status_code == 401
    assert malformed.status_code == 404


def _source(written_at: str, keybindings: dict[str, object], is_auto_update_enabled: bool) -> HeldSettingsSource:
    return HeldSettingsSource(
        profile_snapshot={"snapshot_format": SNAPSHOT_FORMAT, "written_at": written_at, "keybindings": keybindings},
        channel="stable",
        feed_base_url="",
        is_auto_update_enabled=is_auto_update_enabled,
        window_start_hour=2,
        window_end_hour=5,
        own_auto_update=None,
        own_window_start_hour=None,
        own_window_end_hour=None,
    )


def test_the_fingerprint_moves_with_what_a_workspace_should_hold_and_not_with_when_it_was_written() -> None:
    fingerprint = held_settings_fingerprint(_source("2026-01-01T00:00:00+00:00", {}, True))

    assert held_settings_fingerprint(_source("2026-06-01T00:00:00+00:00", {}, True)) == fingerprint
    assert held_settings_fingerprint(_source("2026-01-01T00:00:00+00:00", {}, False)) != fingerprint
    rebound = _source("2026-01-01T00:00:00+00:00", {"chat": {"send": ["ctrl+enter"]}}, True)
    assert held_settings_fingerprint(rebound) != fingerprint


# this tests: IF a workspace is created under an account
# THEN: its initial data carries what a window would write into a workspace of that account when it opens it (the
# account's snapshot, this app's channel and feed, the account's update settings), so nothing waits for a window
def test_a_create_is_handed_the_settings_a_window_would_write_for_the_same_account(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    minds_config.data_dir.mkdir(parents=True)
    (minds_config.data_dir / UPDATE_CHANNEL_FILENAME).write_text(json.dumps({"channel": "beta"}))
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.apply_settings_values(
        _ACCOUNT_USER_ID,
        {
            "auto_update_workspaces": True,
            "update_window_start_hour": 21,
            "update_window_end_hour": 23,
            "keybindings": {"chat": {"send": ["ctrl+enter"]}},
        },
    )
    _client_under_test, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        device_id=_DEVICE_ID,
        minds_config=minds_config,
        account_settings_store=settings_store,
        client_env_config=_FEED_CONFIG,
    )
    written_at = datetime(2026, 10, 28, tzinfo=timezone.utc)

    initial_data = build_initial_data_for_create(
        get_state(app),
        _ACCOUNT_USER_ID,
        BackupSetupRequest(backup_provider=BackupProvider.IMBUE_CLOUD, account_email="owner@example.com"),
        written_at,
    )
    under_no_account = build_initial_data_for_create(get_state(app), "", None, written_at)

    assert initial_data.profile == {
        "snapshot_format": SNAPSHOT_FORMAT,
        "account_id": _ACCOUNT_USER_ID,
        "owner_user_id": _ACCOUNT_USER_ID,
        "written_at": "2026-10-28T00:00:00+00:00",
        "written_by": _DEVICE_ID,
        "keybindings": {"chat": {"send": ["ctrl+enter"]}},
    }
    assert initial_data.update_settings == InitialDataUpdateSettings(
        channel="beta",
        feed_base_url="https://updates.example.com",
        is_auto_update_enabled=True,
        window_start_hour=21,
        window_end_hour=23,
    )
    assert initial_data.backups is not None
    assert initial_data.backups.destination is WorkspaceBackupDestination.IMBUE_CLOUD
    # The timezone is this computer's, where it can be told: a workspace is never handed a zone that is not one.
    assert initial_data.timezone is None or initial_data.timezone.zone == read_host_timezone()
    # A workspace under no account belongs to the device, and a create that made no backup choice names none.
    assert under_no_account.profile is not None and under_no_account.profile["account_id"] == "local"
    assert under_no_account.backups is None


def test_a_create_is_handed_no_update_settings_when_the_accounts_window_has_no_length(tmp_path: Path) -> None:
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.apply_settings_values(
        _ACCOUNT_USER_ID, {"update_window_start_hour": 4, "update_window_end_hour": 4}
    )
    _client_under_test, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        device_id=_DEVICE_ID,
        account_settings_store=settings_store,
        client_env_config=_FEED_CONFIG,
    )

    initial_data = build_initial_data_for_create(
        get_state(app), _ACCOUNT_USER_ID, None, datetime(2026, 10, 28, tzinfo=timezone.utc)
    )

    assert initial_data.update_settings is None
    assert "update_settings" not in initial_data_document(initial_data)
    assert initial_data.profile is not None and initial_data.profile["account_id"] == _ACCOUNT_USER_ID
