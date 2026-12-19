import shlex
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path

import pytest

from imbue.minds.desktop_client.app_install import APP_INSTALL_TIMEOUT_SECONDS
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import FirstChatHandoverResult
from imbue.minds.desktop_client.app_install import INSTALLER_ABSENT_SENTINEL
from imbue.minds.desktop_client.app_install import INSTALLER_PRESENT_SENTINEL
from imbue.minds.desktop_client.app_install import INSTALL_APP_SKILL_NAME
from imbue.minds.desktop_client.app_install import add_app_to_workspace
from imbue.minds.desktop_client.app_install import app_install_message
from imbue.minds.desktop_client.app_install import build_app_install_command
from imbue.minds.desktop_client.app_install import install_app_in_workspace
from imbue.minds.desktop_client.app_install import parse_app_source
from imbue.minds.desktop_client.app_install import read_app_install_outcome
from imbue.minds.desktop_client.skill_chat import SkillChatLaunchOutcome
from imbue.minds.desktop_client.testing import app_install_exec_result
from imbue.minds.desktop_client.testing import app_installer_missing_exec_result
from imbue.minds.desktop_client.testing import exec_error_stdout
from imbue.minds.desktop_client.testing import host_offline_exec_result
from imbue.minds.desktop_client.testing import skill_chat_launch_stdout
from imbue.minds.errors import InvalidAppSourceError
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.utils.testing import ScriptedMngrCaller
from imbue.minds.workspace_programs.workspace_command_contract import APP_INSTALLER_DIRECTORY
from imbue.mngr.api.exec import COMMAND_EXECUTION_FAILURE_PREFIX

_APP_URL = "https://github.com/example/todo-app-58213"
_APP = AppSource(git_url=_APP_URL, branch="v1.4.0")
_WORKSPACE = "agent-0123456789abcdef0123456789abcdef"
_CHAT_NAME = "install-app-58213a"


class _UnrunnableMngrCaller(MngrCaller):
    """A caller whose ``mngr`` cannot be spawned at all."""

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        on_process_claimed: Callable[[], None] | None = None,
    ) -> MngrCallResult:
        raise OSError("no such file: mngr")


_INSTALLED = app_install_exec_result(
    {
        "result": "installed",
        "name": "todo",
        "package": "todo",
        "port": 8093,
        "is_answering": True,
        "needs": {"permissions": [], "secrets": []},
        "problems": [],
    },
    chatter="Resolved 41 packages\n",
)
_NEEDS_GITHUB_ACCESS = app_install_exec_result(
    {"result": "needs_github_access", "url": _APP_URL, "detail": "the repository needs a GitHub read permission"}
)
_INSTALLER_MISSING = app_installer_missing_exec_result()
_CHAT_STARTED = MngrCallResult(
    returncode=0, stdout=skill_chat_launch_stdout(INSTALL_APP_SKILL_NAME), is_mngr_output=True
)


def test_an_https_repository_and_a_tag_are_taken_as_they_are() -> None:
    assert parse_app_source(_APP_URL, "v1.4.0") == _APP
    assert parse_app_source(_APP_URL, "") == AppSource(git_url=_APP_URL, branch="")


@pytest.mark.parametrize(
    "git_url",
    [
        "",
        "git@github.com:example/todo-app.git",
        "http://github.com/example/todo-app",
        "file:///home/user/todo-app",
        "/home/user/todo-app",
        "ext::sh -c touch% /tmp/owned",
        "--upload-pack=touch /tmp/owned",
        "https://github.com/example/todo app",
        "https://user:token@github.com/example/todo-app",
        "https://github.com:8443/example/todo-app",
        "https://github.com/example/todo-app?ref=main",
        "https://github.com/",
        "https://github.com/example/" + "a" * 600,
    ],
)
def test_a_repository_address_that_is_not_a_plain_https_url_is_refused(git_url: str) -> None:
    with pytest.raises(InvalidAppSourceError):
        parse_app_source(git_url, "")


@pytest.mark.parametrize("branch", ["--upload-pack=x", "-b", "main branch", "v1..v2", "main;rm", "a" * 300])
def test_a_version_that_is_not_a_ref_name_is_refused(branch: str) -> None:
    with pytest.raises(InvalidAppSourceError):
        parse_app_source(_APP_URL, branch)


