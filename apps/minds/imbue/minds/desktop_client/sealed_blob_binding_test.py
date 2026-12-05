import pytest

from imbue.minds.desktop_client.sealed_blob_binding import SEALED_FOR_KEY
from imbue.minds.desktop_client.sealed_blob_binding import document_payload_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import is_document_payload_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import is_record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import provider_kind_sealed_in
from imbue.minds.desktop_client.sealed_blob_binding import record_part_sealed_for
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for

_USER_ID = "8f2f1c0e-5a3b-4d7c-9e61-2b7d4c0a9f13"
_ANOTHER_USER_ID = "0d9b6a41-7c2e-4f58-b3a0-6e1f5d8c2a77"
_PAYLOAD = {"payload_format": 1, "token_id": "ak", "token_secret": "as"}


def test_a_documents_payload_names_its_account_kind_and_id_and_is_that_documents_alone() -> None:
    sealed = document_payload_sealed_for(_PAYLOAD, _USER_ID, "connection", "conn-1")

    assert sealed[SEALED_FOR_KEY] == {"user_id": _USER_ID, "kind": "connection", "doc_id": "conn-1"}
    assert is_document_payload_sealed_for(sealed, _USER_ID, "connection", "conn-1")
    assert not is_document_payload_sealed_for(sealed, _USER_ID, "connection", "conn-2")
    assert not is_document_payload_sealed_for(sealed, _USER_ID, "settings", "conn-1")
    assert not is_document_payload_sealed_for(sealed, _ANOTHER_USER_ID, "connection", "conn-1")


def test_a_payload_that_names_more_of_its_document_than_this_app_knows_is_still_that_documents() -> None:
    sealed = document_payload_sealed_for(_PAYLOAD, _USER_ID, "connection", "conn-1")
    sealed_by_a_later_release = {**sealed, SEALED_FOR_KEY: {**sealed[SEALED_FOR_KEY], "rollback_count": 4}}

    assert is_document_payload_sealed_for(sealed_by_a_later_release, _USER_ID, "connection", "conn-1")
    assert not is_document_payload_sealed_for(sealed_by_a_later_release, _USER_ID, "connection", "conn-2")
    assert not is_document_payload_sealed_for(sealed_by_a_later_release, _USER_ID, "settings", "conn-1")
    assert not is_document_payload_sealed_for(sealed_by_a_later_release, _ANOTHER_USER_ID, "connection", "conn-1")


@pytest.mark.parametrize(
    "sealed_for",
    ["not an object", None, ["connection", "conn-1"], {"user_id": _USER_ID, "kind": "connection"}],
    ids=["text", "null", "list", "no-doc-id"],
)
def test_a_payload_whose_sealed_for_does_not_name_a_document_is_no_documents(sealed_for: object) -> None:
    assert not is_document_payload_sealed_for(
        {**_PAYLOAD, SEALED_FOR_KEY: sealed_for}, _USER_ID, "connection", "conn-1"
    )


def test_a_payload_from_before_payloads_named_their_documents_is_still_read() -> None:
    assert is_document_payload_sealed_for(_PAYLOAD, _USER_ID, "connection", "conn-1")


def test_a_payloads_own_contents_are_what_it_was_sealed_with() -> None:
    sealed = document_payload_sealed_for(_PAYLOAD, _USER_ID, "connection", "conn-1")

    assert without_sealed_for(sealed) == _PAYLOAD
    assert without_sealed_for(_PAYLOAD) == _PAYLOAD


def test_a_part_keeps_the_provider_it_was_first_sealed_for_and_takes_the_record_it_is_written_to() -> None:
    first = record_part_sealed_for({"payload_format": 1}, _USER_ID, None, "docker")

    written_again = record_part_sealed_for(first, _USER_ID, "agent-1", "imbue_cloud_alice")

    assert provider_kind_sealed_in(written_again) == "docker"
    assert is_record_part_sealed_for(written_again, _USER_ID, "agent-1")
    assert not is_record_part_sealed_for(written_again, _USER_ID, "agent-2")


def test_a_part_that_names_no_provider_takes_the_one_it_is_sealed_with() -> None:
    assert provider_kind_sealed_in({"payload_format": 1}) is None
    assert provider_kind_sealed_in({SEALED_FOR_KEY: "not an object"}) is None
    assert provider_kind_sealed_in(record_part_sealed_for({}, _USER_ID, "agent-1", "lima")) == "lima"
