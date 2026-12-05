"""What a sealed blob says of the row it was sealed for.

An account's sealed blobs (a workspace record's encrypted part, a
connection's payload) are ciphertext the connector stores and answers. Under
a master password's key it can neither read one nor make one, but it could
answer a blob on another row than the one it was sealed for: the part of one
workspace's record on another's, whose device would then use the first
workspace's keys and backup credentials for the second.

So each blob names its row inside what is encrypted, in the member
``sealed_for``, and a client that opens a blob on any other row takes it as
unreadable. A record's part also names the provider the workspace was on when
the part was first sealed, which is what tells a part only a master password
may protect from one that names Imbue Cloud, whatever the record's own field
says now (``specs/master-password/spec.md``, section 5.3).

``apps/minds/frontend/secrets-encryption-cases.json`` holds the cases a
record's part is held to on both clients (``sealed_for``).
"""

from collections.abc import Mapping
from typing import Any
from typing import Final

from imbue.imbue_common.pure import pure

SEALED_FOR_KEY: Final[str] = "sealed_for"

_USER_ID_KEY: Final[str] = "user_id"
_WORKSPACE_ID_KEY: Final[str] = "workspace_id"
_PROVIDER_KIND_KEY: Final[str] = "provider_kind"
_DOCUMENT_KIND_KEY: Final[str] = "kind"
_DOCUMENT_ID_KEY: Final[str] = "doc_id"


@pure
def provider_kind_sealed_in(secrets: Mapping[str, Any]) -> str | None:
    """The provider a record's part names the workspace as on when it was first sealed, or None when it names none."""
    sealed_for = secrets.get(SEALED_FOR_KEY)
    provider_kind = sealed_for.get(_PROVIDER_KIND_KEY) if isinstance(sealed_for, Mapping) else None
    return provider_kind if isinstance(provider_kind, str) else None


@pure
def record_part_sealed_for(
    secrets: Mapping[str, Any],
    user_id: str,
    # None for a part sealed before its workspace has an id, which the web does for a workspace it is creating.
    workspace_id: str | None,
    # The provider the record names now, which a part that names none yet takes.
    provider_kind: str,
) -> dict[str, Any]:
    """A record's part naming the row it is about to be sealed for.

    The provider a part already names is kept: the record's own field is the
    connector's to answer, so only the client that first seals a part, from
    what it knows of the workspace, says which provider it is on. The empty
    provider, which a record that names none is written with, is kept as any
    other is.
    """
    sealed_provider_kind = provider_kind_sealed_in(secrets)
    return {
        **secrets,
        SEALED_FOR_KEY: {
            _USER_ID_KEY: user_id,
            _WORKSPACE_ID_KEY: workspace_id,
            _PROVIDER_KIND_KEY: provider_kind if sealed_provider_kind is None else sealed_provider_kind,
        },
    }


@pure
def is_record_part_sealed_for(secrets: Mapping[str, Any], user_id: str, workspace_id: str) -> bool:
    """Whether a record's part, once opened, is one for this account's record of this workspace.

    A part that names an account and no workspace was sealed by the web for a
    workspace it was creating, and is any record's of that account until a
    client writes it again.
    """
    # CLEANUP: take a part that names no row as one sealed for another, once no desktop from before
    # ``sealed_for`` is supported (minds-v0.10.8 is the last such release) and the parts of the accounts that
    # had a master password before then have been written again.
    if SEALED_FOR_KEY not in secrets:
        return True
    sealed_for = secrets[SEALED_FOR_KEY]
    if not isinstance(sealed_for, Mapping) or sealed_for.get(_USER_ID_KEY) != user_id:
        return False
    return sealed_for.get(_WORKSPACE_ID_KEY) in (workspace_id, None)


@pure
def document_payload_sealed_for(payload: Mapping[str, Any], user_id: str, kind: str, doc_id: str) -> dict[str, Any]:
    """An account document's payload naming the row it is about to be sealed for."""
    return {
        **payload,
        SEALED_FOR_KEY: {_USER_ID_KEY: user_id, _DOCUMENT_KIND_KEY: kind, _DOCUMENT_ID_KEY: doc_id},
    }


@pure
def is_document_payload_sealed_for(payload: Mapping[str, Any], user_id: str, kind: str, doc_id: str) -> bool:
    """Whether an account document's payload, once opened, is one for this account's document of this kind and id.

    Only what names the row is compared, so a payload a later release sealed
    with more in ``sealed_for`` than this one knows is still that document's.
    """
    # CLEANUP: take a payload that names no row as one sealed for another, when a record's part is.
    if SEALED_FOR_KEY not in payload:
        return True
    sealed_for = payload[SEALED_FOR_KEY]
    return (
        isinstance(sealed_for, Mapping)
        and sealed_for.get(_USER_ID_KEY) == user_id
        and sealed_for.get(_DOCUMENT_KIND_KEY) == kind
        and sealed_for.get(_DOCUMENT_ID_KEY) == doc_id
    )


@pure
def without_sealed_for(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A payload's own contents, without the row it names."""
    return {name: value for name, value in payload.items() if name != SEALED_FOR_KEY}
