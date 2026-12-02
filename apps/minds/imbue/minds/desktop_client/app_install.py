"""Install a published app into a workspace by running the template's ``app-install`` command there.

An app is one git repository with an ``app.toml`` at its root. The installer is the workspace's
own program (``system/libs/app_install`` in the template): it asks nothing and ends in one JSON
line whose ``result`` names the outcome. The app runs it through ``mngr exec`` in two places:
as the last step of a workspace created from an app, and when the user adds an app to a
workspace they already have. Neither needs a provider account, so the app is in the workspace
before any agent is.

What needs a person (permissions, secrets, adaptation) is the workspace's ``install-app``
skill's job, which is handed the app with ``/install-app <url>``. At a create the installer
does that itself (``--hand-over-to-first-chat``): it leaves a turn saying what the install
came to, and that message, for the workspace's first chat, and says in its result what became
of them. For a workspace the user already has, the app starts a chat on that message. The
skill finds the app already installed and carries on from there; when the installer answered
``needs_github_access`` it asks for the permission and runs the installer itself.

``mngr exec`` runs its COMMAND through a shell, so the repository URL and ref are
``shlex``-quoted, and both are held to a narrow shape before they get that far
(:func:`parse_app_source`): the URL arrives from a link anyone can publish.
"""

import json
import re
import shlex
from enum import auto
from typing import Any
from typing import Final
from typing import assert_never
from urllib.parse import urlsplit

from loguru import logger
from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.in_workspace_mngr import FAILURE_DETAIL_MAX_CHARS
from imbue.minds.desktop_client.in_workspace_mngr import exec_verdict_detail
from imbue.minds.desktop_client.in_workspace_mngr import inner_stderr_from_exec_result
from imbue.minds.desktop_client.in_workspace_mngr import inner_stdout_from_exec_result
from imbue.minds.desktop_client.in_workspace_mngr import is_exec_cut_off_on_reached_host
from imbue.minds.desktop_client.skill_chat import SkillChatLaunch
from imbue.minds.desktop_client.skill_chat import SkillChatLaunchOutcome
from imbue.minds.desktop_client.skill_chat import launch_skill_chat
from imbue.minds.errors import InvalidAppSourceError
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller

# The workspace skill that sets an installed app up with the user, and the slash command that invokes it.
INSTALL_APP_SKILL_NAME: Final[str] = "install-app"

# The installer's project in the template, relative to the repo root ``mngr exec`` runs from.
# Its path is the contract: a workspace without it was made from a template that predates apps.
APP_INSTALLER_DIR: Final[str] = "system/libs/app_install"

# The installer's flag for the install that ends a create: it hands the app to the workspace's first chat.
HAND_OVER_TO_FIRST_CHAT_FLAG: Final[str] = "--hand-over-to-first-chat"

INSTALLER_PRESENT_SENTINEL: Final[str] = "MNGR_APP_INSTALLER_PRESENT"
INSTALLER_ABSENT_SENTINEL: Final[str] = "MNGR_APP_INSTALLER_ABSENT"

# An install fetches the repository, syncs the app's environment, installs the system packages
# it declares, and waits for its port to answer.
APP_INSTALL_TIMEOUT_SECONDS: Final[float] = 900.0

MAX_APP_GIT_URL_LENGTH: Final[int] = 512
MAX_APP_BRANCH_LENGTH: Final[int] = 256
# A git ref shape: no whitespace, no shell or URL metacharacters.
_APP_BRANCH_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]+$")


class AppSource(FrozenModel):
    """The repository an app is installed from, and the version of it asked for."""

    git_url: str = Field(description="The app repository's https URL")
    branch: str = Field(default="", description="The tag or branch to install; empty for the app's latest version")


