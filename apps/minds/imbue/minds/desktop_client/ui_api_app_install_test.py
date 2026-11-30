"""Tests for POST /ui/api/apps/install, the install page's "Add to a workspace"."""

from pathlib import Path

import pytest
from flask.testing import FlaskClient

from imbue.minds.desktop_client.app_install import INSTALL_APP_SKILL_NAME
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.testing import app_install_exec_result
from imbue.minds.desktop_client.testing import app_installer_missing_exec_result
from imbue.minds.desktop_client.testing import host_offline_exec_result
from imbue.minds.desktop_client.testing import skill_chat_launch_stdout
from imbue.minds.desktop_client.ui_api_app_install import CHAT_NOT_STARTED_CODE
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.utils.testing import ScriptedMngrCaller
from imbue.mngr.primitives import AgentId

_APP_URL = "https://github.com/example/todo-app-33907"
_INSTALLED = app_install_exec_result({"result": "installed", "name": "todo", "port": 8093, "problems": []})
_NEEDS_GITHUB_ACCESS = app_install_exec_result(
    {"result": "needs_github_access", "url": _APP_URL, "detail": "needs github-git-read"}
)
_CHAT_STARTED = MngrCallResult(
    returncode=0, stdout=skill_chat_launch_stdout(INSTALL_APP_SKILL_NAME), is_mngr_output=True
)
_CHAT_SKILL_MISSING = MngrCallResult(
    returncode=0, stdout=skill_chat_launch_stdout(INSTALL_APP_SKILL_NAME, is_skill_present=False), is_mngr_output=True
)
_CHAT_REFUSED = MngrCallResult(
    returncode=0,
    stdout=skill_chat_launch_stdout(
        INSTALL_APP_SKILL_NAME, script_exit_code=1, script_stderr="sign in to a provider account first\n"
    ),
    is_mngr_output=True,
)


def _client(tmp_path: Path, agent_id: AgentId, caller: RecordingMngrCaller) -> FlaskClient:
    """An authenticated client whose one known workspace is ``agent_id`` and whose ``mngr`` is ``caller``."""
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        mngr_caller=caller,
    )
    return client


def _body(agent_id: AgentId) -> dict[str, str]:
    return {"workspace_agent_id": str(agent_id), "git_url": _APP_URL, "branch": "v1.4.0"}


def test_adding_an_app_requires_authentication(tmp_path: Path, agent_id: AgentId) -> None:
    caller = RecordingMngrCaller()
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False, mngr_caller=caller)

    response = client.post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 401
    assert caller.calls == []


def test_adding_an_app_installs_it_and_starts_the_chat_that_sets_it_up(tmp_path: Path, agent_id: AgentId) -> None:
    caller = ScriptedMngrCaller(results=(_INSTALLED, _CHAT_STARTED))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 200
    assert response.get_json() == {
        "result": "INSTALLED",
        "message": "todo is installed. A chat in the workspace is setting it up with you.",
    }
    install_call, chat_call = caller.calls
    assert install_call[:3] == ["exec", "--agent", str(agent_id)]
    assert f"app-install install {_APP_URL} --branch v1.4.0" in install_call[3]
    assert chat_call[:3] == ["exec", "--agent", str(agent_id)]
    assert f"/install-app {_APP_URL}" in chat_call[3]


def test_adding_an_app_the_workspace_may_not_read_skips_to_the_chat(tmp_path: Path, agent_id: AgentId) -> None:
    caller = ScriptedMngrCaller(results=(_NEEDS_GITHUB_ACCESS, _CHAT_STARTED))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 200
    body = response.get_json()
    assert body["result"] == "NEEDS_GITHUB_ACCESS"
    assert "asking for that permission" in body["message"]
    assert len(caller.calls) == 2


def test_a_workspace_from_before_the_installer_is_told_to_update_first(tmp_path: Path, agent_id: AgentId) -> None:
    caller = ScriptedMngrCaller(results=(app_installer_missing_exec_result(), _CHAT_STARTED))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 409
    assert response.get_json() == {
        "error": "This workspace must be updated before it can install apps.",
        "code": "INSTALLER_MISSING",
    }
    assert len(caller.calls) == 1


@pytest.mark.parametrize(
    ("install_run", "code"),
    [
        (
            app_install_exec_result({"result": "collision", "problems": ["skill todo-triage"]}),
            "COLLISION",
        ),
        (app_install_exec_result({"result": "not_an_app", "detail": "no app.toml"}), "NOT_AN_APP"),
        (app_install_exec_result({"result": "unreachable", "detail": "could not resolve host"}), "UNREACHABLE"),
        (host_offline_exec_result(), "WORKSPACE_UNREACHABLE"),
    ],
)
def test_an_install_that_falls_short_is_reported_with_the_installers_words_and_starts_no_chat(
    tmp_path: Path, agent_id: AgentId, install_run: MngrCallResult, code: str
) -> None:
    caller = ScriptedMngrCaller(results=(install_run, _CHAT_STARTED))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 502
    body = response.get_json()
    assert body["code"] == code
    assert body["error"]
    assert body["detail"]
    assert len(caller.calls) == 1


def test_an_installed_app_in_a_workspace_without_the_skill_says_the_workspace_must_be_updated(
    tmp_path: Path, agent_id: AgentId
) -> None:
    caller = ScriptedMngrCaller(results=(_INSTALLED, _CHAT_SKILL_MISSING))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 409
    body = response.get_json()
    assert body["code"] == CHAT_NOT_STARTED_CODE
    assert body["error"] == "todo is installed. This workspace must be updated before it can set apps up."


def test_an_installed_app_whose_chat_was_refused_says_how_to_carry_on_by_hand(
    tmp_path: Path, agent_id: AgentId
) -> None:
    caller = ScriptedMngrCaller(results=(_INSTALLED, _CHAT_REFUSED))

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(agent_id))

    assert response.status_code == 502
    body = response.get_json()
    assert body["code"] == CHAT_NOT_STARTED_CODE
    assert body["error"].startswith("todo is installed. Imbue Studio couldn't start the chat that sets it up.")
    assert f"/install-app {_APP_URL}" in body["error"]
    assert body["detail"] == "sign in to a provider account first"


@pytest.mark.parametrize(
    "body",
    [
        {"workspace_agent_id": "not-an-agent-id", "git_url": _APP_URL},
        {"workspace_agent_id": str(AgentId()), "git_url": "git@github.com:example/todo-app.git"},
        {"workspace_agent_id": str(AgentId()), "git_url": _APP_URL, "branch": "--upload-pack=x"},
        {"git_url": _APP_URL},
        {"workspace_agent_id": str(AgentId())},
    ],
)
def test_a_request_that_names_no_workspace_or_no_installable_app_runs_nothing(
    tmp_path: Path, agent_id: AgentId, body: dict[str, str]
) -> None:
    caller = RecordingMngrCaller()

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=body)

    assert response.status_code == 400
    assert caller.calls == []


def test_a_workspace_this_app_does_not_list_is_not_installed_into(tmp_path: Path, agent_id: AgentId) -> None:
    caller = RecordingMngrCaller()

    response = _client(tmp_path, agent_id, caller).post("/ui/api/apps/install", json=_body(AgentId()))

    assert response.status_code == 404
    assert caller.calls == []
