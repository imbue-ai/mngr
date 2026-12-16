import json
import sys
from pathlib import Path
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient
from pydantic import AnyUrl

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.sentry.core import fixup_release_id
from imbue.minds.build_info import resolve_git_sha
from imbue.minds.build_info import resolve_release_id
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.backup_trim import BackupTrimState
from imbue.minds.desktop_client.backup_trim import BackupTrimStatus
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudAuthAccount
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.minds_config import AutoUpdatePromptDecision
from imbue.minds.desktop_client.minds_config import DEFAULT_UPDATE_WINDOW
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import NotificationStyle
from imbue.minds.desktop_client.mock_sign_in_browser_test import RecordingSignInBrowsers
from imbue.minds.desktop_client.sign_in_browser import InstalledBrowser
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import RecordingNotificationDispatcher
from imbue.minds.desktop_client.testing import WriteCountingMindsConfig
from imbue.minds.desktop_client.testing import await_ui_channel_frame
from imbue.minds.desktop_client.testing import drain_ui_channel_frames
from imbue.minds.desktop_client.testing import register_ui_window
from imbue.minds.desktop_client.testing import running_ui_publisher
from imbue.minds.desktop_client.ui_api_settings import compute_error_reporting_version
from imbue.minds.desktop_client.ui_api_settings import compute_notification_style_version
from imbue.minds.desktop_client.ui_api_settings import compute_remote_execution_version
from imbue.minds.desktop_client.ui_api_settings import is_full_disk_access_needed
from imbue.minds.utils.sentry.core import latchkey_forward_sentry_consent_path
from imbue.minds.utils.sentry.core import resolve_anonymous_user_id
from imbue.minds.utils.sentry.core import resolve_sentry_environment
from imbue.minds.utils.sentry.frontend import frontend_sentry_dsn_for_environment
from imbue.mngr_latchkey.core import BROWSER_STATE_FILENAME
from imbue.mngr_latchkey.core import ChromeImportOutcome
from imbue.mngr_latchkey.core import LatchkeyErrorCode
from imbue.mngr_latchkey.testing import FakeLatchkey


def _build_settings_client(
    tmp_path: Path, **create_kwargs: Any
) -> tuple[FlaskClient, MindsConfig, AccountSettingsStore]:
    """An authenticated client over a fresh config store and settings-record store (both under tmp_path/config)."""
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    settings_store = AccountSettingsStore(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        account_settings_store=settings_store,
        **create_kwargs,
    )
    return client, minds_config, settings_store


def test_settings_overview_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    response = client.get("/ui/api/settings")

    assert response.status_code == 401


