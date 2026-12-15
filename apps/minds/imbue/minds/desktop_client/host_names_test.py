import pytest

from imbue.minds.desktop_client.host_names import CreateWorkspaceName
from imbue.minds.desktop_client.host_names import DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR
from imbue.minds.desktop_client.host_names import make_automatic_workspace_name
from imbue.minds.desktop_client.host_names import make_unique_host_name
from imbue.minds.desktop_client.host_names import normalize_host_name_slug
from imbue.minds.desktop_client.host_names import owner_first_name_for_workspace_names
from imbue.minds.desktop_client.host_names import read_configured_host_name_base
from imbue.minds.desktop_client.host_names import resolve_create_workspace_name
from imbue.minds.errors import DefaultWorkspaceNameBaseError
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import InvalidName


def _names(display_name: str, host_name: str) -> CreateWorkspaceName:
    return CreateWorkspaceName(display_name=display_name, host_name=HostName(host_name))


def test_resolve_create_workspace_name_uses_the_submitted_name_and_its_slug() -> None:
    resolved = resolve_create_workspace_name(
        submitted_name="Gleb's Garden",
        owner_first_name="Gleb",
        existing_host_names=set(),
        existing_display_names=set(),
        configured_host_name_base=None,
    )

    assert resolved == _names("Gleb's Garden", "gleb-s-garden")


def test_resolve_create_workspace_name_names_an_unnamed_create_for_its_owner() -> None:
    resolved = resolve_create_workspace_name(
        submitted_name="",
        owner_first_name="Gleb",
        existing_host_names={"workspace"},
        existing_display_names={"Workspace"},
        configured_host_name_base=None,
    )

    assert resolved == _names("Gleb's Workspace", "gleb-s-workspace")


def test_resolve_create_workspace_name_uses_a_configured_base_itself_when_it_is_free() -> None:
    base = HostName("studio-smoke-run-7")

    resolved = resolve_create_workspace_name(
        submitted_name="",
        owner_first_name="Gleb",
        existing_host_names={"gleb-s-workspace"},
        existing_display_names=set(),
        configured_host_name_base=base,
    )

    assert resolved == _names("studio-smoke-run-7", "studio-smoke-run-7")


def test_resolve_create_workspace_name_numbers_a_configured_base_once_it_is_taken() -> None:
    base = HostName("studio-smoke-run-7")

    resolved = resolve_create_workspace_name(
        submitted_name="",
        owner_first_name=None,
        existing_host_names={"studio-smoke-run-7", "studio-smoke-run-7-2"},
        existing_display_names=set(),
        configured_host_name_base=base,
    )

    assert resolved == _names("studio-smoke-run-7-3", "studio-smoke-run-7-3")


def test_resolve_create_workspace_name_prefers_a_submitted_name_over_a_configured_base() -> None:
    resolved = resolve_create_workspace_name(
        submitted_name="My Own Name",
        owner_first_name=None,
        existing_host_names=set(),
        existing_display_names=set(),
        configured_host_name_base=HostName("studio-smoke-run-7"),
    )

    assert resolved == _names("My Own Name", "my-own-name")


def test_an_automatic_name_without_an_owner_is_workspace_then_numbered_from_two() -> None:
    assert make_automatic_workspace_name(None, set(), set()) == _names("Workspace", "workspace")
    assert make_automatic_workspace_name(None, {"workspace"}, set()) == _names("Workspace 2", "workspace-2")


def test_an_automatic_name_takes_the_lowest_number_free_of_both_host_and_display_names() -> None:
    # "Gleb's Workspace" is held by a renamed workspace's display name, number 2 by
    # a host name, and number 4 is a gap left by a destroyed workspace.
    resolved = make_automatic_workspace_name(
        "Gleb",
        existing_host_names={"something-else", "gleb-s-workspace-2", "gleb-s-workspace-3"},
        existing_display_names={"gleb's workspace"},
    )

    assert resolved == _names("Gleb's Workspace 4", "gleb-s-workspace-4")


def test_an_automatic_name_for_an_owner_with_an_accented_letter_keeps_it_and_slugs_what_it_can() -> None:
    resolved = make_automatic_workspace_name("Zo\u00eb", set(), set())

    assert resolved == _names("Zo\u00eb's Workspace", "zo-s-workspace")


@pytest.mark.parametrize(
    ("account_display_name", "account_email", "expected"),
    [
        ("Gleb Smith", "someone@example.com", "Gleb"),
        ("  Gleb  ", "someone@example.com", "Gleb"),
        (None, "gleb.smith+studio@example.com", "Gleb"),
        ("", "gleb@example.com", "Gleb"),
        # A first word with no letter a host name can hold falls back to the email.
        ("\u0413\u043b\u0435\u0431 Smith", "gleb@example.com", "Gleb"),
        ("Bartholomew-Maximilian Smith", "b@example.com", "Bartholomew-Max"),
        # A capital dotted I makes two characters of a slug, so fewer of them fit.
        ("\u0130" * 15, "b@example.com", "\u0130" * 8),
        (None, "...@example.com", None),
    ],
)
def test_owner_first_name_is_the_display_names_first_word_else_the_emails(
    account_display_name: str | None, account_email: str, expected: str | None
) -> None:
    assert owner_first_name_for_workspace_names(account_display_name, account_email) == expected


def test_the_longest_owner_name_keeps_a_four_digit_number_within_the_slug_cap() -> None:
    owner = owner_first_name_for_workspace_names("a" * 40, "")
    assert owner is not None

    assert str(normalize_host_name_slug(f"{owner}'s Workspace 1000")).endswith("-1000")


@pytest.mark.parametrize("environ", [{}, {DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR: ""}])
def test_no_host_name_base_is_configured_when_the_variable_is_unset_or_empty(environ: dict[str, str]) -> None:
    assert read_configured_host_name_base(environ) is None


def test_a_configured_host_name_base_is_normalized_to_slug_characters_and_kept_whole() -> None:
    """A typed name is cut to the slug length; the base is the whole name a create gets, so it is not."""
    long_base = "studio-smoke-20261014t101500z-ab12cd34"

    assert read_configured_host_name_base({DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR: long_base}) == long_base
    assert (
        read_configured_host_name_base({DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR: " Studio  Smoke_7 "}) == "studio-smoke-7"
    )


@pytest.mark.parametrize("unusable", ["!!!", "   ", "a" * 60])
def test_a_host_name_base_that_cannot_be_a_host_name_is_refused_naming_the_variable(unusable: str) -> None:
    with pytest.raises(DefaultWorkspaceNameBaseError, match=DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR):
        read_configured_host_name_base({DEFAULT_WORKSPACE_NAME_BASE_ENV_VAR: unusable})


def test_make_unique_host_name_bare_when_free() -> None:
    assert str(make_unique_host_name("mindtest", set())) == "mindtest"
    assert str(make_unique_host_name("mindtest", {"other"})) == "mindtest"


def test_make_unique_host_name_bare_then_numbered_from_two() -> None:
    # When the bare base is taken, suffixes start at 2 (so the bare name reads
    # as the "first").
    assert str(make_unique_host_name("mindtest", {"mindtest"})) == "mindtest-2"
    assert str(make_unique_host_name("mindtest", {"mindtest", "mindtest-2"})) == "mindtest-3"


def test_an_automatic_name_whose_number_is_cut_off_every_host_name_is_refused() -> None:
    owner = "a" * 40
    with pytest.raises(InvalidName):
        make_automatic_workspace_name(owner, {"a" * 32}, set())
