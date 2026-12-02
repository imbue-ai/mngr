import json
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner
from click.testing import Result

from imbue.mngr_imbue_cloud.cli.sync import sync
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount

_ScriptedConnectorStub = Callable[
    [Mapping[str, tuple[int, Mapping[str, object]]]], tuple[str, list[tuple[str, str, object]]]
]


def test_sync_group_lists_subcommands() -> None:
    result = CliRunner().invoke(sync, ["--help"])
    assert result.exit_code == 0
    for name in ("records", "bundle", "scrub-secrets", "documents", "default-key", "sealed-blobs", "rekey"):
        assert name in result.output


def test_sync_documents_group_lists_subcommands() -> None:
    result = CliRunner().invoke(sync, ["documents", "--help"])
    assert result.exit_code == 0
    for name in ("pull", "push", "delete"):
        assert name in result.output


def test_documents_pull_requires_a_kind() -> None:
    result = CliRunner().invoke(sync, ["documents", "pull"])
    assert result.exit_code == 2
    assert "--kind" in result.output


def test_documents_push_rejects_non_json_stdin() -> None:
    result = CliRunner().invoke(sync, ["documents", "push"], input="not json at all")
    assert result.exit_code == 2
    assert "not valid JSON" in result.output


def test_documents_push_rejects_invalid_document() -> None:
    result = CliRunner().invoke(sync, ["documents", "push"], input=json.dumps({"kind": "connection"}))
    assert result.exit_code == 2
    assert "invalid account document" in result.output


def test_documents_push_reads_payload_from_input_file(tmp_path: Path) -> None:
    payload_path = tmp_path / "document.json"
    payload_path.write_text(json.dumps({"kind": "connection"}))
    result = CliRunner().invoke(sync, ["documents", "push", "--input-file", str(payload_path)])
    assert result.exit_code == 2
    assert "invalid account document" in result.output


def test_documents_delete_requires_kind_and_doc_id() -> None:
    result = CliRunner().invoke(sync, ["documents", "delete", "connection"])
    assert result.exit_code == 2
    assert "DOC_ID" in result.output


def test_sync_records_group_lists_subcommands() -> None:
    result = CliRunner().invoke(sync, ["records", "--help"])
    assert result.exit_code == 0
    for name in ("pull", "push"):
        assert name in result.output


def test_records_pull_help_documents_the_shared_marker() -> None:
    result = CliRunner().invoke(sync, ["records", "pull", "--help"])
    assert result.exit_code == 0
    assert "shared_agent_ids" in result.output


def test_sync_bundle_group_lists_subcommands() -> None:
    result = CliRunner().invoke(sync, ["bundle", "--help"])
    assert result.exit_code == 0
    for name in ("pull", "push", "delete"):
        assert name in result.output


def test_records_push_rejects_non_json_stdin() -> None:
    result = CliRunner().invoke(sync, ["records", "push"], input="not json at all")
    assert result.exit_code == 2
    assert "not valid JSON" in result.output


def test_records_push_rejects_invalid_record() -> None:
    result = CliRunner().invoke(sync, ["records", "push"], input=json.dumps({"host_id": "h"}))
    assert result.exit_code == 2
    assert "invalid workspace record" in result.output


def test_bundle_push_rejects_invalid_bundle() -> None:
    result = CliRunner().invoke(sync, ["bundle", "push"], input=json.dumps({"kdf_salt": "x"}))
    assert result.exit_code == 2
    assert "invalid key bundle" in result.output


def test_records_push_rejects_unreadable_input_file(tmp_path: Path) -> None:
    result = CliRunner().invoke(sync, ["records", "push", "--input-file", str(tmp_path / "missing.json")])
    assert result.exit_code == 2
    assert "could not read --input-file" in result.output


def test_records_push_reads_payload_from_input_file(tmp_path: Path) -> None:
    # A payload that parses as JSON but fails record validation proves the file
    # branch was read and parsed while stopping before any network call.
    payload_path = tmp_path / "record.json"
    payload_path.write_text(json.dumps({"host_id": "h"}))
    result = CliRunner().invoke(sync, ["records", "push", "--input-file", str(payload_path)])
    assert result.exit_code == 2
    assert "invalid workspace record" in result.output


# The verbs below run whole against a loopback connector stub: the saved session, the request the
# connector receives, and the JSON the desktop reads from stdout or stderr.

_KEY_CHECK = "a2V5LWNoZWNrLXZhbHVlLW9mLXRoZS1kYXRhLWtleS0zMg=="
# A wrapped key whose base64 holds every character a query string would mangle unencoded.
_WRAPPED_DEK_WITH_RESERVED_CHARACTERS = "d3Jh+cHBl/ZA=="