def test_error_reporting_write_round_trips_with_the_served_version(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    served_version = json.loads(client.get("/ui/api/settings").data)["version"]

    response = client.post(
        "/ui/api/settings/error-reporting",
        json={"report_unexpected_errors": False},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 200
    assert json.loads(response.data)["version"] == compute_error_reporting_version(False)
    assert minds_config.get_report_unexpected_errors() is False
    # The write must reach the detached latchkey forward daemon's live consent
    # file too, so the opt-out takes effect without an app restart.
    consent_path = latchkey_forward_sentry_consent_path(minds_config.data_dir)
    assert json.loads(consent_path.read_text())["report_unexpected_errors"] is False


def test_error_reporting_read_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    assert client.get("/ui/api/error-reporting").status_code == 401


def test_error_reporting_read_answers_the_setting_and_where_the_page_reports(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )

    response = client.get("/ui/api/error-reporting")

    assert response.status_code == 200
    environment = resolve_sentry_environment()
    assert json.loads(response.data) == {
        "is_enabled": True,
        "dsn": frontend_sentry_dsn_for_environment(environment),
        "environment": environment.value,
        "release": fixup_release_id(resolve_release_id()),
        "git_sha": resolve_git_sha(),
        "anonymous_user_id": resolve_anonymous_user_id(minds_config.data_dir),
    }
    # The page asks before each report, and must be answered by the backend each time.
    assert response.headers["Cache-Control"] == "no-store"


def test_error_reporting_read_follows_the_setting_as_it_changes(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )

    def is_enabled() -> bool:
        return json.loads(client.get("/ui/api/error-reporting").data)["is_enabled"]

    assert is_enabled() is True
    minds_config.set_report_unexpected_errors(False)
    assert is_enabled() is False
    minds_config.set_report_unexpected_errors(True)
    assert is_enabled() is True


def test_error_reporting_read_without_a_minds_config_is_rejected_with_503(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    assert client.get("/ui/api/error-reporting").status_code == 503


def test_update_window_write_round_trips_onto_the_overview(tmp_path: Path) -> None:
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)
    overview = json.loads(client.get("/ui/api/settings").data)
    assert (overview["update_window_start_hour"], overview["update_window_end_hour"]) == (DEFAULT_UPDATE_WINDOW)

    response = client.put("/ui/api/settings/local", json={"update_window_start_hour": 23, "update_window_end_hour": 3})

    assert response.status_code == 200
    echoed = json.loads(response.data)
    assert (echoed["update_window_start_hour"], echoed["update_window_end_hour"]) == (23, 3)
    # A fresh store over the same directory reads the persisted record.
    relaunched = AccountSettingsStore(data_dir=tmp_path / "config").read_settings("local")
    assert (relaunched.update_window_start_hour, relaunched.update_window_end_hour) == (23, 3)
    reread = json.loads(client.get("/ui/api/settings").data)
    assert (reread["update_window_start_hour"], reread["update_window_end_hour"]) == (23, 3)


def test_auto_update_is_off_until_chosen_and_the_toggle_round_trips(tmp_path: Path) -> None:
    client, _minds_config, settings_store = _build_settings_client(tmp_path)
    overview = json.loads(client.get("/ui/api/settings").data)
    assert (overview["is_auto_update_enabled"], overview["auto_update_prompt_decision"]) == (False, None)

    turned_on = client.put("/ui/api/settings/local", json={"auto_update_workspaces": True})
    after_on = json.loads(client.get("/ui/api/settings").data)
    turned_off = client.put("/ui/api/settings/local", json={"auto_update_workspaces": False})

    assert (turned_on.status_code, turned_off.status_code) == (200, 200)
    assert after_on["is_auto_update_enabled"] is True
    assert settings_store.read_settings("local").auto_update_workspaces is False
    # The toggle is not the offer's answer: the offer can still be made.
    assert settings_store.read_settings("local").auto_update_prompt_decision is None


@pytest.mark.parametrize(
    ("decision", "is_enabled_after"),
    [(AutoUpdatePromptDecision.ACCEPTED, True), (AutoUpdatePromptDecision.DECLINED, False)],
)
def test_answering_the_auto_update_offer_is_remembered_and_accepting_turns_it_on(
    tmp_path: Path, decision: AutoUpdatePromptDecision, is_enabled_after: bool
) -> None:
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)

    body: dict[str, object] = {"auto_update_prompt_decision": str(decision)}
    # Accepting the offer turns auto-update on; the client sends both fields in one write.
    if decision is AutoUpdatePromptDecision.ACCEPTED:
        body["auto_update_workspaces"] = True
    response = client.put("/ui/api/settings/local", json=body)

    assert response.status_code == 200
    relaunched = AccountSettingsStore(data_dir=tmp_path / "config").read_settings("local")
    assert relaunched.auto_update_prompt_decision is decision
    assert relaunched.auto_update_workspaces is is_enabled_after
    assert json.loads(client.get("/ui/api/settings").data)["auto_update_prompt_decision"] == str(decision)


def test_accepting_the_auto_update_offer_saves_the_window_picked_in_it(tmp_path: Path) -> None:
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)

    response = client.put(
        "/ui/api/settings/local",
        json={
            "auto_update_prompt_decision": "accepted",
            "auto_update_workspaces": True,
            "update_window_start_hour": 23,
            "update_window_end_hour": 3,
        },
    )

    assert response.status_code == 200
    relaunched = AccountSettingsStore(data_dir=tmp_path / "config").read_settings("local")
    assert (relaunched.update_window_start_hour, relaunched.update_window_end_hour) == (23, 3)
    assert relaunched.auto_update_workspaces is True


def test_an_auto_update_answer_with_an_unusable_window_stores_nothing(tmp_path: Path) -> None:
    """An invalid field refuses the WHOLE partial write: no half-applied record."""
    client, _minds_config, settings_store = _build_settings_client(tmp_path)

    response = client.put(
        "/ui/api/settings/local",
        json={
            "auto_update_prompt_decision": "accepted",
            "auto_update_workspaces": True,
            "update_window_start_hour": 4,
            "update_window_end_hour": 4,
        },
    )

    assert response.status_code == 400
    stored = settings_store.read_settings("local")
    assert stored.auto_update_prompt_decision is None
    assert stored.auto_update_workspaces is False
    assert (stored.update_window_start_hour, stored.update_window_end_hour) == DEFAULT_UPDATE_WINDOW


def test_an_unknown_auto_update_answer_is_rejected_without_being_stored(tmp_path: Path) -> None:
    client, _minds_config, settings_store = _build_settings_client(tmp_path)

    response = client.put("/ui/api/settings/local", json={"auto_update_prompt_decision": "maybe"})

    assert response.status_code == 400
    assert settings_store.read_settings("local").auto_update_prompt_decision is None


_FIREFOX = InstalledBrowser(
    browser_id="/Applications/Firefox.app", label="Firefox", command_template="open -a /Applications/Firefox.app %s"
)
_CHROME = InstalledBrowser(
    browser_id="/Applications/Google Chrome.app",
    label="Google Chrome",
    command_template="open -a '/Applications/Google Chrome.app' %s",
)