def test_the_install_command_runs_the_installer_with_the_url_and_the_ref_only_where_the_workspace_has_one() -> None:
    command = build_app_install_command(_APP, is_handed_over_to_first_chat=False)

    assert command == (
        f"if [ -d {APP_INSTALLER_DIRECTORY} ]; then echo {INSTALLER_PRESENT_SENTINEL}; "
        f"uv run --no-sync app-install install {_APP_URL} --branch v1.4.0; "
        f"else echo {INSTALLER_ABSENT_SENTINEL}; fi"
    )


def test_the_install_command_names_no_ref_when_the_link_named_none() -> None:
    command = build_app_install_command(AppSource(git_url=_APP_URL), is_handed_over_to_first_chat=False)

    assert f"app-install install {_APP_URL};" in command
    assert "--branch" not in command


def test_the_install_that_ends_a_create_tells_the_installer_to_hand_the_app_to_the_first_chat() -> None:
    command = build_app_install_command(_APP, is_handed_over_to_first_chat=True)

    assert f"app-install install {_APP_URL} --branch v1.4.0 --hand-over-to-first-chat;" in command


def test_an_install_runs_in_the_workspace_without_starting_it_and_is_given_the_installers_time() -> None:
    caller = RecordingMngrCaller(result=_INSTALLED)

    outcome = install_app_in_workspace(caller, _WORKSPACE, _APP, is_handed_over_to_first_chat=False)

    assert outcome == AppInstallOutcome(result=AppInstallResult.INSTALLED, app_name="todo")
    (recorded,) = caller.recorded_calls
    assert list(recorded.argv[:3]) == ["exec", "--agent", _WORKSPACE]
    assert list(recorded.argv[4:]) == ["--no-start", "--format", "jsonl"]
    assert shlex.join(["app-install", "install", _APP_URL, "--branch", "v1.4.0"]) in recorded.argv[3]
    assert recorded.timeout == APP_INSTALL_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (
            {"result": "collision", "url": _APP_URL, "problems": ["skill todo-triage", "port 8093"]},
            AppInstallOutcome(result=AppInstallResult.COLLISION, detail="skill todo-triage; port 8093"),
        ),
        (
            {"result": "not_an_app", "url": _APP_URL, "detail": "no app.toml at the repository's root"},
            AppInstallOutcome(result=AppInstallResult.NOT_AN_APP, detail="no app.toml at the repository's root"),
        ),
        (
            {"result": "needs_github_access", "url": _APP_URL, "detail": "needs github-git-read"},
            AppInstallOutcome(result=AppInstallResult.NEEDS_GITHUB_ACCESS, detail="needs github-git-read"),
        ),
        (
            {"result": "unreachable", "url": _APP_URL, "detail": "could not resolve host"},
            AppInstallOutcome(result=AppInstallResult.UNREACHABLE, detail="could not resolve host"),
        ),
        (
            {"result": "refused", "url": _APP_URL, "detail": "the workspace has uncommitted changes there"},
            AppInstallOutcome(result=AppInstallResult.REFUSED, detail="the workspace has uncommitted changes there"),
        ),
    ],
)
def test_each_refusal_the_installer_prints_is_read_with_its_own_words(
    verdict: dict[str, object], expected: AppInstallOutcome
) -> None:
    assert read_app_install_outcome(app_install_exec_result(verdict)) == expected


def test_a_refusal_never_carries_a_name_even_when_the_installer_printed_one() -> None:
    outcome = read_app_install_outcome(app_install_exec_result({"result": "refused", "name": "todo", "detail": "no"}))

    assert outcome.app_name == ""


def test_a_workspace_without_the_installer_is_told_apart_from_a_failed_install() -> None:
    outcome = read_app_install_outcome(_INSTALLER_MISSING)

    assert outcome == AppInstallOutcome(result=AppInstallResult.INSTALLER_MISSING)
    assert app_install_message(outcome) == "This workspace must be updated before it can install apps."


def test_a_workspace_that_was_never_reached_ran_nothing() -> None:
    outcome = read_app_install_outcome(host_offline_exec_result())

    assert outcome.result is AppInstallResult.WORKSPACE_UNREACHABLE
    assert "offline" in outcome.detail


