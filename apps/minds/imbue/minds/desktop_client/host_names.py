"""Host-name derivation for the workspace create flow.

Imbue Studio derives a short, pretty host-name slug from the user's arbitrary
display name. When the user leaves the create form's "Name" field empty, the
workspace is named for its owner ("Gleb's Workspace", "Gleb's Workspace 2", ...),
or "Workspace", "Workspace 2", ... when the create has no account, and its host
name is the slug of that name. An operator can replace the automatic name with
a fixed host-name base (``MINDS_DEFAULT_WORKSPACE_NAME_BASE``).

The web's lifecycle code makes the same names in TypeScript
(``frontend/src/platform/web/lifecycle/duplicateName.ts``), and
``frontend/host-name-cases.json`` holds the two to the same host name for every name.
"""

import re
from collections.abc import Collection
from collections.abc import Mapping
from typing import Final

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.errors import DefaultWorkspaceNameBaseError
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import InvalidName
from imbue.mngr.primitives import MAX_HOST_NAME_LENGTH

# Replaces the generic base of an automatic workspace name: a create with no name is then
# named the base itself, numbered only once that is taken.
DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR: Final[str] = "MINDS_DEFAULT_WORKSPACE_NAME_BASE"
# Leaves a configured base room for the number a taken name gets.
_CONFIGURED_HOST_NAME_BASE_MAX_LENGTH: Final[int] = MAX_HOST_NAME_LENGTH - 4

# The noun of an automatic workspace name: "Gleb's Workspace", or this alone without an owner.
AUTOMATIC_WORKSPACE_NAME_NOUN: Final[str] = "Workspace"
# Of the name and of its slug: keeps the slug of "<name>'s Workspace <number>" within the slug cap, so a
# number of up to four digits is never cut off.
_OWNER_FIRST_NAME_MAX_LENGTH: Final[int] = 15

# The slug target is well under mngr's ``HostName`` hard cap.
_MINDS_HOST_NAME_SLUG_MAX_LENGTH: Final[int] = 32
_NON_SLUG_CHARS_RE: Final = re.compile(r"[^a-z0-9]+")
_EMAIL_WORD_RE: Final = re.compile(r"[A-Za-z0-9]+")


class CreateWorkspaceName(FrozenModel):
    """The display name a new workspace is created under and the host name of its machine."""

    display_name: str = Field(description="Human-readable workspace name")
    host_name: HostName = Field(description="Host-name slug of the workspace's machine")


@pure
def _collapse_to_slug_characters(text: str) -> str:
    """Lowercase ``text`` and replace every run of non-alphanumeric characters with a single dash."""
    return _NON_SLUG_CHARS_RE.sub("-", text.strip().lower()).strip("-")


def normalize_host_name_slug(text: str) -> HostName:
    """Convert an arbitrary human-readable name into a normalized host-name slug.

    Lowercases, replaces every run of non-alphanumeric characters with a single
    dash, trims leading/trailing dashes, and truncates to the slug length cap.
    Raises ``InvalidName`` if the result is empty (e.g. the input was all
    emoji/punctuation).
    """
    truncated = _collapse_to_slug_characters(text)[:_MINDS_HOST_NAME_SLUG_MAX_LENGTH].strip("-")
    if not truncated:
        raise InvalidName("Workspace name must include at least one letter or number.")
    return HostName(truncated)


def read_configured_host_name_base(environ: Mapping[str, str]) -> HostName | None:
    """The operator's base for automatic workspace names, or None when the variable is unset or empty.

    The base is normalized to slug characters but, unlike a typed name, never
    shortened: the name a create gets is the whole base, so a base too long to
    be one is refused. Raises ``DefaultWorkspaceNameBaseError`` naming the
    variable for a value with no letter or number, or one too long.
    """
    configured = environ.get(DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR, "")
    if not configured:
        return None
    slug = _collapse_to_slug_characters(configured)
    if not slug:
        raise DefaultWorkspaceNameBaseError(
            f"{DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR}={configured!r} is not a usable workspace name base: "
            "it must include at least one letter or number."
        )
    if len(slug) > _CONFIGURED_HOST_NAME_BASE_MAX_LENGTH:
        raise DefaultWorkspaceNameBaseError(
            f"{DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR}={configured!r} is not a usable workspace name base: "
            f"it must be at most {_CONFIGURED_HOST_NAME_BASE_MAX_LENGTH} characters."
        )
    return HostName(slug)


