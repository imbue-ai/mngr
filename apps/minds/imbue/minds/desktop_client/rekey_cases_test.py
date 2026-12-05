import json
from base64 import b64decode
from base64 import b64encode
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.minds.desktop_client.imbue_cloud_cli import SealedBlobsCliInfo
from imbue.minds.desktop_client.master_password import DefaultKeyForImbueCloudParts
from imbue.minds.desktop_client.master_password import REKEY_REBUILD_LIMIT
from imbue.minds.desktop_client.master_password import build_rekey_request
from imbue.minds.desktop_client.master_password import find_removal_blockers
from imbue.mngr_imbue_cloud.data_types import SyncRekeyRequest

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "rekey-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())
_CASES: Final[list[dict[str, Any]]] = _CASES_DOCUMENT["cases"]


def _plaintext_of(encoded_blob: str | None, key: bytes) -> str | None:
    return decrypt_secrets(key, b64decode(encoded_blob)).decode("utf-8") if encoded_blob is not None else None


def _request_with_plaintexts(rekey_request: Mapping[str, Any], new_key: bytes) -> dict[str, Any]:
    """A built request in the shape a case expects it: each new blob as the text it decrypts to under the new key."""
    return {
        "expected_wrapped_dek": rekey_request["expected_wrapped_dek"],
        "bundle": rekey_request["bundle"],
        "records": [
            {
                "workspace_id": entry["workspace_id"],
                "revision": entry["revision"],
                "plaintext": _plaintext_of(entry["encrypted_secrets"], new_key),
            }
            for entry in rekey_request["records"]
        ],
        "documents": [
            {
                "kind": entry["kind"],
                "doc_id": entry["doc_id"],
                "revision": entry["revision"],
                "plaintext": _plaintext_of(entry["encrypted_payload"], new_key),
            }
            for entry in rekey_request["documents"]
        ],
        "sealing_key_check": rekey_request["sealing_key_check"],
    }


def _opening_keys_of(case: Mapping[str, Any]) -> tuple[bytes, ...]:
    return tuple(b64decode(encoded) for encoded in case["opening_keys_b64"])


def _default_key_for_imbue_cloud_parts_of(case: Mapping[str, Any]) -> DefaultKeyForImbueCloudParts | None:
    """The default key a case's request tries, on a device whose discovery knows none of the listed workspaces."""
    encoded = case["default_key_for_imbue_cloud_parts_b64"]
    if encoded is None:
        return None
    return DefaultKeyForImbueCloudParts(key=b64decode(encoded), workspace_ids_discovered_elsewhere=frozenset())


def _built_request(case: Mapping[str, Any]) -> dict[str, Any]:
    return build_rekey_request(
        SealedBlobsCliInfo.model_validate(case["listing"]),
        opening_keys=_opening_keys_of(case),
        default_key_for_imbue_cloud_parts=_default_key_for_imbue_cloud_parts_of(case),
        new_key=b64decode(case["new_key_b64"]),
        expected_wrapped_dek=case["expected_wrapped_dek"],
        bundle=case["bundle"],
    )


def test_the_shared_cases_were_written_for_the_rebuild_limit_this_app_has() -> None:
    assert _CASES_DOCUMENT["rebuild_limit"] == REKEY_REBUILD_LIMIT


@pytest.mark.parametrize("case", _CASES, ids=[case["name"] for case in _CASES])
def test_what_stands_in_the_way_of_a_removal_is_what_its_shared_case_lists(case: Mapping[str, Any]) -> None:
    workspace_ids, document_keys = find_removal_blockers(
        SealedBlobsCliInfo.model_validate(case["listing"]), _opening_keys_of(case)
    )

    assert {
        "records": [{"workspace_id": workspace_id} for workspace_id in workspace_ids],
        "documents": [{"kind": kind, "doc_id": doc_id} for kind, doc_id in document_keys],
    } == case["removal_blockers"]


@pytest.mark.parametrize(
    "case",
    [case for case in _CASES if case["expect"]["request"] is not None],
    ids=[case["name"] for case in _CASES if case["expect"]["request"] is not None],
)
def test_a_rekey_is_built_as_its_shared_case_expects(case: Mapping[str, Any]) -> None:
    rekey_request = _built_request(case)

    assert _request_with_plaintexts(rekey_request, b64decode(case["new_key_b64"])) == case["expect"]["request"]


@pytest.mark.parametrize(
    "case",
    [case for case in _CASES if case["expect"]["request"] is None],
    ids=[case["name"] for case in _CASES if case["expect"]["request"] is None],
)
def test_a_case_that_expects_no_request_is_a_removal_that_something_stands_in_the_way_of(
    case: Mapping[str, Any],
) -> None:
    assert case["bundle"] is None
    assert case["removal_blockers"]["records"] or case["removal_blockers"]["documents"]


@pytest.mark.parametrize(
    "case",
    [case for case in _CASES if case["expect"]["request"] is not None],
    ids=[case["name"] for case in _CASES if case["expect"]["request"] is not None],
)
def test_a_built_rekey_is_a_request_the_plugins_command_takes(case: Mapping[str, Any]) -> None:
    """``mngr imbue_cloud sync rekey`` refuses a request with a member missing or one it does not know."""
    rekey_request = _built_request(case)

    parsed = SyncRekeyRequest.model_validate(rekey_request)

    assert parsed.model_dump(mode="json", exclude_unset=True) == rekey_request


def test_a_blob_is_sealed_again_and_never_sent_as_it_was_listed() -> None:
    case = next(case for case in _CASES if case["name"] == "remove_seals_every_part_under_the_default_key")
    listed_blobs = {record["encrypted_secrets"] for record in case["listing"]["records"]}

    rekey_request = _built_request(case)

    assert all(entry["encrypted_secrets"] not in listed_blobs for entry in rekey_request["records"])


def test_a_listed_blob_that_is_not_base64_is_left_as_stored() -> None:
    case = next(case for case in _CASES if case["name"] == "set_seals_every_part_under_the_new_key")
    listing = {
        **case["listing"],
        "records": [{**case["listing"]["records"][0], "encrypted_secrets": "not base64 at all"}],
    }

    rekey_request = _built_request({**case, "listing": listing})

    assert [entry["encrypted_secrets"] for entry in rekey_request["records"]] == [None]


@pytest.mark.parametrize(
    "case",
    [case for case in _CASES if case["expect"]["request"] is not None],
    ids=[case["name"] for case in _CASES if case["expect"]["request"] is not None],
)
def test_a_built_rekey_names_the_key_the_account_is_left_with(case: Mapping[str, Any]) -> None:
    """A set names the key its bundle wraps, by the value the bundle carries, and a removal the key it seals under."""
    rekey_request = _built_request(case)

    new_key_check = b64encode(compute_key_check(b64decode(case["new_key_b64"]))).decode("ascii")
    assert rekey_request["sealing_key_check"] == new_key_check
    if case["bundle"] is not None:
        assert rekey_request["sealing_key_check"] == case["bundle"]["key_check"]
