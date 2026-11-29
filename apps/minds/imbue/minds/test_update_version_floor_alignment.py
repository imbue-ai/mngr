"""Verify the backend and the front end hold the same two version floors of a workspace's updates.

The front end classifies a workspace that holds its own update settings, and the backend one on an older
template, each against the oldest version an update still applies to in place and against the oldest version
with no known security issue. A release that raises a floor in one half alone would badge the same workspace
differently depending on its template.
"""

import re
from pathlib import Path
from typing import Final

import pytest

from imbue.minds.desktop_client.workspace_update_state import OLDEST_IN_PLACE_UPDATABLE_VERSION
from imbue.minds.desktop_client.workspace_update_state import SECURITY_FLOOR_VERSION

_FRONT_END_ROW_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "platform" / "workspace" / "updateRow.ts"
)


@pytest.mark.parametrize(
    ("name", "backend_value"),
    (
        ("OLDEST_IN_PLACE_UPDATABLE_VERSION", OLDEST_IN_PLACE_UPDATABLE_VERSION),
        ("SECURITY_FLOOR_VERSION", SECURITY_FLOOR_VERSION),
    ),
)
def test_the_backend_and_the_front_end_hold_the_same_version_floor(name: str, backend_value: str) -> None:
    matches = re.findall(rf'^export const {name} = "([^"]+)";$', _FRONT_END_ROW_PATH.read_text(), re.MULTILINE)

    assert matches == [backend_value]