def test_sign_in_browser_write_round_trips_onto_the_overview_and_back_to_the_default(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        sign_in_browsers=RecordingSignInBrowsers(browsers=(_FIREFOX, _CHROME)),
    )
    overview = json.loads(client.get("/ui/api/settings").data)
    assert overview["sign_in_browsers"] == [
        {"browser_id": "/Applications/Firefox.app", "label": "Firefox"},
        {"browser_id": "/Applications/Google Chrome.app", "label": "Google Chrome"},
    ]
    assert overview["sign_in_browser_id"] is None

    chosen = client.post("/ui/api/settings/sign-in-browser", json={"browser_id": "/Applications/Google Chrome.app"})

    assert chosen.status_code == 200
    assert json.loads(client.get("/ui/api/settings").data)["sign_in_browser_id"] == "/Applications/Google Chrome.app"
    assert client.post("/ui/api/settings/sign-in-browser", json={"browser_id": None}).status_code == 200
    assert minds_config.get_sign_in_browser_id() is None


def test_sign_in_browser_write_refuses_a_browser_that_is_not_installed(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        sign_in_browsers=RecordingSignInBrowsers(browsers=(_FIREFOX,)),
    )

    response = client.post("/ui/api/settings/sign-in-browser", json={"browser_id": "/Applications/Evil.app"})

    assert response.status_code == 400
    assert json.loads(response.data)["reason"] == "BROWSER_NOT_INSTALLED"
    assert minds_config.get_sign_in_browser_id() is None


def test_a_sign_in_browser_write_answers_json_when_the_config_file_cannot_be_written(tmp_path: Path) -> None:
    """A config file the write cannot go through answers a JSON 500 the settings page can read, not the
    plain-text catch-all."""
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    minds_config.data_dir.mkdir(parents=True)
    (minds_config.data_dir / "config.toml").write_text("this is [not toml")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        sign_in_browsers=RecordingSignInBrowsers(browsers=(_FIREFOX,)),
    )

    response = client.post("/ui/api/settings/sign-in-browser", json={"browser_id": "/Applications/Firefox.app"})

    assert response.status_code == 500
    assert response.mimetype == "application/json"
    assert "Failed to parse" in json.loads(response.data)["error"]


def test_an_account_settings_write_that_cannot_be_saved_answers_json(tmp_path: Path) -> None:
    """The window, the switch and the one-time offer show their own sentence, with this behind See details."""
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)
    # A directory where the record's file goes: the write cannot land, whoever runs the test.
    (tmp_path / "config" / "account_documents" / "settings" / "local.json").mkdir(parents=True)

    response = client.put("/ui/api/settings/local", json={"auto_update_workspaces": True})

    assert response.status_code == 500
    assert response.mimetype == "application/json"
    assert json.loads(response.data)["error"].startswith("Could not save your settings:")


def test_a_chosen_sign_in_browser_that_was_removed_reads_as_the_default(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    minds_config.set_sign_in_browser_id("/Applications/Google Chrome.app")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        sign_in_browsers=RecordingSignInBrowsers(browsers=(_FIREFOX,)),
    )

    assert json.loads(client.get("/ui/api/settings").data)["sign_in_browser_id"] is None


@pytest.mark.parametrize(
    "body",
    (
        {"update_window_start_hour": 2, "update_window_end_hour": 24},
        {"update_window_start_hour": -1, "update_window_end_hour": 5},
        {"update_window_start_hour": 3, "update_window_end_hour": 3},
        {"update_window_start_hour": 2},
        {"update_window_start_hour": 2, "update_window_end_hour": "midnight"},
    ),
    ids=["hour-too-high", "hour-negative", "empty-window", "half-a-window", "not-a-number"],
)
def test_an_unusable_update_window_is_rejected_without_being_stored(tmp_path: Path, body: dict[str, object]) -> None:
    client, _minds_config, settings_store = _build_settings_client(tmp_path)

    response = client.put("/ui/api/settings/local", json=body)

    assert response.status_code == 400
    stored = settings_store.read_settings("local")
    assert (stored.update_window_start_hour, stored.update_window_end_hour) == DEFAULT_UPDATE_WINDOW


def test_account_settings_routes_require_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    assert client.get("/ui/api/settings/local").status_code == 401
    assert (
        client.put(
            "/ui/api/settings/local", json={"update_window_start_hour": 1, "update_window_end_hour": 4}
        ).status_code
        == 401
    )


def test_each_account_id_reads_and_writes_its_own_record(tmp_path: Path) -> None:
    """Phase 3A: an account's write lands on its record alone; other accounts keep their defaults."""
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)

    put = client.put(
        "/ui/api/settings/3df53b67-59bc-4bcb-9219-e267ac80a470",
        json={"update_window_start_hour": 22, "update_window_end_hour": 6},
    )

    assert put.status_code == 200
    for_account = json.loads(client.get("/ui/api/settings/3df53b67-59bc-4bcb-9219-e267ac80a470").data)
    for_device = json.loads(client.get("/ui/api/settings/local").data)
    assert for_account == {
        "settings_format": 1,
        "update_window_start_hour": 22,
        "update_window_end_hour": 6,
        "auto_update_workspaces": False,
        "auto_update_prompt_decision": None,
        "notifications_enabled": True,
    }
    assert (for_device["update_window_start_hour"], for_device["update_window_end_hour"]) == DEFAULT_UPDATE_WINDOW


