"""The backend's writing of an account's settings document against ``frontend/document-rewrite-cases.json``,
the exchanges with the connector that the front end runs through the web's own implementation
(``src/platform/web/account/documentRewriteCases.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other implementation runs
here unchanged.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest
from pydantic import Field

from imbue.minds.desktop_client.account_documents.data_types import DOCUMENT_STATE_ACTIVE
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.account_settings_store import SETTINGS_DOCUMENT_ID
from imbue.minds.desktop_client.account_settings_store import SETTINGS_DOCUMENT_KIND
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.rebuilt_write import REWRITE_LIMIT
from imbue.minds.desktop_client.settings.schema import SUPPORTED_SETTINGS_FORMAT
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_DOCUMENT_FORMAT

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "document-rewrite-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())

_EMAIL: Final[str] = "alice@example.com"


def _wire_of(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A stored entry of a case as the connector holds it."""
    return {
        "kind": SETTINGS_DOCUMENT_KIND,
        "doc_id": SETTINGS_DOCUMENT_ID,
        "metadata": dict(entry["metadata"]),
        "encrypted_payload": None,
        "state": DOCUMENT_STATE_ACTIVE,
        "revision": entry["revision"],
        "document_format": entry.get("document_format", 1),
    }


def _entry_of(wire: Mapping[str, Any]) -> dict[str, Any]:
    """A document as the connector holds it, or was sent it, in the shape of a case's entries."""
    entry = {"revision": wire["revision"], "metadata": wire["metadata"]}
    return entry if wire.get("document_format", 1) == 1 else {**entry, "document_format": wire["document_format"]}


class _ScriptedConnectorCli(FakeImbueCloudCli):
    """A connector at which another client stores a document just before each write the case has it refuse."""

    answers: list[Any] = Field(
        default_factory=list, description="The case's answers to the writes still to come, in order"
    )
    writes_sent: list[dict[str, Any]] = Field(default_factory=list, description="Every write sent, in order")

    def sync_document_push(self, account: str, document: Mapping[str, Any]) -> dict[str, Any]:
        self.writes_sent.append(dict(document))
        answer = self.answers.pop(0)
        if answer != "accepted":
            self.store_as_another_client(account, answer["refused_with"])
        return super().sync_document_push(account, document)

    def store_as_another_client(self, account: str, entry: Mapping[str, Any]) -> None:
        by_doc_id = self.sync_documents_by_email.setdefault(account, {}).setdefault(SETTINGS_DOCUMENT_KIND, {})
        by_doc_id[SETTINGS_DOCUMENT_ID] = _wire_of(entry)

    def stored(self, account: str) -> dict[str, Any]:
        return self.sync_documents_by_email[account][SETTINGS_DOCUMENT_KIND][SETTINGS_DOCUMENT_ID]


def test_the_shared_cases_were_written_for_the_formats_and_limit_this_app_has() -> None:
    assert _CASES_DOCUMENT["supported_settings_format"] == SUPPORTED_SETTINGS_FORMAT
    assert _CASES_DOCUMENT["supported_document_format"] == SUPPORTED_DOCUMENT_FORMAT
    assert _CASES_DOCUMENT["rewrite_limit"] == REWRITE_LIMIT


def test_the_shared_cases_cover_every_way_an_exchange_ends() -> None:
    outcomes = {case["expect"]["outcome"] for case in _CASES_DOCUMENT["cases"]}
    assert outcomes == {"STORED", "NOTHING_TO_WRITE", "CONFLICT", "SETTINGS_TOO_NEW"}


@pytest.mark.parametrize("case", _CASES_DOCUMENT["cases"], ids=[case["name"] for case in _CASES_DOCUMENT["cases"]])
def test_the_store_sends_what_its_shared_case_expects(case: Mapping[str, Any], tmp_path: Path) -> None:
    expect = case["expect"]
    outcome = expect["outcome"]
    user_id = uuid4().hex
    cli = _ScriptedConnectorCli(connector_url=FAKE_CONNECTOR_URL)
    store = AccountSettingsStore(data_dir=tmp_path / "data", cli=cli)
    if case["read"] is not None:
        cli.store_as_another_client(_EMAIL, case["read"])
        store.pull(user_id, _EMAIL)
    cli.answers = list(case["answers"])

    store.apply_settings_values(user_id, case["change"])
    store.push_dirty(user_id, _EMAIL)

    assert [_entry_of(wire) for wire in cli.writes_sent] == expect["writes"]
    assert cli.answers == []
    assert _entry_of(cli.stored(_EMAIL)) == expect["stored"]
    row = store.get_record(user_id, SETTINGS_DOCUMENT_ID)
    assert row is not None
    if outcome in ("STORED", "NOTHING_TO_WRITE"):
        assert (row.is_dirty, row.revision, row.metadata) == (
            False,
            expect["stored"]["revision"],
            expect["stored"]["metadata"],
        )
        return
    # The store answers a change to no caller, and still owes the document one it could not write.
    assert row.is_dirty
    store.pull(user_id, _EMAIL)
    row_after_the_next_read = store.get_record(user_id, SETTINGS_DOCUMENT_ID)
    assert row_after_the_next_read is not None
    # A change to a document a newer app wrote can never be written, and is given up for that document.
    assert row_after_the_next_read.is_dirty == (outcome == "CONFLICT")
    if outcome == "SETTINGS_TOO_NEW":
        assert row_after_the_next_read.metadata == expect["stored"]["metadata"]