@pure
def make_unique_host_name(base: str, existing_host_names: Collection[str]) -> HostName:
    """Return ``base`` when it is not in ``existing_host_names``, else the smallest free ``base-2``, ``base-3``, ...

    Raises ``InvalidName`` if ``base`` is not a valid ``HostName``; appending ``-N`` to a valid base stays valid.
    """
    existing = set(existing_host_names)
    if base not in existing:
        return HostName(base)
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return HostName(f"{base}-{n}")


@pure
def owner_first_name_for_workspace_names(account_display_name: str | None, account_email: str) -> str | None:
    """The owner name an automatic workspace name is made for, or None when there is none to use.

    The first word of the account's display name when it has a letter or digit a
    host name can hold, else the first run of letters and digits of the email
    address's local part, capitalized. Cut until its slug is short enough to keep
    the automatic name's slug within the cap.
    """
    display_words = (account_display_name or "").split()
    if display_words:
        first_word = display_words[0][:_OWNER_FIRST_NAME_MAX_LENGTH]
        # A letter can make a longer slug than itself: "\u0130" lowercases to two characters.
        while len(_collapse_to_slug_characters(first_word)) > _OWNER_FIRST_NAME_MAX_LENGTH:
            first_word = first_word[:-1]
        if _collapse_to_slug_characters(first_word):
            return first_word
    email_word = _EMAIL_WORD_RE.search(account_email.split("@", 1)[0])
    if email_word is None:
        return None
    word = email_word.group(0)[:_OWNER_FIRST_NAME_MAX_LENGTH]
    return word[0].upper() + word[1:]


@pure
def make_automatic_workspace_name(
    owner_first_name: str | None,
    existing_host_names: Collection[str],
    existing_display_names: Collection[str],
) -> CreateWorkspaceName:
    """The first of "<owner>'s Workspace", "<owner>'s Workspace 2", ... whose name and host name are both free.

    Without an owner the names are "Workspace", "Workspace 2", .... The host name
    is the name's slug, and display names are compared in any case of letters.
    A gap left by a destroyed workspace is reused before a higher number.
    Raises ``InvalidName`` when no candidate is free, which takes a number long
    enough to be cut off the host name.
    """
    base = (
        AUTOMATIC_WORKSPACE_NAME_NOUN
        if owner_first_name is None
        else f"{owner_first_name}'s {AUTOMATIC_WORKSPACE_NAME_NOUN}"
    )
    taken_host_names = set(existing_host_names)
    taken_display_names = {name.strip().lower() for name in existing_display_names}
    # Each name in use blocks at most one number, so one of these is free unless its number is cut off.
    candidate_count = len(taken_host_names) + len(taken_display_names) + 1
    candidates = (
        CreateWorkspaceName(display_name=display_name, host_name=normalize_host_name_slug(display_name))
        for display_name in (base if number == 1 else f"{base} {number}" for number in range(1, candidate_count + 1))
    )
    free_name = next(
        (
            candidate
            for candidate in candidates
            if candidate.host_name not in taken_host_names
            and candidate.display_name.lower() not in taken_display_names
        ),
        None,
    )
    if free_name is None:
        raise InvalidName("No automatic workspace name is free. Enter a name for the workspace.")
    return free_name


def resolve_create_workspace_name(
    submitted_name: str,
    owner_first_name: str | None,
    existing_host_names: Collection[str],
    existing_display_names: Collection[str],
    configured_host_name_base: HostName | None,
) -> CreateWorkspaceName:
    """Resolve the display name and host name for a new workspace.

    Resolution order:

    1. the user-submitted name, if any, as the display name, with its slug as
       the host name (lowercased, non-alphanumeric runs collapsed to
       dashes, truncated);
    2. with a configured base, the base itself when it is not already in
       ``existing_host_names``, else the smallest free ``base-N`` from 2, as
       both names;
    3. the automatic name made for ``owner_first_name``
       (``make_automatic_workspace_name``).

    The submitted name is never uniquified -- an explicit collision is the
    API's 409 to reject, not ours to silently rename (a duplicate name fails
    the ``mngr create`` pre-flight). Only the generated names consult the
    names in use to pick a free one.

    Raises ``InvalidName`` if a non-empty submitted name normalizes to an empty
    slug (e.g. all punctuation/emoji), or if no automatic name is free.
    """
    if submitted_name:
        return CreateWorkspaceName(display_name=submitted_name, host_name=normalize_host_name_slug(submitted_name))
    if configured_host_name_base is not None:
        configured_host_name = make_unique_host_name(configured_host_name_base, existing_host_names)
        return CreateWorkspaceName(display_name=str(configured_host_name), host_name=configured_host_name)
    return make_automatic_workspace_name(owner_first_name, existing_host_names, existing_display_names)