def test_an_install_cut_off_on_the_reached_workspace_is_not_read_as_nothing_having_run() -> None:
    cut_off = MngrCallResult(
        returncode=1,
        stdout=exec_error_stdout(f"{COMMAND_EXECUTION_FAILURE_PREFIX}: connection lost"),
        is_mngr_output=True,
    )

    assert read_app_install_outcome(cut_off).result is AppInstallResult.FAILED


def test_an_install_that_timed_out_is_a_failure_that_says_so() -> None:
    timed_out = MngrCallResult(returncode=-1, stderr="mngr exec ... timed out", is_timed_out=True)

    assert read_app_install_outcome(timed_out) == AppInstallOutcome(
        result=AppInstallResult.FAILED, detail="the workspace did not answer in time"
    )


def test_an_installer_that_died_without_a_result_carries_the_last_thing_it_said() -> None:
    crashed = app_install_exec_result(
        None, inner_stderr="Traceback (most recent call last):\nerror: Failed to spawn: `app-install`\n"
    )

    assert read_app_install_outcome(crashed) == AppInstallOutcome(
        result=AppInstallResult.FAILED, detail="error: Failed to spawn: `app-install`"
    )


def test_a_result_word_this_app_does_not_know_is_a_failure_rather_than_an_install() -> None:
    outcome = read_app_install_outcome(app_install_exec_result({"result": "queued", "name": "todo"}))

    assert outcome.result is AppInstallResult.FAILED
    assert "queued" in outcome.detail


def test_mngr_that_cannot_be_run_is_a_failed_install_not_an_error() -> None:
    outcome = install_app_in_workspace(_UnrunnableMngrCaller(), _WORKSPACE, _APP, is_handed_over_to_first_chat=True)

    assert outcome.result is AppInstallResult.FAILED
    assert "no such file: mngr" in outcome.detail


def _installed_with_handover(handover: object) -> MngrCallResult:
    return app_install_exec_result(
        {"result": "installed", "name": "todo", "problems": [], "first_chat_handover": handover}
    )


@pytest.mark.parametrize(
    ("word", "expected"),
    [("taken", FirstChatHandoverResult.TAKEN), ("kept", FirstChatHandoverResult.KEPT)],
)
def test_an_install_the_first_chat_has_or_will_open_on_reads_as_installed(
    word: str, expected: FirstChatHandoverResult
) -> None:
    outcome = read_app_install_outcome(
        _installed_with_handover({"result": word, "chat_id": "agent-5ee0", "detail": ""})
    )

    assert outcome == AppInstallOutcome(
        result=AppInstallResult.INSTALLED, app_name="todo", first_chat_handover=expected
    )
    assert outcome.is_left_out_of_first_chat is False
    assert app_install_message(outcome) == "todo is installed."


@pytest.mark.parametrize(
    ("handover", "expected_result", "expected_detail"),
    [
        ({"result": "not_taken", "chat_id": "", "detail": ""}, FirstChatHandoverResult.NOT_TAKEN, ""),
        (
            {"result": "unreachable", "chat_id": "", "detail": "could not connect to the chat app"},
            FirstChatHandoverResult.UNREACHABLE,
            "could not connect to the chat app",
        ),
        (
            {"result": "failed", "chat_id": "", "detail": "the chat app answered HTTP 500"},
            FirstChatHandoverResult.FAILED,
            "the chat app answered HTTP 500",
        ),
        (
            {"result": "postponed"},
            FirstChatHandoverResult.FAILED,
            "the installer answered a handover result Imbue Studio does not know: postponed",
        ),
        (
            "taken",
            FirstChatHandoverResult.FAILED,
            "the installer answered a handover result Imbue Studio does not know: taken",
        ),
    ],
)
def test_an_installed_app_the_first_chat_does_not_have_is_installed_and_says_its_setup_was_not_started(
    handover: object, expected_result: FirstChatHandoverResult, expected_detail: str
) -> None:
    outcome = read_app_install_outcome(_installed_with_handover(handover))

    assert outcome == AppInstallOutcome(
        result=AppInstallResult.INSTALLED,
        app_name="todo",
        detail=expected_detail,
        first_chat_handover=expected_result,
    )
    assert outcome.is_left_out_of_first_chat is True
    assert app_install_message(outcome) == (
        "todo is installed, but its setup wasn't started in the workspace's chat: ask the agent there to set it up."
    )


