"""Verify the backend and the front end are built with the same highest workspace compatibility number, and
refuse a workspace above it in the same words.

Each refuses to act inside a workspace whose template names a higher number, and neither may fall back to an
older path there. A build whose two halves disagreed would have one half refuse a workspace the other half
still runs its older commands in. The refusal reaches one page from either half, so the two say it in one
sentence: the installed app's, since the backend only ever runs behind one.

The front end also has to know the backend's refusal when it sees one, and tells it from a workspace it could
not reach by the refusal's status and code. And both read a workspace's status in one shape, by its schema
number: a half that knew a lower one would read as too new a workspace the other half works with.
"""

import json
import re
from pathlib import Path
from typing import Final

from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_SCHEMA

_FRONT_END_PLATFORM_DIR: Final[Path] = Path(__file__).resolve().parents[2] / "frontend" / "src" / "platform"
_FRONT_END_ROUTES_PATH: Final[Path] = _FRONT_END_PLATFORM_DIR / "workspace" / "routes.ts"
_FRONT_END_CONSTANT: Final[re.Pattern[str]] = re.compile(
    r"^export const SUPPORTED_WORKSPACE_COMPATIBILITY = (\d+);$", re.MULTILINE
)


def test_the_backend_and_the_front_end_know_the_same_highest_compatibility_number() -> None:
    matches = _FRONT_END_CONSTANT.findall(_FRONT_END_ROUTES_PATH.read_text())

    assert len(matches) == 1, f"expected one SUPPORTED_WORKSPACE_COMPATIBILITY in {_FRONT_END_ROUTES_PATH}"
    assert int(matches[0]) == SUPPORTED_WORKSPACE_COMPATIBILITY


_FRONT_END_SENTENCE_LEAD: Final[re.Pattern[str]] = re.compile(r'const NEWER_WORKSPACE_LEAD =\s*"([^"]+)";')
_FRONT_END_INSTALLED_APP_ENDING: Final[re.Pattern[str]] = re.compile(
    r'gettingCurrent === "UPDATE_APP"\s*\? `\$\{NEWER_WORKSPACE_LEAD\}( [^`]+)`'
)


def test_the_backend_refuses_a_workspace_that_is_too_new_in_the_front_ends_words_for_an_installed_app() -> None:
    source = _FRONT_END_ROUTES_PATH.read_text()
    leads = _FRONT_END_SENTENCE_LEAD.findall(source)
    endings = _FRONT_END_INSTALLED_APP_ENDING.findall(source)

    assert len(leads) == 1 and len(endings) == 1, (
        f"expected one sentence for an installed app in {_FRONT_END_ROUTES_PATH}"
    )
    assert leads[0] + endings[0] == NEWER_WORKSPACE_SENTENCE


_FRONT_END_STATUS_SCHEMA: Final[re.Pattern[str]] = re.compile(
    r"^(?:export )?const WORKSPACE_STATUS_SCHEMA = (\d+);$", re.MULTILINE
)


def test_the_backend_and_the_front_end_read_a_workspaces_status_in_the_same_schema() -> None:
    matches = _FRONT_END_STATUS_SCHEMA.findall(_FRONT_END_ROUTES_PATH.read_text())

    assert len(matches) == 1, f"expected one WORKSPACE_STATUS_SCHEMA in {_FRONT_END_ROUTES_PATH}"
    assert int(matches[0]) == WORKSPACE_STATUS_SCHEMA


_FRONT_END_REFUSALS_PATH: Final[Path] = _FRONT_END_PLATFORM_DIR / "workspace" / "refusals.ts"
_FRONT_END_REFUSAL_CODE: Final[re.Pattern[str]] = re.compile(
    r'^export const NEWER_WORKSPACE_CODE = "([^"]+)";$', re.MULTILINE
)


def test_the_front_end_knows_the_backends_refusal_of_a_workspace_that_is_too_new_by_the_code_it_carries() -> None:
    matches = _FRONT_END_REFUSAL_CODE.findall(_FRONT_END_REFUSALS_PATH.read_text())
    refusal = json.loads(make_newer_workspace_response().get_data(as_text=True))

    assert len(matches) == 1, f"expected one NEWER_WORKSPACE_CODE in {_FRONT_END_REFUSALS_PATH}"
    assert matches[0] == refusal["code"]


_FRONT_END_DESKTOP_ROUTES_PATH: Final[Path] = _FRONT_END_PLATFORM_DIR / "desktop" / "workspace" / "routes.ts"
_FRONT_END_REFUSAL_STATUS: Final[re.Pattern[str]] = re.compile(
    r"^const NEWER_WORKSPACE_REFUSAL_STATUS = (\d+);$", re.MULTILINE
)


def test_the_front_end_knows_the_backends_refusal_of_a_workspace_that_is_too_new_by_the_status_it_answers() -> None:
    matches = _FRONT_END_REFUSAL_STATUS.findall(_FRONT_END_DESKTOP_ROUTES_PATH.read_text())

    assert len(matches) == 1, f"expected one NEWER_WORKSPACE_REFUSAL_STATUS in {_FRONT_END_DESKTOP_ROUTES_PATH}"
    assert int(matches[0]) == make_newer_workspace_response().status_code