def test_settings_overview_resolves_the_account_parameter(tmp_path: Path) -> None:
    """The overview's account-keyed values are the named account's, so the page and its record agree."""
    client, _minds_config, settings_store = _build_settings_client(tmp_path)
    settings_store.apply_settings_values("3df53b67-59bc-4bcb-9219-e267ac80a470", {"auto_update_workspaces": True})

    for_account = json.loads(client.get("/ui/api/settings?account=3df53b67-59bc-4bcb-9219-e267ac80a470").data)
    for_device = json.loads(client.get("/ui/api/settings").data)

    assert for_account["is_auto_update_enabled"] is True
    assert for_device["is_auto_update_enabled"] is False


def test_settings_overview_refuses_a_malformed_account_parameter(tmp_path: Path) -> None:
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)

    assert client.get("/ui/api/settings?account=not%20an%20id").status_code == 400


def test_a_record_written_by_a_newer_app_refuses_writes_with_409_but_still_serves(tmp_path: Path) -> None:
    client, _minds_config, settings_store = _build_settings_client(tmp_path)
    settings_store.seed_if_absent("local", {"settings_format": 2, "auto_update_workspaces": True})

    served = client.get("/ui/api/settings/local")
    refused = client.put("/ui/api/settings/local", json={"notifications_enabled": False})

    assert served.status_code == 200
    assert json.loads(served.data)["auto_update_workspaces"] is True
    assert refused.status_code == 409
    refusal = json.loads(refused.data)
    assert "newer version" in refusal["error"]
    assert refusal["reason"] == "SETTINGS_TOO_NEW"


def test_account_settings_routes_refuse_a_path_that_is_not_an_account_id(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    assert client.get("/ui/api/settings/not%20an%20id").status_code == 400
    assert client.put("/ui/api/settings/not%20an%20id", json={"notifications_enabled": False}).status_code == 400


def test_account_settings_put_without_a_settings_store_is_rejected_with_503(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    assert client.put("/ui/api/settings/local", json={"notifications_enabled": False}).status_code == 503


def test_the_master_notifications_toggle_is_written_through_the_account_settings_put(tmp_path: Path) -> None:
    client, minds_config, settings_store = _build_settings_client(tmp_path)

    response = client.put("/ui/api/settings/local", json={"notifications_enabled": False})

    assert response.status_code == 200
    assert json.loads(response.data)["notifications_enabled"] is False
    assert settings_store.read_settings("local").notifications_enabled is False
    assert minds_config.get_notification_style() == NotificationStyle.BOTH
    assert json.loads(client.get("/ui/api/settings").data)["notification_prefs"]["is_enabled"] is False


def test_error_reporting_write_with_a_malformed_body_is_rejected_with_400(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    served_version = json.loads(client.get("/ui/api/settings").data)["version"]

    response = client.post(
        "/ui/api/settings/error-reporting",
        json={"report_unexpected_errors": "yes please"},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 400
    assert minds_config.get_report_unexpected_errors() is True


def test_error_reporting_write_with_a_stale_version_is_rejected_with_412(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    stale_version = compute_error_reporting_version(True)
    # Another window flips the flag after this page loaded its version.
    minds_config.set_report_unexpected_errors(False)

    response = client.post(
        "/ui/api/settings/error-reporting",
        json={"report_unexpected_errors": True},
        headers={"If-Match": stale_version},
    )

    assert response.status_code == 412
    # The stale write must not have clobbered the newer value.
    assert minds_config.get_report_unexpected_errors() is False


def test_error_reporting_write_without_if_match_is_rejected_with_428(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )

    response = client.post("/ui/api/settings/error-reporting", json={"report_unexpected_errors": False})

    assert response.status_code == 428
    assert minds_config.get_report_unexpected_errors() is True


def test_settings_overview_carries_the_default_notification_prefs_with_their_own_version(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )

    response = client.get("/ui/api/settings")

    assert response.status_code == 200
    assert json.loads(response.data)["notification_prefs"] == {
        "is_enabled": True,
        "style": "both",
        "version": compute_notification_style_version(style="both"),
    }


def test_settings_overview_serves_default_notification_prefs_without_a_minds_config(tmp_path: Path) -> None:
    """The degraded (no MindsConfig) overview still carries the record, at its defaults."""
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/settings")

    assert response.status_code == 200
    prefs = json.loads(response.data)["notification_prefs"]
    assert prefs["is_enabled"] is True
    assert prefs["style"] == "both"


def test_notification_prefs_write_round_trips_with_the_served_version(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    served_version = json.loads(client.get("/ui/api/settings").data)["notification_prefs"]["version"]

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "cards"},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 200
    new_version = compute_notification_style_version(style="cards")
    assert json.loads(response.data)["version"] == new_version
    assert minds_config.get_notification_style() == NotificationStyle.CARDS
    # The next overview serves the written values under the new version.
    assert json.loads(client.get("/ui/api/settings").data)["notification_prefs"]["version"] == new_version


def test_notification_style_write_lands_in_one_config_write(tmp_path: Path) -> None:
    """The route persists the style through one atomic read-modify-write.

    The version check and the write share one lock hold, so a concurrent
    writer starting from the same version cannot slip in between them.
    """
    minds_config = WriteCountingMindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    served_version = json.loads(client.get("/ui/api/settings").data)["notification_prefs"]["version"]

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "os"},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 200
    assert minds_config.write_count == 1
    assert minds_config.get_notification_style() == NotificationStyle.OS


def test_notification_prefs_write_with_a_malformed_style_is_rejected_with_400(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    served_version = json.loads(client.get("/ui/api/settings").data)["notification_prefs"]["version"]

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "shout"},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 400
    assert minds_config.get_notification_style() == "both"


def test_notification_prefs_write_with_a_stale_version_is_rejected_with_412(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    stale_version = compute_notification_style_version(style="both")
    # Another window changes the style after this page loaded its version.
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "config.toml").write_text('notification_style = "os"\n')

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "cards"},
        headers={"If-Match": stale_version},
    )

    assert response.status_code == 412
    # The stale write must not have clobbered the newer value.
    assert minds_config.get_notification_style() == "os"


def test_notification_prefs_write_without_if_match_is_rejected_with_428(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "cards"},
    )

    assert response.status_code == 428
    assert minds_config.get_notification_style() == "both"


def test_notification_prefs_write_without_a_minds_config_is_rejected_with_503(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.post(
        "/ui/api/settings/notifications",
        json={"style": "both"},
        headers={"If-Match": "anything"},
    )

    assert response.status_code == 503


def test_test_notification_pushes_one_banner_through_the_dispatcher_whatever_the_prefs_say(tmp_path: Path) -> None:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    client, _minds_config, settings_store = _build_settings_client(tmp_path, notification_dispatcher=dispatcher)
    settings_store.apply_settings_values("local", {"notifications_enabled": False})

    response = client.post("/ui/api/settings/notifications/test")

    assert response.status_code == 200
    assert json.loads(response.data) == {"is_electron": True}
    (request,) = dispatcher.dispatched
    assert request.subtitle == "Test notification"
    assert request.url is None


def test_test_notification_requires_authentication(tmp_path: Path) -> None:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=False, notification_dispatcher=dispatcher
    )

    response = client.post("/ui/api/settings/notifications/test")

    assert response.status_code == 401
    assert dispatcher.dispatched == []


def test_malformed_stored_notification_style_serves_the_default_on_the_overview(tmp_path: Path) -> None:
    """A malformed on-disk style must degrade to the default, not break the settings page."""
    config_dir = tmp_path / "config"
    minds_config = MindsConfig(data_dir=config_dir)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, minds_config=minds_config
    )
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text('notification_style = "shout"\n')

    response = client.get("/ui/api/settings")

    assert response.status_code == 200
    assert json.loads(response.data)["notification_prefs"]["style"] == "both"