def test_the_words_of_an_install_and_of_its_handover_are_both_kept() -> None:
    outcome = read_app_install_outcome(
        app_install_exec_result(
            {
                "result": "collision",
                "problems": ["skill todo-triage"],
                "first_chat_handover": {"result": "unreachable", "chat_id": "", "detail": "connection refused"},
            }
        )
    )

    assert outcome == AppInstallOutcome(
        result=AppInstallResult.COLLISION,
        detail="skill todo-triage; connection refused",
        first_chat_handover=FirstChatHandoverResult.UNREACHABLE,
    )
    assert app_install_message(outcome) == (
        "The app wasn't installed: something in the workspace already uses a name it needs."
    )


def test_adding_an_app_to_a_workspace_the_user_has_leaves_the_first_chat_alone() -> None:
    caller = ScriptedMngrCaller(results=(_INSTALLED, _CHAT_STARTED))

    add_app_to_workspace(caller, _WORKSPACE, _APP, _CHAT_NAME)

    install_call = caller.calls[0]
    assert shlex.join(["app-install", "install", _APP_URL, "--branch", "v1.4.0"]) + ";" in install_call[3]
    assert "--hand-over-to-first-chat" not in install_call[3]


def test_adding_an_installed_app_starts_the_chat_that_sets_it_up() -> None:
    caller = ScriptedMngrCaller(results=(_INSTALLED, _CHAT_STARTED))

    addition = add_app_to_workspace(caller, _WORKSPACE, _APP, _CHAT_NAME)

    assert addition.install.result is AppInstallResult.INSTALLED
    assert addition.is_chat_started
    install_call, chat_call = caller.calls
    assert "app-install install" in install_call[3]
    assert f".agents/skills/{INSTALL_APP_SKILL_NAME}/SKILL.md" in chat_call[3]
    assert f"/install-app {_APP_URL}" in chat_call[3]
    assert _CHAT_NAME in chat_call[3]


def test_adding_an_app_the_workspace_may_not_read_yet_skips_to_the_chat() -> None:
    """The skill asks for the GitHub permission and runs the installer itself."""
    caller = ScriptedMngrCaller(results=(_NEEDS_GITHUB_ACCESS, _CHAT_STARTED))

    addition = add_app_to_workspace(caller, _WORKSPACE, _APP, _CHAT_NAME)

    assert addition.install.result is AppInstallResult.NEEDS_GITHUB_ACCESS
    assert addition.is_chat_started
    assert len(caller.calls) == 2


@pytest.mark.parametrize(
    "install_run",
    [
        _INSTALLER_MISSING,
        host_offline_exec_result(),
        app_install_exec_result({"result": "collision", "problems": ["skill todo-triage"]}),
        app_install_exec_result({"result": "not_an_app", "detail": "no app.toml"}),
    ],
)
def test_adding_an_app_that_was_not_installed_starts_no_chat(install_run: MngrCallResult) -> None:
    caller = ScriptedMngrCaller(results=(install_run, _CHAT_STARTED))

    addition = add_app_to_workspace(caller, _WORKSPACE, _APP, _CHAT_NAME)

    assert addition.chat is None and not addition.is_chat_started
    assert len(caller.calls) == 1


def test_an_installed_app_whose_chat_did_not_start_says_so() -> None:
    skill_missing = MngrCallResult(
        returncode=0,
        stdout=skill_chat_launch_stdout(INSTALL_APP_SKILL_NAME, is_skill_present=False),
        is_mngr_output=True,
    )
    caller = ScriptedMngrCaller(results=(_INSTALLED, skill_missing))

    addition = add_app_to_workspace(caller, _WORKSPACE, _APP, _CHAT_NAME)

    assert addition.install.result is AppInstallResult.INSTALLED
    assert addition.chat is not None and addition.chat.outcome is SkillChatLaunchOutcome.UNSUPPORTED
    assert not addition.is_chat_started
