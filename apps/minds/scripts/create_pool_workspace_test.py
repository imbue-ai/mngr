from pathlib import Path
from typing import Any

import click
import httpx2
import pytest
from create_pool_workspace import _wait_for_create
from create_pool_workspace import _wait_for_web_access

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.api_models import CreateOperationStatusResponse
from imbue.minds.desktop_client.api_models import MachineSharingResponse

_OPERATION_ID = "create-attempt-1"
_AGENT_ID = "agent-0123456789abcdef0123456789abcdef"


class _FixedAnswer(FrozenModel):
    """A Studio that answers one route, always with the same body."""

    path: str
    body: dict[str, Any]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == self.path
        return httpx2.Response(200, json=self.body)


def _studio_answering(path: str, body: FrozenModel) -> httpx2.Client:
    handler = _FixedAnswer(path=path, body=body.model_dump(mode="json"))
    return httpx2.Client(transport=httpx2.MockTransport(handler), base_url="http://localhost/api/v1")


def _create_status(
    status: AgentCreateAttemptStatus, agent_id: str | None, error: str | None
) -> CreateOperationStatusResponse:
    return CreateOperationStatusResponse(
        operation_id=_OPERATION_ID,
        kind="create",
        status=str(status),
        status_text=str(status),
        is_done=status == AgentCreateAttemptStatus.DONE,
        agent_id=agent_id,
        error=error,
    )


def test_create_wait_returns_the_agent_of_a_done_create_and_ends_at_once_on_a_failed_one() -> None:
    status_path = f"/api/v1/workspaces/operations/create/{_OPERATION_ID}"
    done = _create_status(AgentCreateAttemptStatus.DONE, _AGENT_ID, None)
    with _studio_answering(status_path, done) as client:
        assert _wait_for_create(client, _OPERATION_ID) == _AGENT_ID

    # A failed create is never is_done, so only its status can end the wait before the timeout.
    failed = _create_status(AgentCreateAttemptStatus.FAILED, _AGENT_ID, "no host available in the region")
    with _studio_answering(status_path, failed) as client:
        with pytest.raises(click.ClickException) as raised:
            _wait_for_create(client, _OPERATION_ID)
    assert "no host available in the region" in raised.value.message
    assert f"/api/v1/workspaces/create-attempts/{_OPERATION_ID}/discard" in raised.value.message


def test_web_access_wait_returns_the_domain_the_workspace_is_shared_at() -> None:
    sharing = MachineSharingResponse(
        host_id="host-0123456789abcdef0123456789abcdef",
        enabled=True,
        workspace_domain="calm-otter.example.dev",
        url="https://calm-otter.example.dev/",
    )
    with _studio_answering(f"/api/v1/workspace-sharing/{_AGENT_ID}", sharing) as client:
        assert _wait_for_web_access(client, _AGENT_ID, Path("/tmp/studio.sock")) == "calm-otter.example.dev"
