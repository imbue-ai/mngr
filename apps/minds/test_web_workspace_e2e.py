"""A workspace made from the hosted web client, on a release run's own env and pool.

Runs in the minds-snapshot offload sandbox, which holds the browser, against the per-run CI env whose
coordinates a ``run_minds_release_tests`` dispatch forwards into it (the fixtures skip on any other run). A
create from the web is one request to the connector, which leases a slice only when it is stamped with the
template commit the env was deployed at, so a workspace that opens here is also the proof that the run's
deploy and its bake agreed on that commit.
"""

import pytest

from imbue.minds.testing import WebWorkspace
from imbue.minds.testing import destroy_workspace_from_web
from imbue.minds.testing import find_web_workspace_frame
from imbue.minds.testing import list_web_workspace_ids

_STATUS_FETCH_SCRIPT = "() => fetch('/api/workspace/status', {credentials: 'include'}).then((answer) => answer.status)"


@pytest.mark.minds_snapshot_resume
@pytest.mark.timeout(1100, func_only=False)
def test_a_workspace_is_created_from_the_web_and_destroyed_there(web_workspace: WebWorkspace) -> None:
    session = web_workspace.session

    held_after_the_create = list_web_workspace_ids(session)
    workspace_frame = find_web_workspace_frame(web_workspace.page)
    assert workspace_frame is not None, f"the page at {web_workspace.page.url} frames no workspace"
    status_code = workspace_frame.evaluate(_STATUS_FETCH_SCRIPT)
    destroy_workspace_from_web(web_workspace)

    assert len(held_after_the_create) == 1
    assert status_code == 200
    assert list_web_workspace_ids(session) == []
