import functools
import json
from base64 import b64decode
from base64 import b64encode
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.dek_store import dek_file_path
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_bundle_mirror
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.workspace_record_changes import RECORD_REWRITE_LIMIT
from imbue.minds.desktop_client.workspace_record_changes import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.desktop_client.workspace_record_store import serialize_record_secrets
from imbue.minds.errors import WorkspaceRecordLeaseActiveError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.mngr.primitives import AgentId
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "record-rewrite-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())

_EMAIL: Final[str] = "alice@example.com"
_DATA_KEY: Final[bytes] = bytes(range(32))
_ANOTHER_KEY: Final[bytes] = bytes([9]) * 32

# The store answers a change to no caller. It still owes the record one it could not write for now: the
# record kept moving, this device holds no key yet, or the record's encrypted part is one it cannot change.
_OUTCOMES_THAT_LEAVE_THE_CHANGE_OWED: Final[frozenset[str]] = frozenset(
    {"CONFLICT", "LOCKED", "PAYLOAD_TOO_NEW", "UNREADABLE_SECRETS"}
)


class _ScriptedConnectorCli(FakeImbueCloudCli):
    """A connector at which another client stores a record just before each write the case has it refuse."""

    answers: list[Any] = Field(
        default_factory=list, description="The case's answers to the writes still to come, in order"
    )
    writes_sent: list[dict[str, object]] = Field(default_factory=list, description="Every write sent, in order")
    retire_request_count: int = Field(default=0, description="How many times a retire was asked for")

    def sync_record_push(self, account: str, record: Mapping[str, object]) -> dict[str, object]:
        self.writes_sent.append(dict(record))
        answer = self.answers.pop(0)
        if answer != "accepted":
            workspace_id = str(record["agent_id"])
            self.sync_records_by_email.setdefault(account, {})[workspace_id] = _wire_of(answer["refused_with"])
        return super().sync_record_push(account, record)

    def sync_record_retire(self, account: str, workspace_id: str) -> bool:
        self.retire_request_count += 1
        return super().sync_record_retire(account, workspace_id)


def _wire_of(entry: Mapping[str, Any]) -> dict[str, object]:
    """A stored entry of a case as the connector holds it, with its encrypted part sealed."""
    secrets = entry["secrets"]
    key = _ANOTHER_KEY if entry.get("is_sealed_under_another_key") else _DATA_KEY
    encrypted = (
        encode_encrypted_secrets(key, serialize_record_secrets(secrets).encode("utf-8"))
        if secrets is not None
        else None
    )
    return {**entry["record"], "encrypted_secrets": encrypted}


@functools.cache
def _bundle_of_the_data_key() -> dict[str, object]:
    return wrap_dek_to_bundle_json(_DATA_KEY, SecretStr("a master password"), 1)


def _device_of_an_account_with_a_master_password(
    directory: Path, user_id: str, is_key_held: bool
) -> InstallationPaths:
    """A device that mirrors the account's key bundle, and holds the data key unless it is still locked."""
    paths = InstallationPaths(data_dir=directory)
    write_bundle_mirror(paths, user_id, _bundle_of_the_data_key())
    if is_key_held:
        dek_file_path(paths, user_id).write_bytes(_DATA_KEY)
    return paths


def _ask_the_store(
    store: WorkspaceRecordStore, paths: InstallationPaths, user_id: str, case: Mapping[str, Any]
) -> None:
    """Ask for the case's change, or its retire, as whatever makes that change on the desktop asks the store."""
    agent_id = case["agent_id"]
    if case.get("retire"):
        store.retire_record_or_raise(user_id, _EMAIL, agent_id)
        return
    fields = case["change"].get("fields", {})
    actions = case["change"].get("secrets", [])
    if case["read"] is None and not actions:
        store.upsert_local_record(user_id, _EMAIL, ReplicaRecord(agent_id=agent_id, **fields))
    elif set(fields) == {"display_name"} and not actions:
        store.set_display_name(agent_id, _EMAIL, fields["display_name"])
    elif fields == {"state": "destroyed"} and not actions:
        store.tombstone_record(user_id, _EMAIL, agent_id)
    elif not fields and [action["action"] for action in actions] == ["SET_BACKUP_CREDENTIALS"]:
        write_canonical_env(paths, AgentId(agent_id), actions[0]["restic_env"])
        store.set_backup_credentials(agent_id, _EMAIL)
    elif not fields and actions == [{"action": "ARCHIVE_BACKUP_CREDENTIALS"}]:
        store.archive_backup_credentials(agent_id, _EMAIL)
    elif not fields and [action["action"] for action in actions] == ["SET_DOORWAY_ANSWER_KEY"]:
        # The key as the doorway of the workspace's machine has just reported it.
        store.set_reported_doorway_answer_key(agent_id, _EMAIL, actions[0]["doorway_answer_key"])
    else:
        pytest.fail(f"Nothing on the desktop asks the store for the change of {case['name']}")