@pure
def parse_app_source(git_url: str, branch: str) -> AppSource:
    """Hold an app's repository URL and ref to what the installer may be handed.

    Raises InvalidAppSourceError, whose message is fit to show. Only https is taken: it rules
    out a local path, an ssh remote that would use this workspace's keys, a git transport
    helper, and anything that would read as an option.
    """
    if not git_url:
        raise InvalidAppSourceError("An app's repository address is required.")
    if len(git_url) > MAX_APP_GIT_URL_LENGTH:
        raise InvalidAppSourceError(
            f"The app's repository address is longer than {MAX_APP_GIT_URL_LENGTH} characters."
        )
    if any(character.isspace() or not character.isprintable() for character in git_url):
        raise InvalidAppSourceError("The app's repository address must not contain spaces or control characters.")
    try:
        parts = urlsplit(git_url)
    except ValueError:
        raise InvalidAppSourceError("The app's repository address is not a well-formed URL.") from None
    # Reading the port is what validates it.
    try:
        port = parts.port
    except ValueError:
        raise InvalidAppSourceError("The app's repository address is not a well-formed URL.") from None
    if parts.scheme != "https" or not parts.hostname:
        raise InvalidAppSourceError("The app's repository address must be an https URL.")
    if parts.username is not None or parts.password is not None or port is not None:
        raise InvalidAppSourceError("The app's repository address must not carry credentials or a port.")
    if parts.query or parts.fragment:
        raise InvalidAppSourceError("The app's repository address must not carry a query or fragment.")
    if parts.path.strip("/") == "":
        raise InvalidAppSourceError("The app's repository address must name a repository.")
    if len(branch) > MAX_APP_BRANCH_LENGTH:
        raise InvalidAppSourceError(f"The app's version is longer than {MAX_APP_BRANCH_LENGTH} characters.")
    if branch and (not _APP_BRANCH_PATTERN.match(branch) or ".." in branch or branch.startswith("-")):
        raise InvalidAppSourceError("The app's version is not a branch or tag name.")
    return AppSource(git_url=git_url, branch=branch)


class AppInstallResult(UpperCaseStrEnum):
    """What installing an app into a workspace came to."""

    INSTALLED = auto()
    """The app is in the workspace."""
    COLLISION = auto()
    """Something in the workspace already holds a name the app would take; nothing changed."""
    NOT_AN_APP = auto()
    """The repository has no ``app.toml`` at its root."""
    NEEDS_GITHUB_ACCESS = auto()
    """The repository is private, and the workspace has no GitHub read permission yet."""
    UNREACHABLE = auto()
    """The installer could not read the repository."""
    REFUSED = auto()
    """The installer refused for a reason of its own; its words are the detail."""
    INSTALLER_MISSING = auto()
    """The workspace's template predates the installer, so nothing ran."""
    WORKSPACE_UNREACHABLE = auto()
    """The exec never reached the workspace, so nothing ran."""
    FAILED = auto()
    """The installer was started but gave no readable result (it was cut off, timed out, or crashed)."""


# The ``result`` values the installer itself prints, by the result they stand for.
_RESULT_BY_INSTALLER_WORD: Final[dict[str, AppInstallResult]] = {
    "installed": AppInstallResult.INSTALLED,
    "collision": AppInstallResult.COLLISION,
    "not_an_app": AppInstallResult.NOT_AN_APP,
    "needs_github_access": AppInstallResult.NEEDS_GITHUB_ACCESS,
    "unreachable": AppInstallResult.UNREACHABLE,
    "refused": AppInstallResult.REFUSED,
}


class FirstChatHandoverResult(UpperCaseStrEnum):
    """What became of the turn and the first message an install left for the workspace's first chat."""

    TAKEN = auto()
    """The first chat is open and nobody has sent to it: it has the turn and will send the message."""
    KEPT = auto()
    """The first chat is not open yet: the workspace keeps both and opens the chat on them."""
    NOT_TAKEN = auto()
    """Somebody has already sent to the first chat, or the workspace has none: nothing was left."""
    UNREACHABLE = auto()
    """The workspace's chat app could not be reached for as long as the installer waited."""
    FAILED = auto()
    """The chat app gave the installer no answer it knows."""


