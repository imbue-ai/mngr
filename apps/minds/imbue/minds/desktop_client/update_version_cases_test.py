"""The backend's update detection and ``minds-v*`` version rules against ``frontend/update-version-cases.json``,
the cases the front end runs through its own (``src/platform/workspace/updateRow.test.ts`` and
``updateRecords.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other implementation runs
here unchanged.
"""

import itertools
import json
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.minds.desktop_client.minds_version import MindsVersion
from imbue.minds.desktop_client.minds_version import parse_minds_version
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.desktop_client.workspace_update_state import OLDEST_IN_PLACE_UPDATABLE_VERSION
from imbue.minds.desktop_client.workspace_update_state import SECURITY_FLOOR_VERSION
from imbue.minds.desktop_client.workspace_update_state import derive_update_detection

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "update-version-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())


def _version(ref: str) -> MindsVersion:
    parsed = parse_minds_version(ref)
    assert parsed is not None, f"{ref!r} should parse as a minds-v* version"
    return parsed


def test_the_shared_cases_were_written_for_the_floors_this_app_holds() -> None:
    assert _CASES_DOCUMENT["oldest_in_place_updatable_version"] == OLDEST_IN_PLACE_UPDATABLE_VERSION
    assert _CASES_DOCUMENT["security_floor_version"] == SECURITY_FLOOR_VERSION


def test_the_shared_detections_name_every_channel() -> None:
    channels = {str(channel) for channel in ReleaseChannel}
    assert all(set(case["availability"]) == channels for case in _CASES_DOCUMENT["detections"])


@pytest.mark.parametrize(
    "case",
    _CASES_DOCUMENT["detections"],
    ids=lambda case: f"{case['workspace_ref']!r} against {case['ceiling_ref']!r}",
)
def test_a_workspace_reads_against_a_ceiling_as_the_shared_case_says(case: Mapping[str, Any]) -> None:
    detections = {
        str(channel): derive_update_detection(case["workspace_ref"], case["ceiling_ref"], channel=channel)
        for channel in ReleaseChannel
    }

    assert {channel: str(detection.availability) for channel, detection in detections.items()} == case["availability"]
    assert {
        None if detection.unknown_reason is None else str(detection.unknown_reason)
        for detection in detections.values()
    } == {case["unknown_reason"]}


@pytest.mark.parametrize("tags", _CASES_DOCUMENT["ascending"], ids=lambda tags: f"{tags[0]} to {tags[-1]}")
def test_versions_sort_as_the_shared_ascending_list_says(tags: Sequence[str]) -> None:
    versions = [_version(tag) for tag in tags]

    for (lower_index, lower), (upper_index, upper) in itertools.combinations(enumerate(versions), 2):
        assert lower < upper, f"{tags[lower_index]} should sort before {tags[upper_index]}"
        assert not upper < lower, f"{tags[upper_index]} should not sort before {tags[lower_index]}"
    assert not any(version < version for version in versions)


@pytest.mark.parametrize("refs", _CASES_DOCUMENT["same_version"], ids=lambda refs: refs[0])
def test_refs_of_one_version_read_as_the_same_version(refs: Sequence[str]) -> None:
    versions = [_version(ref) for ref in refs]

    assert all(version == versions[0] for version in versions)
    assert not any(first < second for first, second in itertools.permutations(versions, 2))


@pytest.mark.parametrize("ref", _CASES_DOCUMENT["not_versions"], ids=repr)
def test_a_ref_that_is_no_release_has_no_version(ref: str | None) -> None:
    assert parse_minds_version(ref) is None