def _sent(wire: Mapping[str, object]) -> dict[str, Any]:
    """One write as the connector was sent it, in the shape of a case's ``writes``.

    The record a sent part names is left out: the cases are of what a write
    carries, and ``secrets-encryption-cases.json`` holds what a part names.
    """
    sent: dict[str, Any] = {
        "record": {
            name: value for name, value in wire.items() if name not in ("encrypted_secrets", "sealing_key_check")
        }
    }
    encrypted = wire.get("encrypted_secrets")
    if encrypted is not None:
        sent["secrets"] = without_sealed_for(json.loads(decrypt_secrets(_DATA_KEY, b64decode(str(encrypted)))))
    return sent


def _is_naming_its_key_exactly_when_sealed(wire: Mapping[str, object]) -> bool:
    """Whether a write names the data key as the one its encrypted part is sealed under, and no key without a part."""
    if wire.get("encrypted_secrets") is None:
        return "sealing_key_check" not in wire
    return wire.get("sealing_key_check") == b64encode(compute_key_check(_DATA_KEY)).decode("ascii")


def test_the_shared_cases_were_written_for_the_formats_and_limit_this_app_has() -> None:
    assert _CASES_DOCUMENT["supported_record_format"] == SUPPORTED_RECORD_FORMAT
    assert _CASES_DOCUMENT["supported_payload_format"] == SUPPORTED_PAYLOAD_FORMAT
    assert _CASES_DOCUMENT["rewrite_limit"] == RECORD_REWRITE_LIMIT


@pytest.mark.parametrize("case", _CASES_DOCUMENT["cases"], ids=[case["name"] for case in _CASES_DOCUMENT["cases"]])
def test_the_store_sends_what_its_shared_case_expects(case: Mapping[str, Any], tmp_path: Path) -> None:
    agent_id = case["agent_id"]
    expect = case["expect"]
    outcome = expect["outcome"]
    user_id = uuid4().hex
    paths = _device_of_an_account_with_a_master_password(tmp_path, user_id, is_key_held=case.get("holds_key", True))
    cli = _ScriptedConnectorCli(connector_url=FAKE_CONNECTOR_URL)
    cli.sync_bundle_by_email[_EMAIL] = dict(_bundle_of_the_data_key())
    store = WorkspaceRecordStore(
        paths=paths, cli=cli, device_id=device_id_for_test("rewrite-cases"), device_label="laptop"
    )
    if case["read"] is not None:
        cli.sync_records_by_email[_EMAIL] = {agent_id: _wire_of(case["read"])}
        store.pull(user_id, _EMAIL)
    if case.get("is_machine_leased"):
        cli.lease_holding_workspace_ids.add(agent_id)
    cli.answers = list(case.get("answers", []))

    refusal_raised: str | None = None
    try:
        _ask_the_store(store, paths, user_id, case)
    except WorkspaceRecordTooNewError:
        refusal_raised = "RECORD_TOO_NEW"
    except WorkspaceRecordLeaseActiveError:
        refusal_raised = "LEASE_ACTIVE"

    assert [_sent(wire) for wire in cli.writes_sent] == expect["writes"]
    assert all(_is_naming_its_key_exactly_when_sealed(wire) for wire in cli.writes_sent)
    assert cli.answers == []
    assert cli.retire_request_count == expect.get("retire_requests", 0)
    assert refusal_raised in (None, outcome)
    if case.get("retire"):
        assert refusal_raised == (None if outcome == "RETIRED" else outcome)
        return
    row = next(record for record in store.list_records(user_id) if record.agent_id == agent_id)
    is_owed = row.is_dirty or bool(row.pending_secrets_actions)
    assert is_owed == (outcome in _OUTCOMES_THAT_LEAVE_THE_CHANGE_OWED)
    if "revision" in expect:
        assert row.revision == expect["revision"]