# The ``first_chat_handover.result`` values the installer prints, by the result they stand for.
_HANDOVER_BY_INSTALLER_WORD: Final[dict[str, FirstChatHandoverResult]] = {
    "taken": FirstChatHandoverResult.TAKEN,
    "kept": FirstChatHandoverResult.KEPT,
    "not_taken": FirstChatHandoverResult.NOT_TAKEN,
    "unreachable": FirstChatHandoverResult.UNREACHABLE,
    "failed": FirstChatHandoverResult.FAILED,
}


class AppInstallOutcome(FrozenModel):
    """One run of the installer, as the app acts on it and shows it."""

    result: AppInstallResult = Field(description="What the install came to")
    app_name: str = Field(default="", description="The installed app's name; empty unless it was installed")
    detail: str = Field(
        default="",
        description=(
            "The installer's or mngr's own account of anything short of an install handed to the first chat, "
            "bounded so it can be shown as-is; empty when it gave none"
        ),
    )
    first_chat_handover: FirstChatHandoverResult | None = Field(
        default=None,
        description=(
            "What became of handing the app to the workspace's first chat; None for an install that was not "
            "asked to, or that gave no result"
        ),
    )

    @property
    def is_set_up_in_chat(self) -> bool:
        """Whether the ``install-app`` skill has something to carry on with: the app, or the permission it needs."""
        return self.result in (AppInstallResult.INSTALLED, AppInstallResult.NEEDS_GITHUB_ACCESS)

    @property
    def is_left_out_of_first_chat(self) -> bool:
        """Whether the install was to be handed to the workspace's first chat and that chat does not have it."""
        return self.first_chat_handover in (
            FirstChatHandoverResult.NOT_TAKEN,
            FirstChatHandoverResult.UNREACHABLE,
            FirstChatHandoverResult.FAILED,
        )


@pure
def build_app_install_command(app_source: AppSource, is_handed_over_to_first_chat: bool) -> str:
    """The in-workspace shell string that runs the installer on ``app_source``, or says the workspace has none.

    Runs in the workspace's repo root, where ``mngr exec`` lands by default. With
    ``is_handed_over_to_first_chat`` the installer leaves the app with the workspace's first chat itself.
    """
    installer_args = ["uv", "run", "--no-sync", "app-install", "install", app_source.git_url]
    if app_source.branch:
        installer_args += ["--branch", app_source.branch]
    if is_handed_over_to_first_chat:
        installer_args += [HAND_OVER_TO_FIRST_CHAT_FLAG]
    return (
        f"if [ -d {shlex.quote(APP_INSTALLER_DIR)} ]; then echo {INSTALLER_PRESENT_SENTINEL}; "
        f"{shlex.join(installer_args)}; else echo {INSTALLER_ABSENT_SENTINEL}; fi"
    )


@pure
def build_app_install_exec_args(
    workspace_address: str, app_source: AppSource, is_handed_over_to_first_chat: bool
) -> list[str]:
    """The ``mngr`` args that run the installer on ``workspace_address``, any agent of the workspace.

    ``--no-start``: an install never boots a stopped workspace.
    """
    return [
        "exec",
        "--agent",
        workspace_address,
        build_app_install_command(app_source, is_handed_over_to_first_chat),
        "--no-start",
        "--format",
        "jsonl",
    ]


@pure
def _installer_verdict(inner_stdout: str) -> dict[str, Any] | None:
    """The installer's one JSON line (the last such line, past any chatter), or None when it printed none."""
    for line in reversed(inner_stdout.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("result"), str):
            return parsed
    return None


@pure
def _verdict_detail(verdict: dict[str, Any]) -> str:
    """What the installer said beyond its result: its ``detail``, else the ``problems`` it listed."""
    detail = verdict.get("detail")
    if isinstance(detail, str) and detail:
        return detail[:FAILURE_DETAIL_MAX_CHARS]
    problems = verdict.get("problems")
    if isinstance(problems, list):
        return "; ".join(str(problem) for problem in problems)[:FAILURE_DETAIL_MAX_CHARS]
    return ""


