"""The backend's judgment of whose storage a restic.env names against ``frontend/own-storage-env-cases.json``, the
cases the web client runs through its own (``src/platform/workspace/resticEnv.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other reader runs here
unchanged.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.minds.desktop_client.backup_env_store import holds_own_storage_credentials
from imbue.minds.desktop_client.backup_env_store import is_own_storage_env

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "own-storage-env-cases.json"
_CASES: Final[list[dict[str, Any]]] = json.loads(_CASES_PATH.read_text())["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[case["name"] for case in _CASES])
def test_an_env_is_for_storage_of_the_users_own_exactly_where_its_shared_case_says(case: Mapping[str, Any]) -> None:
    assert is_own_storage_env(case["env"]) is case["is_own_storage"]


def test_the_shared_cases_hold_storage_of_each_kind() -> None:
    assert {case["is_own_storage"] for case in _CASES} == {True, False}


def test_a_workspace_holds_own_storage_credentials_when_any_it_uses_or_keeps_is_for_storage_of_the_users_own() -> None:
    imbue_cloud_env = next(case["env"] for case in _CASES if not case["is_own_storage"])
    own_storage_env = next(case["env"] for case in _CASES if case["is_own_storage"])

    assert not holds_own_storage_credentials(None, None)
    assert not holds_own_storage_credentials(imbue_cloud_env, {"another": imbue_cloud_env})
    assert holds_own_storage_credentials(own_storage_env, None)
    assert holds_own_storage_credentials(imbue_cloud_env, {"left": own_storage_env})
    assert holds_own_storage_credentials(None, {"left": own_storage_env})