def _run_sync(
    args: list[str], connector_url: str, account: ImbueCloudAccount, payload: object | None = None
) -> Result:
    """Run a ``sync`` verb as ``account`` against ``connector_url``, with ``payload`` as its JSON on stdin."""
    return CliRunner().invoke(
        sync,
        [*args, "--account", str(account), "--connector-url", connector_url],
        input=json.dumps(payload) if payload is not None else None,
    )


def _refusal(code: str, **named: object) -> tuple[int, dict[str, object]]:
    return 409, {"detail": {"code": code, "message": f"refused: {code}", **named}}


def _bundle_json() -> dict[str, object]:
    return {
        "kdf_salt": "c2FsdHNhbHRzYWx0c2FsdA==",
        "kdf_time_cost": 3,
        "kdf_memory_kib": 65536,
        "kdf_parallelism": 4,
        "wrapped_dek": "d3JhcHBlZA==",
        "key_epoch": 1,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


def _record_json(revision: int) -> dict[str, object]:
    return {
        "host_id": "host-1",
        "agent_id": "agent-1",
        "display_name": "ws",
        "color": None,
        "provider_kind": "imbue_cloud_alice",
        "hosting_device_id": None,
        "device_label": "laptop",
        "state": "active",
        "restored_from_host_id": None,
        "backup_bucket": None,
        "encrypted_secrets": "c2VhbGVkLXJlY29yZA==",
        "revision": revision,
        "record_format": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "destroyed_at": None,
    }


def _document_json(revision: int) -> dict[str, object]:
    return {
        "kind": "connection",
        "doc_id": "conn-1",
        "metadata": {"alias": "work"},
        "encrypted_payload": "c2VhbGVkLWRvYw==",
        "state": "active",
        "revision": revision,
        "document_format": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "deleted_at": None,
    }


_RECORD_ROUTE = "PUT /sync/records/by-workspace/agent-1"
_DOCUMENT_ROUTE = "PUT /sync/documents/connection/conn-1"


def test_default_key_prints_the_key_the_connector_answers(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    default_key = "ZGVmYXVsdC1rZXktb2YtdGhlLWFjY291bnQtMzItYnl0ZXM="
    connector_url, requests = scripted_connector_stub({"GET /sync/default-key": (200, {"default_key": default_key})})

    result = _run_sync(["default-key"], connector_url, signed_in_account)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"default_key": default_key}
    assert requests == [("GET", "/sync/default-key", None)]


def test_default_key_fails_with_its_code_against_a_connector_that_cannot_derive_it(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    message = "This server cannot derive the account's default key."
    connector_url, _requests = scripted_connector_stub(
        {"GET /sync/default-key": (503, {"detail": {"code": "default_key_unavailable", "message": message}})}
    )

    result = _run_sync(["default-key"], connector_url, signed_in_account)

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "error": message,
        "error_class": "ImbueCloudDefaultKeyUnavailableError",
        "code": "default_key_unavailable",
    }


def test_sealed_blobs_prints_the_listing_the_connector_answers(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    listing = {
        "records": [
            {
                "workspace_id": "agent-1",
                "revision": 7,
                "provider_kind": "imbue_cloud_alice",
                "encrypted_secrets": "c2VhbGVkLXJlY29yZA==",
            }
        ],
        "documents": [
            {"kind": "connection", "doc_id": "conn-1", "revision": 3, "encrypted_payload": "c2VhbGVkLWRvYw=="}
        ],
    }
    connector_url, requests = scripted_connector_stub({"GET /sync/sealed-blobs": (200, listing)})

    result = _run_sync(["sealed-blobs"], connector_url, signed_in_account)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == listing
    assert requests == [("GET", "/sync/sealed-blobs", None)]


def _rekey_request_json() -> dict[str, object]:
    return {
        "expected_wrapped_dek": None,
        "bundle": {**_bundle_json(), "key_check": _KEY_CHECK},
        "records": [{"workspace_id": "agent-1", "revision": 7, "encrypted_secrets": "cmVzZWFsZWQ="}],
        "documents": [{"kind": "connection", "doc_id": "conn-1", "revision": 3, "encrypted_payload": None}],
    }


def test_rekey_sends_the_request_it_read_and_prints_the_rows_the_connector_replaced(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount, tmp_path: Path
) -> None:
    answer = {
        "records": [{"workspace_id": "agent-1", "revision": 8}],
        "documents": [{"kind": "connection", "doc_id": "conn-2", "revision": 5}],
    }
    connector_url, requests = scripted_connector_stub({"POST /sync/rekey": (200, answer)})
    request_path = tmp_path / "rekey.json"
    request_path.write_text(json.dumps(_rekey_request_json()))

    from_stdin = _run_sync(["rekey"], connector_url, signed_in_account, _rekey_request_json())
    from_file = _run_sync(["rekey", "--input-file", str(request_path)], connector_url, signed_in_account)

    assert from_stdin.exit_code == 0, from_stdin.output
    assert json.loads(from_stdin.stdout) == answer
    assert from_file.exit_code == 0, from_file.output
    assert json.loads(from_file.stdout) == answer
    assert requests == [("POST", "/sync/rekey", _rekey_request_json())] * 2


def test_rekey_passes_the_sealing_key_check_through(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    answer = {"records": [{"workspace_id": "agent-1", "revision": 8}], "documents": []}
    connector_url, requests = scripted_connector_stub({"POST /sync/rekey": (200, answer)})
    naming_its_key = {**_rekey_request_json(), "sealing_key_check": _KEY_CHECK}

    result = _run_sync(["rekey"], connector_url, signed_in_account, naming_its_key)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == answer
    assert requests == [("POST", "/sync/rekey", naming_its_key)]


@pytest.mark.parametrize(
    ("refusal", "expected_error"),
    [
        (
            _refusal("bundle_changed"),
            {
                "error": "refused: bundle_changed",
                "error_class": "ImbueCloudKeyBundleChangedError",
                "code": "bundle_changed",
            },
        ),
        (
            _refusal("key_not_current"),
            {
                "error": "refused: key_not_current",
                "error_class": "ImbueCloudKeyNotCurrentError",
                "code": "key_not_current",
            },
        ),
        (
            _refusal(
                "blobs_changed",
                records=[{"workspace_id": "agent-1"}],
                documents=[{"kind": "connection", "doc_id": "conn-1"}],
            ),
            {
                "error": "refused: blobs_changed",
                "error_class": "ImbueCloudSealedBlobsChangedError",
                "code": "blobs_changed",
                "records": [{"workspace_id": "agent-1"}],
                "documents": [{"kind": "connection", "doc_id": "conn-1"}],
            },
        ),
        (
            _refusal(
                "master_password_required",
                records=[{"workspace_id": "agent-2"}],
                documents=[{"kind": "connection", "doc_id": "conn-1"}, {"kind": "connection", "doc_id": "conn-2"}],
            ),
            {
                "error": "refused: master_password_required",
                "error_class": "ImbueCloudMasterPasswordRequiredError",
                "code": "master_password_required",
                "records": [{"workspace_id": "agent-2"}],
                "documents": [{"kind": "connection", "doc_id": "conn-1"}, {"kind": "connection", "doc_id": "conn-2"}],
            },
        ),
    ],
    ids=["bundle_changed", "key_not_current", "blobs_changed", "master_password_required"],
)
def test_rekey_reports_each_refusal_by_its_class_and_code_with_the_rows_it_names(
    scripted_connector_stub: _ScriptedConnectorStub,
    signed_in_account: ImbueCloudAccount,
    refusal: tuple[int, dict[str, object]],
    expected_error: dict[str, object],
) -> None:
    connector_url, _requests = scripted_connector_stub({"POST /sync/rekey": refusal})

    result = _run_sync(["rekey"], connector_url, signed_in_account, _rekey_request_json())

    assert result.exit_code == 1
    assert json.loads(result.stderr) == expected_error


@pytest.mark.parametrize("missing_member", ["expected_wrapped_dek", "bundle", "records", "documents"])
def test_rekey_rejects_a_request_with_a_member_left_out_before_any_call(missing_member: str) -> None:
    """A member left out must never read as its null, which means "no bundle" to the connector."""
    request = {key: value for key, value in _rekey_request_json().items() if key != missing_member}

    result = CliRunner().invoke(sync, ["rekey"], input=json.dumps(request))

    assert result.exit_code == 2
    error = json.loads(result.stderr)
    assert error["error_class"] == "UsageError"
    assert missing_member in error["error"]
    # The request's blobs and wrapped key are not echoed back.
    assert "cmVzZWFsZWQ=" not in result.stderr


def test_rekey_rejects_a_request_with_a_member_it_does_not_know_before_any_call() -> None:
    """A misspelt ``sealing_key_check`` must not be sent as a request that names no key."""
    request = {**_rekey_request_json(), "sealing_key_chek": _KEY_CHECK}

    result = CliRunner().invoke(sync, ["rekey"], input=json.dumps(request))

    assert result.exit_code == 2
    error = json.loads(result.stderr)
    assert error["error_class"] == "UsageError"
    assert "sealing_key_chek" in error["error"]
    assert _KEY_CHECK not in result.stderr


def test_rekey_rejects_an_entry_whose_blob_is_left_out_rather_than_null() -> None:
    request = {**_rekey_request_json(), "records": [{"workspace_id": "agent-1", "revision": 7}]}

    result = CliRunner().invoke(sync, ["rekey"], input=json.dumps(request))

    assert result.exit_code == 2
    assert "records.0.encrypted_secrets" in json.loads(result.stderr)["error"]


def test_bundle_pull_prints_the_key_check_of_a_bundle_that_carries_one(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    stored = {**_bundle_json(), "key_check": _KEY_CHECK}
    connector_url, _requests = scripted_connector_stub({"GET /sync/bundle": (200, stored)})

    result = _run_sync(["bundle", "pull"], connector_url, signed_in_account)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"bundle": stored}


def test_bundle_pull_leaves_the_key_check_out_of_a_bundle_that_carries_none(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, _requests = scripted_connector_stub({"GET /sync/bundle": (200, _bundle_json())})

    result = _run_sync(["bundle", "pull"], connector_url, signed_in_account)

    assert result.exit_code == 0, result.output
    # Exactly the connector's answer: no key_check member, not a null one.
    assert json.loads(result.stdout) == {"bundle": _bundle_json()}


def test_bundle_push_sends_the_bundle_with_its_key_check_and_no_condition(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, requests = scripted_connector_stub({"PUT /sync/bundle": (200, {"status": "ok"})})
    pushed = {**_bundle_json(), "key_check": _KEY_CHECK}

    result = _run_sync(["bundle", "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"status": "ok"}
    assert requests == [("PUT", "/sync/bundle", pushed)]


def test_bundle_push_if_absent_asks_for_a_create_only_write(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, requests = scripted_connector_stub({"PUT /sync/bundle": (200, {"status": "ok"})})

    result = _run_sync(["bundle", "push", "--if-absent"], connector_url, signed_in_account, _bundle_json())

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"status": "ok"}
    assert [(method, path) for method, path, _body in requests] == [("PUT", "/sync/bundle?if_absent=true")]


def test_bundle_push_if_absent_reports_a_bundle_that_already_exists(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, _requests = scripted_connector_stub({"PUT /sync/bundle": _refusal("bundle_exists")})

    result = _run_sync(["bundle", "push", "--if-absent"], connector_url, signed_in_account, _bundle_json())

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "error": "refused: bundle_exists",
        "error_class": "ImbueCloudKeyBundleExistsError",
        "code": "bundle_exists",
    }


def test_bundle_push_if_wrapped_dek_reaches_the_connector_as_the_value_given(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, requests = scripted_connector_stub({"PUT /sync/bundle": (200, {"status": "ok"})})

    result = _run_sync(
        ["bundle", "push", "--if-wrapped-dek", _WRAPPED_DEK_WITH_RESERVED_CHARACTERS],
        connector_url,
        signed_in_account,
        _bundle_json(),
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"status": "ok"}
    query = urlsplit(requests[0][1]).query
    # Decoded the way the connector decodes a query string, where a bare "+" is a space.
    assert parse_qs(query) == {"if_wrapped_dek": [_WRAPPED_DEK_WITH_RESERVED_CHARACTERS]}
    assert "+" not in query


def test_bundle_push_if_wrapped_dek_reports_a_bundle_that_changed(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, _requests = scripted_connector_stub({"PUT /sync/bundle": _refusal("bundle_changed")})

    result = _run_sync(
        ["bundle", "push", "--if-wrapped-dek", "d3JhcHBlZA=="], connector_url, signed_in_account, _bundle_json()
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "error": "refused: bundle_changed",
        "error_class": "ImbueCloudKeyBundleChangedError",
        "code": "bundle_changed",
    }


def test_bundle_push_refuses_both_conditions_before_any_call() -> None:
    result = CliRunner().invoke(
        sync, ["bundle", "push", "--if-absent", "--if-wrapped-dek", "d3JhcHBlZA=="], input=json.dumps(_bundle_json())
    )

    assert result.exit_code == 2
    assert json.loads(result.stderr) == {
        "error": "--if-absent and --if-wrapped-dek cannot both be given",
        "error_class": "UsageError",
    }


def test_records_push_passes_the_sealing_key_check_through_and_prints_the_stored_record(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, requests = scripted_connector_stub({_RECORD_ROUTE: (200, _record_json(revision=2))})
    pushed = {
        "host_id": "host-1",
        "agent_id": "agent-1",
        "provider_kind": "imbue_cloud_alice",
        "state": "active",
        "revision": 2,
        "encrypted_secrets": "c2VhbGVkLXJlY29yZA==",
        "sealing_key_check": _KEY_CHECK,
    }

    result = _run_sync(["records", "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 0, result.output
    assert requests == [("PUT", "/sync/records/by-workspace/agent-1", pushed)]
    # The member belongs to the request alone: the stored record has none.
    assert json.loads(result.stdout) == _record_json(revision=2)


def test_documents_push_passes_the_sealing_key_check_through_and_prints_the_stored_document(
    scripted_connector_stub: _ScriptedConnectorStub, signed_in_account: ImbueCloudAccount
) -> None:
    connector_url, requests = scripted_connector_stub({_DOCUMENT_ROUTE: (200, _document_json(revision=1))})
    pushed = {
        "kind": "connection",
        "doc_id": "conn-1",
        "metadata": {"alias": "work"},
        "encrypted_payload": "c2VhbGVkLWRvYw==",
        "state": "active",
        "revision": 1,
        "sealing_key_check": _KEY_CHECK,
    }

    result = _run_sync(["documents", "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 0, result.output
    assert requests == [("PUT", "/sync/documents/connection/conn-1", pushed)]
    assert json.loads(result.stdout) == _document_json(revision=1)


@pytest.mark.parametrize(
    ("verb", "route", "pushed"),
    [
        ("records", _RECORD_ROUTE, _record_json(revision=2)),
        ("documents", _DOCUMENT_ROUTE, _document_json(revision=2)),
    ],
)
@pytest.mark.parametrize(
    ("code", "expected_error"),
    [
        (
            "key_not_current",
            {
                "error": "refused: key_not_current",
                "error_class": "ImbueCloudKeyNotCurrentError",
                "code": "key_not_current",
            },
        ),
        (
            "master_password_required",
            {
                "error": "refused: master_password_required",
                "error_class": "ImbueCloudMasterPasswordRequiredError",
                "code": "master_password_required",
                "records": [],
                "documents": [],
            },
        ),
    ],
)
def test_a_push_whose_blob_does_not_fit_the_accounts_key_is_reported_by_its_class_and_code(
    scripted_connector_stub: _ScriptedConnectorStub,
    signed_in_account: ImbueCloudAccount,
    verb: str,
    route: str,
    pushed: dict[str, object],
    code: str,
    expected_error: dict[str, object],
) -> None:
    connector_url, _requests = scripted_connector_stub({route: _refusal(code)})

    result = _run_sync([verb, "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 1
    assert json.loads(result.stderr) == expected_error


@pytest.mark.parametrize(
    ("verb", "route", "pushed", "code", "stored"),
    [
        (
            "records",
            _RECORD_ROUTE,
            _record_json(revision=2),
            "record_format_too_new",
            {**_record_json(revision=4), "record_format": 2},
        ),
        (
            "documents",
            _DOCUMENT_ROUTE,
            _document_json(revision=2),
            "document_format_too_new",
            {**_document_json(revision=4), "document_format": 2},
        ),
    ],
)
def test_a_push_refused_as_too_new_carries_the_stored_row(
    scripted_connector_stub: _ScriptedConnectorStub,
    signed_in_account: ImbueCloudAccount,
    verb: str,
    route: str,
    pushed: dict[str, object],
    code: str,
    stored: dict[str, object],
) -> None:
    connector_url, _requests = scripted_connector_stub({route: _refusal(code, stored=stored)})

    result = _run_sync([verb, "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "error": f"refused: {code}",
        "error_class": "ImbueCloudRecordFormatTooNewError",
        "stored": stored,
    }


@pytest.mark.parametrize(
    ("verb", "route", "pushed", "stored"),
    [
        ("records", _RECORD_ROUTE, _record_json(revision=2), _record_json(revision=4)),
        ("documents", _DOCUMENT_ROUTE, _document_json(revision=2), _document_json(revision=4)),
    ],
)
def test_a_push_that_lost_the_revision_race_still_carries_the_stored_row(
    scripted_connector_stub: _ScriptedConnectorStub,
    signed_in_account: ImbueCloudAccount,
    verb: str,
    route: str,
    pushed: dict[str, object],
    stored: dict[str, object],
) -> None:
    connector_url, _requests = scripted_connector_stub({route: _refusal("revision_conflict", stored=stored)})

    result = _run_sync([verb, "push"], connector_url, signed_in_account, pushed)

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "error": "refused: revision_conflict",
        "error_class": "ImbueCloudSyncConflictError",
        "stored": stored,
    }
