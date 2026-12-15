"""The backend's name and host name for a new workspace against ``frontend/host-name-cases.json``, the cases the web's
lifecycle code runs through its own naming (``src/platform/web/lifecycle/hostNameCases.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other maker runs here
unchanged.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.minds.desktop_client.host_names import _MINDS_HOST_NAME_SLUG_MAX_LENGTH
from imbue.minds.desktop_client.host_names import owner_first_name_for_workspace_names
from imbue.minds.desktop_client.host_names import resolve_create_workspace_name
from imbue.mngr.primitives import InvalidName

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "host-name-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())
_CASES: Final[list[dict[str, Any]]] = _CASES_DOCUMENT["cases"]


def _outcome_of(case: Mapping[str, Any]) -> dict[str, str | None]:
    """What a create makes of the case's name, in the shape of the outcome the case expects."""
    owner = case.get("owner")
    try:
        resolved = resolve_create_workspace_name(
            submitted_name=case["typed"],
            owner_first_name=None
            if owner is None
            else owner_first_name_for_workspace_names(owner["display_name"], owner["email"]),
            existing_host_names=case["host_names_in_use"],
            existing_display_names=case.get("display_names_in_use", []),
            configured_host_name_base=None,
        )
    except InvalidName as e:
        outcome: dict[str, str | None] = {"host_name": None, "refusal": str(e), "workspace_name": None}
    else:
        outcome = {"host_name": str(resolved.host_name), "refusal": None, "workspace_name": resolved.display_name}
    return {key: value for key, value in outcome.items() if key != "workspace_name" or "workspace_name" in case}


def _expected_of(case: Mapping[str, Any]) -> dict[str, str | None]:
    return {key: case[key] for key in ("host_name", "refusal", "workspace_name") if key in case}


def test_the_shared_cases_were_written_for_the_cap_this_app_cuts_a_host_name_at() -> None:
    assert _CASES_DOCUMENT["slug_max_length"] == _MINDS_HOST_NAME_SLUG_MAX_LENGTH


def test_the_shared_cases_hold_a_name_cut_at_the_cap_a_name_that_is_refused_and_a_name_left_empty() -> None:
    assert any(
        len(case["typed"]) > _MINDS_HOST_NAME_SLUG_MAX_LENGTH
        and case["host_name"] is not None
        and len(case["host_name"]) == _MINDS_HOST_NAME_SLUG_MAX_LENGTH
        for case in _CASES
    )
    assert any(case["refusal"] is not None for case in _CASES)
    assert any(case["typed"] == "" for case in _CASES)


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["name"])
def test_a_new_workspaces_host_name_is_what_the_shared_case_says(case: Mapping[str, Any]) -> None:
    assert _outcome_of(case) == _expected_of(case)
