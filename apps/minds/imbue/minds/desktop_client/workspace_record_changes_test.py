import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.minds.desktop_client.workspace_record_changes import AccountKeyState
from imbue.minds.desktop_client.workspace_record_changes import RECORD_REWRITE_LIMIT
from imbue.minds.desktop_client.workspace_record_changes import RecordChange
from imbue.minds.desktop_client.workspace_record_changes import RecordFieldsChange
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsAction
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_changes import RecordWrite
from imbue.minds.desktop_client.workspace_record_changes import RecordWriteRefusal
from imbue.minds.desktop_client.workspace_record_changes import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_changes import apply_record_change
from imbue.minds.desktop_client.workspace_record_changes import apply_secrets_actions
from imbue.minds.desktop_client.workspace_record_changes import is_imbue_cloud_provider_kind
from imbue.minds.desktop_client.workspace_record_changes import is_record_part_sealable
from imbue.minds.desktop_client.workspace_record_changes import plan_record_write
from imbue.minds.errors import WorkspaceRecordChangeError
from imbue.minds.errors import WorkspaceRecordConflictError
from imbue.minds.errors import WorkspaceRecordPayloadTooNewError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "record-write-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())

_SEALING_CASES: Final[list[dict[str, Any]]] = _CASES_DOCUMENT["sealing_rule"]["cases"]

_ERROR_NAME_BY_TYPE: Final[tuple[tuple[type[WorkspaceSyncError], str], ...]] = (
    (WorkspaceRecordPayloadTooNewError, "PAYLOAD_TOO_NEW"),
    (WorkspaceRecordTooNewError, "RECORD_TOO_NEW"),
    (WorkspaceRecordConflictError, "CONFLICT"),
    (WorkspaceRecordChangeError, "INVALID_CHANGE"),
)


def _run_case(case: Mapping[str, Any]) -> dict[str, Any]:
    """What the case's change wrote, in the shape of the case's ``expect``."""
    refusals = list(case.get("refusals", []))
    stored = case["stored"]
    secrets_by_revision = {
        entry["record"]["revision"]: entry["secrets"] for entry in [*refusals, *([stored] if stored else [])]
    }
    accepted: list[RecordWrite] = []

    def send_write(write: RecordWrite) -> Mapping[str, Any] | RecordWriteRefusal:
        if refusals:
            return RecordWriteRefusal(stored_record=refusals.pop(0)["record"])
        accepted.append(write)
        return write.record

    try:
        outcome = apply_record_change(
            case["agent_id"],
            stored["record"] if stored is not None else None,
            RecordChange.model_validate(case["change"]),
            lambda record: secrets_by_revision[record["revision"]],
            send_write,
        )
    except WorkspaceSyncError as e:
        return {"error": next(name for error_type, name in _ERROR_NAME_BY_TYPE if isinstance(e, error_type))}
    assert outcome.write_count == len(accepted)
    if not accepted:
        return {"written": None}
    written: dict[str, Any] = {"record": accepted[0].record}
    if accepted[0].is_secrets_named:
        written["secrets"] = accepted[0].secrets
    return {"written": written}


def test_the_shared_cases_were_written_for_the_formats_and_limit_this_app_has() -> None:
    assert _CASES_DOCUMENT["supported_record_format"] == SUPPORTED_RECORD_FORMAT
    assert _CASES_DOCUMENT["supported_payload_format"] == SUPPORTED_PAYLOAD_FORMAT
    assert _CASES_DOCUMENT["rewrite_limit"] == RECORD_REWRITE_LIMIT


def test_the_shared_cases_cover_every_action_on_the_encrypted_part() -> None:
    actions_in_cases = {
        action["action"] for case in _CASES_DOCUMENT["cases"] for action in case["change"].get("secrets", [])
    }

    assert actions_in_cases == {kind.value for kind in RecordSecretsActionKind}


@pytest.mark.parametrize("case", _CASES_DOCUMENT["cases"], ids=[case["name"] for case in _CASES_DOCUMENT["cases"]])
def test_a_change_writes_what_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    assert _run_case(case) == case["expect"]


@pytest.mark.parametrize("case", _SEALING_CASES, ids=[case["name"] for case in _SEALING_CASES])
def test_a_records_part_is_sealed_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    # The rule does not look at the action, which must all the same be one this app knows.
    RecordSecretsActionKind(case["action"])

    assert is_record_part_sealable(AccountKeyState(case["key_state"]), case["provider_kind"]) is case["is_sealed"]


def test_the_sealing_cases_cover_every_action_on_both_kinds_of_record_in_each_state() -> None:
    covered = {
        (case["key_state"], case["action"], is_imbue_cloud_provider_kind(case["provider_kind"]))
        for case in _SEALING_CASES
    }

    assert covered == {
        (key_state.value, kind.value, is_imbue_cloud_record)
        for key_state in AccountKeyState
        for kind in RecordSecretsActionKind
        for is_imbue_cloud_record in (True, False)
    }


def test_a_change_names_a_field_only_when_it_is_given_a_value() -> None:
    cleared = RecordFieldsChange(color=None)
    untouched = RecordFieldsChange()

    assert cleared.model_fields_set == {"color"}
    assert untouched.model_fields_set == set()


def test_actions_leave_the_stored_secrets_object_itself_unchanged() -> None:
    stored = {"payload_format": 1, "restic_env": "old"}

    result = apply_secrets_actions(
        stored, (RecordSecretsAction(action=RecordSecretsActionKind.SET_BACKUP_CREDENTIALS, restic_env="new"),)
    )

    assert result["restic_env"] == "new"
    assert stored == {"payload_format": 1, "restic_env": "old"}


def test_a_refused_write_is_never_sent_again_as_it_was() -> None:
    """Each request after a refusal is built on the record the refusal answered, at that record's next revision."""
    answered = [
        {"host_id": "host-1", "agent_id": "agent-1", "display_name": "b", "provider_kind": "lima", "state": "active"}
        | {"revision": revision, "color": f"#00000{revision}"}
        for revision in (5, 9)
    ]
    sent: list[RecordWrite] = []

    def send_write(write: RecordWrite) -> Mapping[str, Any] | RecordWriteRefusal:
        sent.append(write)
        return (
            RecordWriteRefusal(stored_record=answered[len(sent) - 1]) if len(sent) <= len(answered) else write.record
        )

    apply_record_change(
        "agent-1",
        {"host_id": "host-1", "agent_id": "agent-1", "display_name": "a", "provider_kind": "lima", "state": "active"}
        | {"revision": 2},
        RecordChange(fields=RecordFieldsChange(display_name="renamed")),
        lambda record: None,
        send_write,
    )

    assert [write.record["revision"] for write in sent] == [3, 6, 10]
    assert all("color" not in write.record for write in sent)


def test_a_write_names_the_record_format_only_for_a_record_stored_above_format_1() -> None:
    """A request without the field reads as format 1 at the connector, which refuses it for a record stored
    above that. While format 1 is the newest this app knows, it can write no record above it, so this
    checks the other half: the write of a format-1 record leaves the field out."""
    stored = {
        "host_id": "host-1",
        "agent_id": "agent-1",
        "display_name": "a",
        "provider_kind": "lima",
        "state": "active",
        "revision": 2,
        "record_format": SUPPORTED_RECORD_FORMAT,
    }

    write = plan_record_write("agent-1", stored, None, RecordChange(fields=RecordFieldsChange(display_name="b")))

    assert write.record.get("record_format") == (SUPPORTED_RECORD_FORMAT if SUPPORTED_RECORD_FORMAT != 1 else None)