def test_account_plan_context_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    response = client.get("/ui/api/accounts/user-123/plan-context")

    assert response.status_code == 401


def test_account_plan_context_names_no_trim_and_no_privacy_policy_on_an_app_that_has_neither(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/accounts/user-123/plan-context")

    assert response.status_code == 200
    # No client env config means no known origin for the privacy policy.
    assert json.loads(response.data) == {"trim_status": None, "privacy_policy_url": ""}


def test_account_plan_context_says_how_the_accounts_backup_trim_stands(tmp_path: Path) -> None:
    client, app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    get_state(app).backup_trim_manager.status_by_user_id["user-123"] = BackupTrimStatus(
        state=BackupTrimState.FAILED, detail="Couldn't free up backup space.", error_detail="restic exited 1"
    )

    trimmed = json.loads(client.get("/ui/api/accounts/user-123/plan-context").data)
    another_account = json.loads(client.get("/ui/api/accounts/user-999/plan-context").data)

    assert trimmed["trim_status"] == {
        "is_running": False,
        "detail": "Couldn't free up backup space.",
        "error_detail": "restic exited 1",
    }
    assert another_account["trim_status"] is None


def test_account_plan_context_resolves_the_privacy_policy_url_from_the_client_env_config(tmp_path: Path) -> None:
    """The Learn-more link prefers the accounts origin and falls back to the connector host."""
    connector_only = ClientEnvConfig(
        connector_url=AnyUrl("https://connector.example.com"),
        litellm_proxy_url=AnyUrl("https://llm.example.com"),
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, client_env_config=connector_only
    )
    payload = json.loads(client.get("/ui/api/accounts/user-123/plan-context").data)
    assert payload["privacy_policy_url"] == "https://connector.example.com/privacy-policy"

    with_accounts_origin = ClientEnvConfig(
        connector_url=AnyUrl("https://connector.example.com"),
        litellm_proxy_url=AnyUrl("https://llm.example.com"),
        accounts_base_url=AnyUrl("https://accounts.example.com"),
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "accounts-origin", is_authenticated=True, client_env_config=with_accounts_origin
    )
    payload = json.loads(client.get("/ui/api/accounts/user-123/plan-context").data)
    assert payload["privacy_policy_url"] == "https://accounts.example.com/privacy-policy"


_IDENTITY_USER_ID = "user-identity-5521"
_IDENTITY_EMAIL = "identity-5521@example.com"
_IDENTITY_REFRESH_URL = f"/ui/api/accounts/{_IDENTITY_USER_ID}/identity/refresh"
_IDENTITY_PICTURE_URL = f"https://connector.example/users/{_IDENTITY_USER_ID}/profile-picture/abc"


def _build_identity_client(
    tmp_path: Path, is_authenticated: bool = True
) -> tuple[FlaskClient, Flask, FakeImbueCloudCli]:
    """A client over an app with one signed-in account, named Alice and with no picture."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_IDENTITY_USER_ID, email=_IDENTITY_EMAIL, display_name="Alice")
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=is_authenticated,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
    )
    return client, app, cli


def _listed_display_names(app: Flask) -> list[str | None]:
    session_store = get_state(app).session_store
    assert session_store is not None
    return [account.display_name for account in session_store.list_accounts()]


def test_identity_refresh_requires_authentication(tmp_path: Path) -> None:
    client, _app, cli = _build_identity_client(tmp_path, is_authenticated=False)

    response = client.post(_IDENTITY_REFRESH_URL)

    assert response.status_code == 401
    assert cli.identity_refreshed_accounts == []


def test_identity_refresh_answers_a_changed_identity_and_sends_the_accounts_frame_to_the_windows(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    client, app, cli = _build_identity_client(tmp_path)
    publisher, client_queue = register_ui_window(app, _IDENTITY_USER_ID)
    # The frames a window holds before the edit, which also fills the identity cache.
    publisher.publish_now()
    frames_before = [frame for frame in drain_ui_channel_frames(client_queue) if frame["type"] == "accounts"]
    cli.identity_at_connector_by_email[_IDENTITY_EMAIL] = ("Alice Liddell", _IDENTITY_PICTURE_URL)

    with running_ui_publisher(publisher, root_concurrency_group):
        response = client.post(_IDENTITY_REFRESH_URL)
        frame_after = await_ui_channel_frame(client_queue, "accounts")

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "display_name": "Alice Liddell",
        "profile_picture_url": _IDENTITY_PICTURE_URL,
    }
    assert cli.identity_refreshed_accounts == [_IDENTITY_EMAIL]
    assert [(entry["display_name"], entry["profile_picture_url"]) for entry in frames_before[-1]["accounts"]] == [
        ("Alice", "")
    ]
    assert [(entry["display_name"], entry["profile_picture_url"]) for entry in frame_after["accounts"]] == [
        ("Alice Liddell", _IDENTITY_PICTURE_URL)
    ]


def test_identity_refresh_answers_an_unchanged_identity_and_keeps_the_identity_cache(tmp_path: Path) -> None:
    client, app, cli = _build_identity_client(tmp_path)

    response = client.post(_IDENTITY_REFRESH_URL)

    assert response.status_code == 200
    assert json.loads(response.data) == {"display_name": "Alice", "profile_picture_url": ""}
    assert cli.identity_refreshed_accounts == [_IDENTITY_EMAIL]
    # A rename the store was told nothing of stays unseen: the cached listing was not dropped.
    cli.set_accounts([ImbueCloudAuthAccount(user_id=_IDENTITY_USER_ID, email=_IDENTITY_EMAIL, display_name="Renamed")])
    assert _listed_display_names(app) == ["Alice"]


def test_identity_refresh_refuses_an_account_that_is_not_signed_in(tmp_path: Path) -> None:
    client, _app, cli = _build_identity_client(tmp_path)

    response = client.post("/ui/api/accounts/user-nobody-5521/identity/refresh")

    assert response.status_code == 404
    assert json.loads(response.data) == {"error": "No signed-in account has that id"}
    assert cli.identity_refreshed_accounts == []


def test_identity_refresh_does_not_call_an_account_signed_out_when_the_accounts_could_not_be_listed(
    tmp_path: Path,
) -> None:
    client, _app, cli = _build_identity_client(tmp_path)
    cli.is_auth_list_failing = True

    response = client.post(_IDENTITY_REFRESH_URL)

    assert response.status_code == 503
    assert json.loads(response.data) == {
        "error": "Couldn't check which accounts are signed in. Try again in a moment."
    }
    assert cli.identity_refreshed_accounts == []


def test_identity_refresh_is_unavailable_on_an_app_with_no_imbue_cloud(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.post(_IDENTITY_REFRESH_URL)

    assert response.status_code == 503
    assert json.loads(response.data) == {"error": "Imbue Cloud is not configured on this app"}


def test_identity_refresh_answers_a_plugin_failure_with_its_sentence_and_changes_nothing(tmp_path: Path) -> None:
    client, app, cli = _build_identity_client(tmp_path)
    cli.identity_at_connector_by_email[_IDENTITY_EMAIL] = ("Alice Liddell", _IDENTITY_PICTURE_URL)
    cli.is_identity_refresh_failing = True

    response = client.post(_IDENTITY_REFRESH_URL)

    assert response.status_code == 502
    assert json.loads(response.data) == {"error": "auth refresh-identity failed: fake identity refresh failure"}
    # The cached listing was not dropped, so a rename the store was told nothing of stays unseen.
    cli.set_accounts([ImbueCloudAuthAccount(user_id=_IDENTITY_USER_ID, email=_IDENTITY_EMAIL, display_name="Renamed")])
    assert _listed_display_names(app) == ["Alice"]


def test_identity_refresh_is_not_served_to_a_get(tmp_path: Path) -> None:
    client, _app, cli = _build_identity_client(tmp_path)

    response = client.get(_IDENTITY_REFRESH_URL)

    assert response.status_code == 405
    assert cli.identity_refreshed_accounts == []


def test_ai_keys_context_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    response = client.get("/ui/api/ai-keys")

    assert response.status_code == 401


def test_ai_keys_context_explains_when_no_workspace_is_given(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/ai-keys")

    assert response.status_code == 200
    payload = json.loads(response.data)
    assert payload["workspace_id"] == ""
    assert payload["account_id"] == ""
    assert "opened from a workspace" in payload["error_message"]


def test_ai_keys_context_reports_a_missing_account_association(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/ai-keys?workspace=host-00000000000000000000000000000abc")

    assert response.status_code == 200
    payload = json.loads(response.data)
    assert payload["workspace_id"] == "host-00000000000000000000000000000abc"
    assert payload["account_id"] == ""
    assert "no associated Imbue account" in payload["error_message"]


_CONNECTOR_CATALOG_PAYLOAD: dict[str, object] = {
    "slack": [
        {
            "scope": "slack-api",
            "display_name": "Slack",
            "permissions": [
                {"name": "slack-read-all", "description": "All read operations across the Slack API."},
                {"name": "slack-write-all"},
            ],
        },
    ],
}

# The signed-in account the connector fixtures grant permissions to.
_TEST_ACCOUNT: str = "hynek@imbue-ai"


def _build_client_with_latchkey(
    tmp_path: Path, latchkey: FakeLatchkey, minds_config: MindsConfig | None
) -> FlaskClient:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        minds_config=minds_config,
        latchkey_access=build_latchkey_access(tmp_path, latchkey),
    )
    return client


def test_browser_import_status_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    assert client.get("/ui/api/settings/browser-import").status_code == 401
    assert client.post("/ui/api/settings/browser-import").status_code == 401
    assert client.post("/ui/api/settings/browser-import/offered").status_code == 401


def test_browser_import_is_due_once_and_available_with_a_latchkey(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    client = _build_client_with_latchkey(tmp_path, FakeLatchkey(latchkey_directory=tmp_path), minds_config)

    assert json.loads(client.get("/ui/api/settings/browser-import").data) == {
        "is_offered": False,
        "is_available": True,
    }

    response = client.post("/ui/api/settings/browser-import/offered")

    assert response.status_code == 200
    assert json.loads(response.data)["is_offered"] is True
    assert minds_config.get_is_browser_import_offered() is True
    assert json.loads(client.get("/ui/api/settings/browser-import").data)["is_offered"] is True


def test_a_completed_browser_sign_in_counts_as_the_offer_having_been_made(tmp_path: Path) -> None:
    # A user who has already logged in through the browser has already paid the
    # login the offer exists to skip. The state file is what latchkey leaves
    # behind after a completed sign-in.
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    (tmp_path / BROWSER_STATE_FILENAME).write_text("encrypted")
    client = _build_client_with_latchkey(tmp_path, FakeLatchkey(latchkey_directory=tmp_path), minds_config)

    assert json.loads(client.get("/ui/api/settings/browser-import").data)["is_offered"] is True
    # Recorded, not re-derived: the answer holds even once the state file is gone.
    assert minds_config.get_is_browser_import_offered() is True
    (tmp_path / BROWSER_STATE_FILENAME).unlink()
    assert json.loads(client.get("/ui/api/settings/browser-import").data)["is_offered"] is True


def test_browser_import_reads_as_offered_and_unavailable_without_storage_or_a_latchkey(tmp_path: Path) -> None:
    # Nowhere to remember an offer means it is never made, rather than made on
    # every Approve; no latchkey means nothing to import into.
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    assert json.loads(client.get("/ui/api/settings/browser-import").data) == {
        "is_offered": True,
        "is_available": False,
    }
    assert client.post("/ui/api/settings/browser-import/offered").status_code == 503
    assert client.post("/ui/api/settings/browser-import").status_code == 503


def test_browser_import_runs_latchkeys_import_once_and_counts_as_the_offer(tmp_path: Path) -> None:
    minds_config = MindsConfig(data_dir=tmp_path / "config")
    latchkey = FakeLatchkey(latchkey_directory=tmp_path)
    client = _build_client_with_latchkey(tmp_path, latchkey, minds_config)

    response = client.post("/ui/api/settings/browser-import")

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "is_success": True,
        "message": "",
        "detail": "",
        "error_code": None,
        "is_full_disk_access_needed": False,
        "is_chrome_missing": False,
    }
    assert latchkey.import_chrome_call_count == 1
    assert minds_config.get_is_browser_import_offered() is True


_CHROME_NOT_FOUND = "Imbue Studio couldn't find Google Chrome's cookies on this computer."


@pytest.mark.parametrize(
    "latchkey_reason,expected_message,is_chrome_missing",
    [
        ("Google Chrome is not installed in any of the standard locations.", _CHROME_NOT_FOUND, True),
        ("Error: No default Google Chrome profile found at /home/me/.config/google-chrome.", _CHROME_NOT_FOUND, True),
        (
            "Error: The stored browser state is not valid JSON.",
            "Imbue Studio couldn't import your Chrome cookies. Try again. If this persists, report a bug.",
            False,
        ),
    ],
)
def test_a_failed_browser_import_says_why_and_keeps_latchkeys_reason(
    tmp_path: Path, latchkey_reason: str, expected_message: str, is_chrome_missing: bool
) -> None:
    latchkey = FakeLatchkey(latchkey_directory=tmp_path)
    latchkey.configure(import_chrome_result=ChromeImportOutcome(is_success=False, detail=latchkey_reason))
    client = _build_client_with_latchkey(tmp_path, latchkey, MindsConfig(data_dir=tmp_path / "config"))

    response = client.post("/ui/api/settings/browser-import")

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "is_success": False,
        "message": expected_message,
        "detail": latchkey_reason,
        "error_code": None,
        "is_full_disk_access_needed": False,
        "is_chrome_missing": is_chrome_missing,
    }


def test_a_browser_import_denied_by_macos_answers_with_the_code_the_client_acts_on(tmp_path: Path) -> None:
    latchkey = FakeLatchkey(latchkey_directory=tmp_path)
    latchkey.configure(
        import_chrome_result=ChromeImportOutcome(
            is_success=False,
            detail="The Google Chrome profile at /Users/me/Chrome/Default could not be read: EPERM.",
            error_code=LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE,
        )
    )
    client = _build_client_with_latchkey(tmp_path, latchkey, MindsConfig(data_dir=tmp_path / "config"))

    response = client.post("/ui/api/settings/browser-import")

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["error_code"] == "CHROME_PROFILE_NOT_READABLE"
    # The fix is macOS's Full Disk Access list only where the import ran on a Mac.
    assert body["is_full_disk_access_needed"] is (sys.platform == "darwin")
    assert body["is_chrome_missing"] is False


def test_full_disk_access_is_the_fix_only_for_an_unreadable_profile_on_a_mac() -> None:
    assert is_full_disk_access_needed(LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE, "darwin") is True
    assert is_full_disk_access_needed(LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE, "linux") is False
    assert is_full_disk_access_needed(None, "darwin") is False


def test_remote_execution_switch_is_served_off_with_its_own_version(tmp_path: Path) -> None:
    client, _minds_config, _settings_store = _build_settings_client(tmp_path)

    overview = json.loads(client.get("/ui/api/settings").data)

    assert overview["allow_agent_command_execution"] is False
    assert overview["remote_execution_version"] == compute_remote_execution_version(False)


def test_remote_execution_write_round_trips_with_the_served_version(tmp_path: Path) -> None:
    client, minds_config, _settings_store = _build_settings_client(tmp_path)
    served_version = json.loads(client.get("/ui/api/settings").data)["remote_execution_version"]

    response = client.post(
        "/ui/api/settings/remote-execution",
        json={"allow_agent_command_execution": True},
        headers={"If-Match": served_version},
    )

    assert response.status_code == 200
    assert json.loads(response.data)["version"] == compute_remote_execution_version(True)
    assert minds_config.get_allow_agent_command_execution() is True
    assert json.loads(client.get("/ui/api/settings").data)["allow_agent_command_execution"] is True


def test_remote_execution_write_without_if_match_is_rejected_with_428(tmp_path: Path) -> None:
    client, minds_config, _settings_store = _build_settings_client(tmp_path)

    response = client.post("/ui/api/settings/remote-execution", json={"allow_agent_command_execution": True})

    assert response.status_code == 428
    assert minds_config.get_allow_agent_command_execution() is False


def test_remote_execution_write_with_a_stale_version_is_rejected_with_412(tmp_path: Path) -> None:
    client, minds_config, _settings_store = _build_settings_client(tmp_path)
    stale_version = compute_remote_execution_version(True)

    response = client.post(
        "/ui/api/settings/remote-execution",
        json={"allow_agent_command_execution": True},
        headers={"If-Match": stale_version},
    )

    assert response.status_code == 412
    assert minds_config.get_allow_agent_command_execution() is False


def test_remote_execution_write_requires_authentication(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    response = client.post(
        "/ui/api/settings/remote-execution",
        json={"allow_agent_command_execution": True},
        headers={"If-Match": compute_remote_execution_version(False)},
    )

    assert response.status_code == 401
