"""The backend's reading of a workspace's status against ``frontend/workspace-status-cases.json``, the cases the
front end runs through its own reader (``src/platform/workspace/statusCases.test.ts``).

The file is read as it is, with nothing here naming a case, so a case added for the other reader runs here
unchanged.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import httpx2
import pytest

from imbue.minds.desktop_client.testing import answering_forward
from imbue.minds.desktop_client.testing import make_fake_workspace_service_forward_route
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_SCHEMA
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import WorkspaceStatusRead
from imbue.mngr.primitives import AgentId

_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "frontend" / "workspace-status-cases.json"
_CASES_DOCUMENT: Final[dict[str, Any]] = json.loads(_CASES_PATH.read_text())

_AGENT_ID: Final[AgentId] = AgentId.generate()


def _forward_answer(answer: Mapping[str, Any] | None) -> httpx2.Response | Exception:
    if answer is None:
        return httpx2.ConnectError("no answer came")
    return httpx2.Response(answer["status"], text=answer["body"])


def _reading_of(client: WorkspaceRoutesClient, read: WorkspaceStatusRead) -> dict[str, Any]:
    """A reading in the shape of a case's ``reading``."""
    if client.is_status_too_new(_AGENT_ID, read):
        return {"kind": "TOO_NEW"}
    if read.reach is WorkspaceRouteReach.NOT_REACHED:
        return {"kind": "NOT_REACHED"}
    if read.status is None:
        return {"kind": "OLDER_TEMPLATE"}
    initial_data = read.status.initial_data
    return {
        "kind": "SERVED",
        "template_ref": read.status.template_ref,
        "operations": sorted(read.status.operations),
        "compatibility": read.status.compatibility,
        "initial_data": None
        if initial_data is None
        else {
            "state": initial_data.state,
            "detail": initial_data.detail,
            "applied_at": initial_data.applied_at,
        },
    }


def _readings_of(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The reading after each of the case's answers, each read made afresh."""
    requests, handler = answering_forward(*(_forward_answer(step["answer"]) for step in case["steps"]))
    client = WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler))
    readings = [_reading_of(client, client.read_status(_AGENT_ID, is_fresh=True)) for _ in case["steps"]]
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH] * len(case["steps"])
    return readings


def test_the_shared_cases_were_written_for_the_schema_and_the_number_this_app_knows() -> None:
    assert _CASES_DOCUMENT["status_schema"] == WORKSPACE_STATUS_SCHEMA
    assert _CASES_DOCUMENT["supported_compatibility"] == SUPPORTED_WORKSPACE_COMPATIBILITY


def test_the_shared_cases_cover_every_kind_of_reading() -> None:
    kinds = {step["reading"]["kind"] for case in _CASES_DOCUMENT["cases"] for step in case["steps"]}
    assert kinds == {"SERVED", "OLDER_TEMPLATE", "TOO_NEW", "NOT_REACHED"}


@pytest.mark.parametrize("case", _CASES_DOCUMENT["cases"], ids=lambda case: case["name"])
def test_a_workspaces_status_reads_as_the_shared_case_says(case: Mapping[str, Any]) -> None:
    assert _readings_of(case) == [step["reading"] for step in case["steps"]]