class _FirstChatHandover(FrozenModel):
    """The installer's account of handing an app to the workspace's first chat."""

    result: FirstChatHandoverResult = Field(description="What became of the handover")
    detail: str = Field(description="Why it fell short, in the installer's words; empty when it gave none")


@pure
def _first_chat_handover(verdict: dict[str, Any]) -> _FirstChatHandover | None:
    """What the installer says became of its handover to the first chat; None when it says nothing of one."""
    said = verdict.get("first_chat_handover")
    if said is None:
        return None
    word = said.get("result") if isinstance(said, dict) else None
    result = _HANDOVER_BY_INSTALLER_WORD.get(word) if isinstance(word, str) else None
    if result is None:
        unknown = str(word if word is not None else said)[:FAILURE_DETAIL_MAX_CHARS]
        return _FirstChatHandover(
            result=FirstChatHandoverResult.FAILED,
            detail=f"the installer answered a handover result Imbue Studio does not know: {unknown}",
        )
    detail = said.get("detail")
    return _FirstChatHandover(result=result, detail=detail if isinstance(detail, str) else "")


@pure
def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:FAILURE_DETAIL_MAX_CHARS] if lines else ""


@pure
def read_app_install_outcome(result: MngrCallResult) -> AppInstallOutcome:
    """What one ``mngr exec`` of a :func:`build_app_install_command` shell came to."""
    inner_stdout = inner_stdout_from_exec_result(result.stdout)
    if INSTALLER_ABSENT_SENTINEL in inner_stdout:
        return AppInstallOutcome(result=AppInstallResult.INSTALLER_MISSING)
    if INSTALLER_PRESENT_SENTINEL not in inner_stdout:
        # Only mngr's own account of failing before it reached the host says nothing ran. A
        # timeout, a call that returned nothing, or a failure on the reached host may have
        # left the installer running there.
        if result.is_timed_out:
            return AppInstallOutcome(result=AppInstallResult.FAILED, detail="the workspace did not answer in time")
        if not result.is_mngr_output or is_exec_cut_off_on_reached_host(result.stdout):
            return AppInstallOutcome(result=AppInstallResult.FAILED, detail=exec_verdict_detail(result))
        return AppInstallOutcome(result=AppInstallResult.WORKSPACE_UNREACHABLE, detail=exec_verdict_detail(result))
    verdict = _installer_verdict(inner_stdout)
    if verdict is None:
        return AppInstallOutcome(
            result=AppInstallResult.FAILED,
            detail=_last_line(inner_stderr_from_exec_result(result.stdout)) or "the installer printed no result",
        )
    install_result = _RESULT_BY_INSTALLER_WORD.get(verdict["result"])
    if install_result is None:
        unknown_word = verdict["result"][:FAILURE_DETAIL_MAX_CHARS]
        return AppInstallOutcome(
            result=AppInstallResult.FAILED,
            detail=f"the installer answered a result Imbue Studio does not know: {unknown_word}",
        )
    name = verdict.get("name")
    handover = _first_chat_handover(verdict)
    words = (_verdict_detail(verdict), handover.detail if handover is not None else "")
    return AppInstallOutcome(
        result=install_result,
        app_name=name if install_result is AppInstallResult.INSTALLED and isinstance(name, str) else "",
        detail="; ".join(word for word in words if word)[:FAILURE_DETAIL_MAX_CHARS],
        first_chat_handover=handover.result if handover is not None else None,
    )


