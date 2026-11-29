"""The backend's reading and writing of an account's settings document against
``frontend/account-settings-cases.json``, the cases the front end runs through the web's own implementation
(``src/platform/web/account/accountSettingsCases.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other implementation runs
here unchanged.
"""

import json
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest

from imbue.minds.desktop_client.account_documents.data_types import DOCUMENT_STATE_ACTIVE
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.account_settings_store import SETTINGS_DOCUMENT_ID
from imbue.minds.desktop_client.account_settings_store import SETTINGS_DOCUMENT_KIND
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.minds_config import DEFAULT_UPDATE_WINDOW
from imbue.minds.desktop_client.settings.resolve import resolve_auto_update_prompt_decision
from imbue.minds.desktop_client.settings.resolve import resolve_auto_update_workspaces
from imbue.minds.desktop_client.settings.resolve import resolve_keybindings
from imbue.minds.desktop_client.settings.resolve import resolve_notifications_enabled
from imbue.minds.desktop_client.settings.resolve import resolve_update_window
from imbue.minds.desktop_client.settings.schema import SUPPORTED_SETTINGS_FORMAT
from imbue.minds.desktop_client.settings.storage import load_settings_context
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_held_settings import build_held_settings_source
from imbue.minds.desktop_client.ui_api_held_settings import build_initial_data_for_create
from imbue.mngr.primitives import AgentId

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "account-settings-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())

_REASONED_REFUSAL_STATUSES: Final[Mapping[str, int]] = {
    "EMPTY_WINDOW": 400,
    "SETTINGS_TOO_NEW": 409,
    "SETTINGS_UNREADABLE": 409,
}
_UPDATE_SETTINGS_FIELDS: Final[tuple[str, ...]] = ("is_auto_update_enabled", "window_start_hour", "window_end_hour")
_WRITTEN_AT: Final[datetime] = datetime(2026, 11, 27, tzinfo=timezone.utc)


def _store_holding(
    tmp_path: Path, user_id: str, stored: Mapping[str, Any] | None, document_format: int = 1
) -> AccountSettingsStore:
    """A store whose replica for ``user_id`` is the case's stored document, pulled as another client wrote it."""
    cli = make_fake_imbue_cloud_cli()
    store = AccountSettingsStore(data_dir=tmp_path / "data", cli=cli)
    if stored is None:
        return store
    email = f"user-{uuid4().hex}@example.com"
    cli.sync_document_push(
        email,
        {
            "kind": SETTINGS_DOCUMENT_KIND,
            "doc_id": SETTINGS_DOCUMENT_ID,
            "metadata": dict(stored),
            "state": DOCUMENT_STATE_ACTIVE,
            "revision": 1,
            "document_format": document_format,
        },
    )
    assert store.pull(user_id, email).is_changed
    return store


def _stored_metadata(store: AccountSettingsStore, user_id: str) -> dict[str, Any] | None:
    record = store.get_record(user_id, SETTINGS_DOCUMENT_ID)
    return None if record is None else record.metadata


def _resolved(store: AccountSettingsStore, user_id: str) -> dict[str, Any]:
    """The account's settings in the shape of a case's ``resolved``."""
    context = load_settings_context(None, store, user_id)
    window_start_hour, window_end_hour = resolve_update_window(context)
    decision = resolve_auto_update_prompt_decision(context)
    return {
        "settings_format": context.account.settings_format,
        "update_window_start_hour": window_start_hour,
        "update_window_end_hour": window_end_hour,
        "auto_update_workspaces": resolve_auto_update_workspaces(context),
        "auto_update_prompt_decision": None if decision is None else decision.value,
        "notifications_enabled": resolve_notifications_enabled(context),
        "keybindings": {
            app_name: {action_id: list(chords) for action_id, chords in by_action.items()}
            for app_name, by_action in resolve_keybindings(context).items()
        },
    }


def _refusal_of(status_code: int, body: Mapping[str, Any]) -> str | None:
    """A change's answer in the shape of a case's ``refusal``."""
    if status_code == 200:
        return None
    reason = body.get("reason")
    if isinstance(reason, str) and reason in _REASONED_REFUSAL_STATUSES:
        assert status_code == _REASONED_REFUSAL_STATUSES[reason]
        return reason
    assert status_code == 400
    return "INVALID"


def test_the_shared_cases_were_written_for_the_format_and_the_defaults_this_app_knows() -> None:
    assert _CASES_DOCUMENT["supported_settings_format"] == SUPPORTED_SETTINGS_FORMAT
    assert _CASES_DOCUMENT["default_update_window"] == list(DEFAULT_UPDATE_WINDOW)


def test_the_shared_cases_cover_every_way_a_change_ends() -> None:
    refusals = {case["expect"]["refusal"] for case in _CASES_DOCUMENT["writes"]}
    assert refusals == {None, "INVALID", "EMPTY_WINDOW", "SETTINGS_TOO_NEW", "SETTINGS_UNREADABLE"}


@pytest.mark.parametrize("case", _CASES_DOCUMENT["reads"], ids=lambda case: case["name"])
def test_a_stored_document_resolves_as_the_shared_case_says(tmp_path: Path, case: Mapping[str, Any]) -> None:
    user_id = uuid4().hex
    store = _store_holding(tmp_path, user_id, case["stored"])

    assert _resolved(store, user_id) == case["resolved"]


@pytest.mark.parametrize("case", _CASES_DOCUMENT["writes"], ids=lambda case: case["name"])
def test_a_change_is_written_or_refused_as_the_shared_case_says(tmp_path: Path, case: Mapping[str, Any]) -> None:
    user_id = uuid4().hex
    store = _store_holding(tmp_path, user_id, case["stored"], case.get("document_format", 1))
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, account_settings_store=store
    )
    expected = case["expect"]

    response = client.put(f"/ui/api/settings/{user_id}", json=case["change"])

    body = json.loads(response.data)
    assert _refusal_of(response.status_code, body) == expected["refusal"]
    if expected["refusal"] is None:
        assert _stored_metadata(store, user_id) == expected["written"]
        assert body == expected["answer"]
    else:
        assert expected["written"] is None
        assert _stored_metadata(store, user_id) == case["stored"]


@pytest.mark.parametrize("case", _CASES_DOCUMENT["held"], ids=lambda case: case["name"])
def test_a_workspace_holds_what_the_shared_case_says(tmp_path: Path, case: Mapping[str, Any]) -> None:
    store = _store_holding(tmp_path, LOCAL_PROFILE_USER_ID, case["stored"])
    _client, app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, account_settings_store=store
    )

    # A workspace associated with no account is the device's, as a create under no account is.
    held = build_held_settings_source(get_state(app), AgentId.generate(), _WRITTEN_AT)
    at_create = build_initial_data_for_create(get_state(app), "", None, _WRITTEN_AT).update_settings

    assert held.model_dump(include=set(_UPDATE_SETTINGS_FIELDS)) == case["held"]
    assert (None if at_create is None else at_create.model_dump(include=set(_UPDATE_SETTINGS_FIELDS))) == case[
        "at_create"
    ]