def install_app_in_workspace(
    mngr_caller: MngrCaller, workspace_address: str, app_source: AppSource, is_handed_over_to_first_chat: bool
) -> AppInstallOutcome:
    """Run the installer on ``app_source`` in the workspace and read its result; never raises for a failed install.

    ``is_handed_over_to_first_chat`` is for the install that ends a create: the installer leaves the app with
    the workspace's first chat, and the outcome says what became of that.
    """
    try:
        result = mngr_caller.call(
            build_app_install_exec_args(workspace_address, app_source, is_handed_over_to_first_chat),
            timeout=APP_INSTALL_TIMEOUT_SECONDS,
        )
    except OSError as e:
        logger.warning(
            "Could not run mngr to install {} in workspace {}: {}", app_source.git_url, workspace_address, e
        )
        return AppInstallOutcome(result=AppInstallResult.FAILED, detail=f"mngr could not be run: {e}")
    outcome = read_app_install_outcome(result)
    if outcome.result is AppInstallResult.INSTALLED:
        logger.debug(
            "Installed app {} from {} in workspace {}", outcome.app_name, app_source.git_url, workspace_address
        )
    else:
        logger.warning(
            "Installing {} in workspace {} came to {}: {}",
            app_source.git_url,
            workspace_address,
            outcome.result,
            outcome.detail or "no detail",
        )
    return outcome


@pure
def app_install_message(outcome: AppInstallOutcome) -> str:
    """The sentence that says what an install came to; the installer's own words stay in the outcome's detail."""
    match outcome.result:
        case AppInstallResult.INSTALLED:
            if outcome.is_left_out_of_first_chat:
                return (
                    f"{outcome.app_name or 'The app'} is installed, but its setup wasn't started in the "
                    "workspace's chat: ask the agent there to set it up."
                )
            return f"{outcome.app_name or 'The app'} is installed."
        case AppInstallResult.COLLISION:
            return "The app wasn't installed: something in the workspace already uses a name it needs."
        case AppInstallResult.NOT_AN_APP:
            return "The app wasn't installed: that address doesn't hold an app."
        case AppInstallResult.NEEDS_GITHUB_ACCESS:
            return "The app isn't installed yet: the workspace needs permission to read it from GitHub."
        case AppInstallResult.UNREACHABLE:
            return "The app wasn't installed: the workspace couldn't reach it."
        case AppInstallResult.REFUSED:
            return "The app wasn't installed."
        case AppInstallResult.INSTALLER_MISSING:
            return "This workspace must be updated before it can install apps."
        case AppInstallResult.WORKSPACE_UNREACHABLE:
            return "Imbue Studio couldn't reach the workspace to install the app."
        case AppInstallResult.FAILED:
            return "The app's install didn't finish."
        case _ as unreachable:
            assert_never(unreachable)


@pure
def build_install_app_chat_message(app_source: AppSource) -> str:
    """The message that hands an app to the workspace's ``install-app`` skill."""
    return f"/{INSTALL_APP_SKILL_NAME} {app_source.git_url}"


class AppAddition(FrozenModel):
    """Adding an app to a workspace the user already has: the install, and the chat that sets the app up."""

    install: AppInstallOutcome = Field(description="What the installer came to")
    chat: SkillChatLaunch | None = Field(
        description="The launch of the chat that carries on with the app; None when the install left it nothing to do"
    )

    @property
    def is_chat_started(self) -> bool:
        return self.chat is not None and self.chat.outcome is SkillChatLaunchOutcome.STARTED


def add_app_to_workspace(
    mngr_caller: MngrCaller, workspace_address: str, app_source: AppSource, chat_name: str
) -> AppAddition:
    """Install ``app_source`` in the workspace, then start the chat whose ``install-app`` skill sets it up.

    The chat is started when the app is installed, and when the workspace lacks the GitHub
    permission to read it: the skill asks for that and runs the installer itself. Every other
    result is the caller's to report, with no chat.
    """
    install = install_app_in_workspace(mngr_caller, workspace_address, app_source, is_handed_over_to_first_chat=False)
    if not install.is_set_up_in_chat:
        return AppAddition(install=install, chat=None)
    chat = launch_skill_chat(
        mngr_caller,
        workspace_address,
        skill_name=INSTALL_APP_SKILL_NAME,
        chat_name=chat_name,
        message=build_install_app_chat_message(app_source),
    )
    return AppAddition(install=install, chat=chat)
