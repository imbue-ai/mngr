"""A setting changed on a Settings page lands where the setting is kept, on each client and kind of workspace.

Three journeys, each on a workspace of its own. Each changes one setting after another through a real client
and then reads the place the setting is kept without going through that client: a file in the workspace, the
machine's container, the connector, or the app's own state directory. What a setting then makes the product
do is not these tests' subject.

- The desktop app on a workspace on this computer (Docker), which reads the workspace through its container.
- The desktop app, signed in to an account, on an Imbue Cloud workspace leased from the run's pool, which
  reads the workspace through the app's own ``mngr exec``.
- The hosted web client on a workspace created from the web. Such a workspace gives its test no shell, so
  what it holds is read from its own routes, through the page that frames it.

Every setting is a subtest of its journey, so one that does not land fails by name and the journey goes on
to the next. They run on release dispatches alone, in the minds-snapshot offload sandbox, which holds
Electron, a browser and Docker, with the per-run CI env and its pool forwarded in for the journeys that
need them (the fixtures skip on any other run).

A fourth test is about what the web leaves out: a workspace this computer runs, created under an account by
the desktop app and given web access, is one the web client can open and cannot restart, resize or remove.

Left out, because another suite covers it or it needs more than one workspace: applying an Imbue Cloud resize
(``deployment_tests/test_machine_resize.py``), a workspace's update (``test_workspace_update_e2e.py``),
creating and destroying from the web (``deployment_tests/test_web_workspace_e2e.py``), minting an AI key, backups to storage
of the user's own, and the providers of an account and of this computer.
"""

import base64
import json
import subprocess
import tomllib
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from pathlib import Path
from typing import Any
from typing import Final
from typing import TypeVar
from typing import assert_never

import httpx2
import pytest
from loguru import logger
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.bootstrap import mngr_host_dir_for
from imbue.minds.bootstrap import mngr_prefix_for
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_COLOR_LABEL
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_DISPLAY_NAME_LABEL
from imbue.minds.desktop_client.e2e_workspace_runner import LeaveFirstRunProviderPageSignedOut
from imbue.minds.desktop_client.e2e_workspace_runner import backend_origin_from_page
from imbue.minds.desktop_client.e2e_workspace_runner import complete_first_run
from imbue.minds.desktop_client.e2e_workspace_runner import create_workspace_via_electron
from imbue.minds.desktop_client.e2e_workspace_runner import drive_create_flow
from imbue.minds.desktop_client.e2e_workspace_runner import electron_app_session
from imbue.minds.desktop_client.e2e_workspace_runner import find_free_port
from imbue.minds.desktop_client.e2e_workspace_runner import submit_create_form
from imbue.minds.desktop_client.e2e_workspace_runner import wait_for_workspace_ready_or_failure
from imbue.minds.desktop_client.e2e_workspace_runner import workspace_coordinate_from_subdomain
from imbue.minds.desktop_client.mngr_command import extract_exec_stdout
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_QUERY_PARAMETER
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_SETTINGS_ROUTE
from imbue.minds.desktop_client.workspace_defaults import WORKSPACE_BRANCH_ENV_VAR
from imbue.minds.testing import DesktopE2ERuntime
from imbue.minds.testing import ReleaseE2EPool
from imbue.minds.testing import SYSTEM_INTERFACE_PORT
from imbue.minds.testing import SyncE2EAccount
from imbue.minds.testing import SyncE2EEnv
from imbue.minds.testing import WORKSPACE_CONTAINER_ROOT
from imbue.minds.testing import WebSession
from imbue.minds.testing import clone_template_at_commit
from imbue.minds.testing import create_workspace_from_web
from imbue.minds.testing import destroy_web_workspace_best_effort
from imbue.minds.testing import exec_in_workspace_container
from imbue.minds.testing import find_web_workspace_frame
from imbue.minds.testing import prepare_desktop_e2e_runtime
from imbue.minds.testing import prepare_electron_workspace_inputs
from imbue.minds.testing import release_account_pool_hosts_best_effort
from imbue.minds.testing import remove_containers_named_with_prefix
from imbue.minds.testing import require_the_checkouts_doorway_machine_package
from imbue.minds.testing import run_mngr_for_profile
from imbue.minds.testing import running_workspace_container_names
from imbue.minds.testing import sign_in_desktop_headless
from imbue.minds.testing import signed_in_web_session
from imbue.minds.testing import wait_for_account_imbue_cloud_provider
from imbue.minds.workspace_programs.workspace_timezone import USER_TIMEZONE_PATH
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.testing import get_short_random_string

_T = TypeVar("_T")

_UI_TIMEOUT_MS: Final[float] = 120_000.0
# A setting's way from a press to the place it is kept: a request, and for a workspace on another machine a
# connection to it.
_LANDING_TIMEOUT_SECONDS: Final[float] = 120.0
_POLL_SECONDS: Final[float] = 3.0
# A machine that restarts takes its services down with it; this is how long they get to answer again.
_RESTART_TIMEOUT_SECONDS: Final[float] = 600.0
_WORKSPACE_COMMAND_TIMEOUT_SECONDS: Final[int] = 60
_MNGR_LIST_TIMEOUT_SECONDS: Final[int] = 180
_CONNECTOR_TIMEOUT_SECONDS: Final[float] = 60.0
_FRAME_EVENTS_PAUSE_MS: Final[float] = 500.0

_UPDATE_SETTINGS_PATH: Final[str] = "data/.state/update-apply/settings.json"
_SHARE_GRANTS_PATH: Final[str] = "data/.secrets/share_grants.toml"
_SUGGESTIONS_LOOPBACK_URL: Final[str] = f"http://127.0.0.1:{SYSTEM_INTERFACE_PORT}/api/workspace/suggestions"
_BACKUPS_LOOPBACK_URL: Final[str] = f"http://127.0.0.1:{SYSTEM_INTERFACE_PORT}/api/workspace/backups"
# A workspace that is given storage for its backups makes its repository there before it says it is ready.
_BACKUP_SETUP_TIMEOUT_SECONDS: Final[float] = 600.0
_BACKUPS_QUESTION_WAIT_MS: Final[float] = 15_000.0
# How long the Updates page gets to draw its one-time offer once it has read that the offer is unanswered.
_OFFER_TIMEOUT_MS: Final[float] = 30_000.0
# The desktop page's read of its window's account's settings, which carry the offer's answer.
_APP_SETTINGS_READ_MARKER: Final[str] = "/ui/api/settings?account="
# A create on this computer builds the workspace's image when no build has left one.
_LOCAL_CREATE_TIMEOUT_SECONDS: Final[int] = 1200
# A workspace's share comes up after its create, and the web lists it as one it can open once it answers there.
_WEB_ACCESS_TIMEOUT_SECONDS: Final[float] = 600.0
_READ_WEB_CARD_SCRIPT: Final[str] = """
(card) => ({
  kind: card.getAttribute('data-row-kind'),
  runControls: [...card.querySelectorAll('[data-run-control]')].map((control) => control.getAttribute('data-run-control')),
})
"""

_TEAL: Final[str] = "#1f6f8b"
_PLUM: Final[str] = "#7a3b69"
_HOUR_SECONDS: Final[int] = 3600
_SIX_HOURS_SECONDS: Final[int] = 21600
_CPU_PERIOD_MICROSECONDS: Final[int] = 100000
_NANO_CPUS_PER_CPU: Final[int] = 1_000_000_000
# What a resize of an Imbue Cloud machine moves its memory by: one step of the size choices.
_MACHINE_UNIT_STEP: Final[int] = 8
# The plan an account moves to so that its machine may be given more than the smallest size.
_LARGER_PLAN: Final[str] = "ally"
# The switch itself, once it has read the workspace and is between writes: a press on the placeholder the page
# draws while it loads does nothing.
_SETTLED_NEXT_STEP_SWITCH: Final[str] = '#suggestions-next-step-switch[role="switch"]:not([aria-busy]):not([disabled])'
_MICROPHONE_CHOICE: Final[str] = '[data-client-permission="microphone"] [data-client-permission-choice="{}"]'
_PROFILE_PICTURE_FILE_INPUT: Final[str] = "#profile-picture-file"
# The smallest PNG there is: one transparent pixel.
_ONE_PIXEL_PNG: Final[bytes] = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
# The one document an account's own settings are kept in at the connector.
_SETTINGS_DOCUMENT_KIND: Final[str] = "settings"
_SETTINGS_DOCUMENT_ID: Final[str] = "default"
_FETCH_JSON_SCRIPT: Final[str] = (
    "(path) => fetch(path, {credentials: 'include'}).then((answer) => answer.ok ? answer.json() : null)"
)

_RunInWorkspace = Callable[[str], str | None]


class _ClientKind(UpperCaseStrEnum):
    DESKTOP = auto()
    WEB = auto()


class _Client(FrozenModel):
    """One client a journey drives, on the workspace it changes the settings of."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    kind: _ClientKind = Field(description="Which client this is, where a step differs between the two")
    page: Page = Field(description="The client's page")
    base_url: str = Field(description="What the client's routes are under: its origin, and ``/web`` on the web")
    agent_id: str = Field(description="The workspace whose settings the journey changes")

    @property
    def name(self) -> str:
        """What a failure's message calls the client."""
        return self.kind.lower()


class _WorkspaceReads(FrozenModel):
    """How a journey reads what its workspace holds, without going through the client that changed it."""

    update_settings: Callable[[], Mapping[str, Any] | None] = Field(
        description="The workspace's update settings; None while it does not answer"
    )
    backups: Callable[[], Mapping[str, Any] | None] = Field(
        description="The workspace's own account of its backups; None while it does not answer"
    )
    is_next_step_suggestions_enabled: Callable[[], bool | None] = Field(description="The chat app's switch")
    granted_emails: Callable[[], Sequence[str] | None] = Field(
        description="The addresses the whole workspace is granted to"
    )


def _wait_for_value(
    # What is being waited for, for the failure's message.
    description: str,
    read: Callable[[], _T],
    is_wanted: Callable[[_T], bool],
    timeout_seconds: float = _LANDING_TIMEOUT_SECONDS,
) -> _T:
    """Read until the value is the wanted one; fail with the last value read otherwise."""
    last_seen = ["never read"]

    def wanted_or_none() -> tuple[_T] | None:
        try:
            value = read()
        except httpx2.HTTPError as e:
            # A read of the connector can meet an error of its platform's that passes; the next read asks again.
            logger.debug("{} could not be read this time: {}", description, e)
            last_seen[0] = f"unread ({e})"
            return None
        last_seen[0] = repr(value)
        return (value,) if is_wanted(value) else None

    # The wanted value travels in a tuple, since None is a value some settings are wanted to read as.
    wanted, _, elapsed_seconds = poll_for_value(wanted_or_none, timeout=timeout_seconds, poll_interval=_POLL_SECONDS)
    assert wanted is not None, f"{description}: still {last_seen[0]} after {elapsed_seconds:.0f}s"
    return wanted[0]


def _json_or_none(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        logger.debug("What was read is not JSON ({}): {!r}", e, text[:200])
        return None


def _toml_or_none(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        logger.debug("What was read is not TOML ({}): {!r}", e, text[:200])
        return None


def _reads_through_a_shell(run: _RunInWorkspace) -> _WorkspaceReads:
    """What a workspace holds, read from its own files by a command run at its checkout's root."""

    def granted_emails() -> Sequence[str] | None:
        grants = _toml_or_none(run(f"cat {_SHARE_GRANTS_PATH}"))
        return None if grants is None else list(grants.get("workspace", {}).get("emails", []))

    def is_next_step_suggestions_enabled() -> bool | None:
        answer = _json_or_none(run(f"curl -sS {_SUGGESTIONS_LOOPBACK_URL}"))
        return None if answer is None else answer.get("is_next_step_suggestions_enabled")

    return _WorkspaceReads(
        update_settings=lambda: _json_or_none(run(f"cat {_UPDATE_SETTINGS_PATH}")),
        backups=lambda: _json_or_none(run(f"curl -sS {_BACKUPS_LOOPBACK_URL}")),
        is_next_step_suggestions_enabled=is_next_step_suggestions_enabled,
        granted_emails=granted_emails,
    )


def _run_through_app_mngr(runtime: DesktopE2ERuntime, agent_id: str) -> _RunInWorkspace:
    """Commands in a workspace's checkout, run through the mngr the desktop app itself runs."""

    def run(command: str) -> str | None:
        finished = run_mngr_for_profile(
            [
                "exec",
                agent_id,
                command,
                "--cwd",
                WORKSPACE_CONTAINER_ROOT,
                "--no-start",
                "--timeout",
                str(_WORKSPACE_COMMAND_TIMEOUT_SECONDS),
                "--format",
                "json",
            ],
            mngr_host_dir=mngr_host_dir_for(runtime.root_name),
            mngr_prefix=runtime.mngr_prefix,
            cwd=runtime.host_config_root,
            timeout=_WORKSPACE_COMMAND_TIMEOUT_SECONDS + 120,
        )
        if finished.returncode != 0:
            logger.debug(
                "`{}` in workspace {} exited {}: {}", command, agent_id, finished.returncode, finished.stderr[-500:]
            )
            return None
        return extract_exec_stdout(finished.stdout)

    return run


def _run_in_container(container_name: str) -> _RunInWorkspace:
    """Commands in the checkout of a workspace on this computer, run in its container."""

    def run(command: str) -> str | None:
        finished = exec_in_workspace_container(
            container_name, f"cd {WORKSPACE_CONTAINER_ROOT} && {command}", timeout=_WORKSPACE_COMMAND_TIMEOUT_SECONDS
        )
        if finished.returncode != 0:
            logger.debug(
                "`{}` in container {} exited {}: {}",
                command,
                container_name,
                finished.returncode,
                finished.stderr[-500:],
            )
            return None
        return finished.stdout

    return run


def _fetch_from_workspace_frame(page: Page, path: str) -> Any:
    """What one of the workspace's own routes answers the page that frames it; None while it frames none."""
    # Playwright learns of a frame only while one of its own calls is running.
    page.wait_for_timeout(_FRAME_EVENTS_PAUSE_MS)
    workspace_frame = find_web_workspace_frame(page)
    if workspace_frame is None:
        return None
    try:
        return workspace_frame.evaluate(_FETCH_JSON_SCRIPT, path)
    except PlaywrightError as e:
        # A frame that is navigating has no document to ask from; the next read finds it.
        logger.debug("The workspace's frame could not be asked for {} this time: {}", path, e)
        return None


def _reads_through_the_frame(frame_page: Page) -> _WorkspaceReads:
    """What a workspace holds, read from its own routes through a page that frames it."""

    def granted_emails() -> Sequence[str] | None:
        sharing = _fetch_from_workspace_frame(frame_page, "/api/workspace/sharing")
        return None if sharing is None else list(sharing["grants"]["workspace"].get("emails", []))

    def is_next_step_suggestions_enabled() -> bool | None:
        answer = _fetch_from_workspace_frame(frame_page, "/api/workspace/suggestions")
        return None if answer is None else answer.get("is_next_step_suggestions_enabled")

    return _WorkspaceReads(
        update_settings=lambda: (_fetch_from_workspace_frame(frame_page, "/api/workspace/update") or {}).get(
            "settings"
        ),
        backups=lambda: _fetch_from_workspace_frame(frame_page, "/api/workspace/backups"),
        is_next_step_suggestions_enabled=is_next_step_suggestions_enabled,
        granted_emails=granted_emails,
    )


def _ask_connector(
    connector_url: str, account: SyncE2EAccount, method: str, path: str, body: Mapping[str, Any] | None = None
) -> Any:
    """What the connector answers the account itself."""
    response = httpx2.request(
        method,
        f"{connector_url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {account.access_token.get_secret_value()}"},
        json=body,
        timeout=_CONNECTOR_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def _workspace_record(connector_url: str, account: SyncE2EAccount, agent_id: str) -> Mapping[str, Any] | None:
    """The account's synced record of one workspace; None while the connector holds none."""
    records = _ask_connector(connector_url, account, "GET", "/sync/records")["records"]
    return next((record for record in records if record["agent_id"] == agent_id), None)


def _record_field(connector_url: str, account: SyncE2EAccount, agent_id: str, name: str) -> Callable[[], str | None]:
    """A reader of one field of the account's synced record of a workspace; None while the connector holds none."""
    return lambda: (_workspace_record(connector_url, account, agent_id) or {}).get(name)


def _machine_of(connector_url: str, account: SyncE2EAccount, agent_id: str) -> Mapping[str, Any]:
    """The Imbue Cloud machine the account holds for one workspace, as the connector lists it."""
    machines = _ask_connector(connector_url, account, "GET", "/workspaces")
    matching = [machine for machine in machines if machine.get("agent_id") == agent_id]
    assert len(matching) == 1, f"Expected one machine for {agent_id} among {machines}"
    return matching[0]


def _open_settings(client: _Client, query: str, ready_selector: str) -> None:
    """Load Settings at ``query`` and wait for the control the caller is about to use."""
    client.page.goto(f"{client.base_url}{query}", wait_until="domcontentloaded")
    client.page.wait_for_selector(ready_selector, state="visible", timeout=_UI_TIMEOUT_MS)


def _workspace_settings_route(agent_id: str, group: str) -> str:
    """The route of one page of a workspace's own settings, which both clients route alike."""
    return f"/settings?workspace={agent_id}&tab=workspace&group={group}"


def _open_workspace_page(client: _Client, group: str, ready_selector: str) -> None:
    _open_settings(client, _workspace_settings_route(client.agent_id, group), ready_selector)


def _open_account_page(client: _Client, account: SyncE2EAccount, ready_selector: str) -> None:
    _open_settings(client, f"{ACCOUNT_SETTINGS_ROUTE}&{ACCOUNT_QUERY_PARAMETER}={account.user_id}", ready_selector)


def _wait_for_filled(page: Page, selector: str) -> None:
    """Wait for a field the page fills from what it loaded, so a typed value is not overwritten by that load."""
    page.wait_for_function(
        "(selector) => document.querySelector(selector)?.value !== ''", arg=selector, timeout=_UI_TIMEOUT_MS
    )


# What both clients change, on a workspace either can reach.


def _rename_the_workspace(client: _Client, read_name: Callable[[], str | None]) -> None:
    new_name = f"settings-{get_short_random_string()}"
    _open_workspace_page(client, "general", "#workspace-name-input")
    _wait_for_filled(client.page, "#workspace-name-input")

    client.page.fill("#workspace-name-input", new_name)
    client.page.click("#rename-save-btn")

    _wait_for_value(
        f"The workspace's name after a rename from the {client.name}", read_name, lambda name: name == new_name
    )


def _recolor_the_workspace(client: _Client, read_color: Callable[[], str | None]) -> None:
    new_color = _TEAL if read_color() != _TEAL else _PLUM
    _open_workspace_page(client, "general", "#color-hex-input")
    _wait_for_filled(client.page, "#color-hex-input")

    client.page.fill("#color-hex-input", new_color)
    client.page.press("#color-hex-input", "Enter")

    _wait_for_value(
        f"The workspace's color after a change from the {client.name}", read_color, lambda color: color == new_color
    )


def _backups_fact(reads: _WorkspaceReads, *path: str) -> Callable[[], Any]:
    """One fact of the workspace's own account of its backups, or None while it does not say."""

    def read() -> Any:
        fact: Any = reads.backups()
        for name in path:
            fact = fact.get(name) if isinstance(fact, Mapping) else None
        return fact

    return read


def _save_where_the_backups_go(client: _Client, provider: str) -> None:
    page = client.page
    _open_workspace_page(client, "backup", "#backup-configure")
    if page.locator("#backup-configure-form").count() == 0:
        page.click("#backup-configure-toggle-btn")
    page.wait_for_selector("#backup-provider-select", state="visible", timeout=_UI_TIMEOUT_MS)
    page.select_option("#backup-provider-select", provider)
    page.click("#backup-configure-submit-btn")


def _decline_the_master_password_question_if_asked(page: Page) -> None:
    """Press "Not now" on the question an account with no master password may be asked before backups are turned on."""
    try:
        page.wait_for_selector("#backups-question-decline", state="visible", timeout=_BACKUPS_QUESTION_WAIT_MS)
    except PlaywrightTimeoutError:
        logger.debug("The master password question was not asked")
    else:
        page.click("#backups-question-decline")


def _turn_backups_off_and_on(client: _Client, reads: _WorkspaceReads) -> None:
    """Turn the workspace's backups off, then on again to Imbue Cloud's storage, which is where a create left them."""
    destination = _backups_fact(reads, "destination")
    _wait_for_value("Where the workspace says its backups go", destination, lambda stored: stored == "IMBUE_CLOUD")

    _save_where_the_backups_go(client, "NONE")
    _wait_for_value(
        f"Where the workspace says its backups go after the {client.name} turned them off",
        destination,
        lambda stored: stored == "NONE",
    )

    _save_where_the_backups_go(client, "IMBUE_CLOUD")
    _decline_the_master_password_question_if_asked(client.page)
    _wait_for_value(
        f"Where the workspace says its backups go after the {client.name} chose Imbue Cloud's storage",
        destination,
        lambda stored: stored == "IMBUE_CLOUD",
    )
    _wait_for_value(
        "How the setup of the workspace's backups stands",
        _backups_fact(reads, "setup", "state"),
        lambda state: state == "READY",
        _BACKUP_SETUP_TIMEOUT_SECONDS,
    )


def _change_the_backup_interval(client: _Client, reads: _WorkspaceReads) -> None:
    _open_workspace_page(client, "backup", "#backup-interval-select")

    for seconds in (_SIX_HOURS_SECONDS, _HOUR_SECONDS):
        client.page.select_option("#backup-interval-select", str(seconds))
        _wait_for_value(
            f"The workspace's backup interval after the {client.name} chose {seconds}s",
            _backups_fact(reads, "settings", "interval_seconds"),
            lambda stored, seconds=seconds: stored == seconds,
        )


def _turn_backup_verification_off_and_on(client: _Client, reads: _WorkspaceReads) -> None:
    _open_workspace_page(client, "backup", "#backup-verification-btn")

    for label, is_wanted_enabled in (("Disable", False), ("Enable", True)):
        client.page.click(f'#backup-verification-btn:has-text("{label}")')
        _wait_for_value(
            f"Whether the workspace verifies its backups after {label} on the {client.name}",
            _backups_fact(reads, "is_verification_enabled"),
            lambda is_enabled, is_wanted_enabled=is_wanted_enabled: is_enabled is is_wanted_enabled,
        )


def _change_the_release_channel(client: _Client, reads: _WorkspaceReads) -> None:
    _open_workspace_page(client, "updates", "#ws-release-channel")
    settings_before = _wait_for_value(
        "The workspace's update settings", reads.update_settings, lambda settings: settings is not None
    )
    assert settings_before is not None
    channel_before = settings_before["channel"]
    other_channel = "beta" if channel_before != "beta" else "alpha"

    client.page.select_option("#ws-release-channel", other_channel)
    written = _wait_for_value(
        f"The channel in the workspace's update settings after a change from the {client.name}",
        reads.update_settings,
        lambda settings: settings is not None and settings["channel"] == other_channel,
    )
    client.page.select_option("#ws-release-channel", channel_before)
    _wait_for_value(
        "The channel once it is set back",
        reads.update_settings,
        lambda settings: settings is not None and settings["channel"] == channel_before,
    )

    # A change of channel writes the channel alone.
    assert written is not None
    assert {**written, "channel": channel_before} == settings_before


def _open_the_updates_page_past_its_offer(client: _Client) -> None:
    """Open the workspace's Updates page on its choices, accepting the one-time offer that stands in for them.

    A desktop that has not answered the offer of automatic updates is shown it where the choices go, and the
    account has no update settings of its own until it answers. The page draws the choices until it has read
    whether the offer was answered, and the offer in their place once it has read that it was not. So the
    page's own read of that answer is waited for, and says which of the two the page settles on.
    """
    page = client.page
    address = f"{client.base_url}{_workspace_settings_route(client.agent_id, 'updates')}"
    match client.kind:
        case _ClientKind.WEB:
            # The web makes no such offer.
            page.goto(address, wait_until="domcontentloaded")
        case _ClientKind.DESKTOP:
            with page.expect_response(
                lambda response: _APP_SETTINGS_READ_MARKER in response.url and response.request.method == "GET",
                timeout=_UI_TIMEOUT_MS,
            ) as answer_read:
                page.goto(address, wait_until="domcontentloaded")
            if answer_read.value.json().get("auto_update_prompt_decision") is None:
                try:
                    page.wait_for_selector("#ws-auto-update-pitch-accept", state="visible", timeout=_OFFER_TIMEOUT_MS)
                except PlaywrightTimeoutError:
                    # A workspace with an update setting of its own is shown that, whatever the offer's answer.
                    logger.debug("The Updates page drew no offer for an install that has not answered it")
                else:
                    page.click("#ws-auto-update-pitch-accept")
        case _ as unreachable:
            assert_never(unreachable)
    page.wait_for_selector("#ws-auto-update-choices", state="visible", timeout=_UI_TIMEOUT_MS)


def _change_the_workspaces_own_update_choice(client: _Client, reads: _WorkspaceReads) -> None:
    def own_setting(name: str) -> Callable[[], Any]:
        return lambda: (reads.update_settings() or {}).get(name, "unread")

    _open_the_updates_page_past_its_offer(client)

    client.page.click('#ws-auto-update-choices [data-auto-update-choice="manual"]')
    _wait_for_value(
        f"is_auto_update_enabled_here after 'Update this workspace manually' on the {client.name}",
        own_setting("is_auto_update_enabled_here"),
        lambda is_enabled_here: is_enabled_here is False,
    )

    client.page.click('#ws-auto-update-choices [data-auto-update-choice="automatic"]')
    _wait_for_value(
        f"is_auto_update_enabled_here after 'Update this workspace automatically' on the {client.name}",
        own_setting("is_auto_update_enabled_here"),
        lambda is_enabled_here: is_enabled_here is True,
    )

    client.page.wait_for_selector("#update-window-start-workspace", state="visible", timeout=_UI_TIMEOUT_MS)
    client.page.select_option("#update-window-start-workspace", "22")
    _wait_for_value(
        "The first hour of the workspace's own quiet hours",
        own_setting("window_start_hour_here"),
        lambda start_hour: start_hour == 22,
    )
    assert own_setting("is_auto_update_enabled_here")() is True

    client.page.click('#ws-auto-update-choices [data-auto-update-choice="studio"]')
    _wait_for_value(
        "The workspace's own answer on auto-update after 'Use Studio settings'",
        own_setting("is_auto_update_enabled_here"),
        lambda is_enabled_here: is_enabled_here is None,
    )
    assert own_setting("window_start_hour_here")() == 22

    client.page.click("#ws-quiet-hours-use-studio")
    _wait_for_value(
        "The workspace's own quiet hours after 'Use Studio's quiet hours'",
        own_setting("window_start_hour_here"),
        lambda start_hour: start_hour is None,
    )


def _press_the_suggestions_switch(client: _Client, reads: _WorkspaceReads) -> None:
    was_enabled = _wait_for_value(
        "The chat app's next-step suggestions switch",
        reads.is_next_step_suggestions_enabled,
        lambda is_enabled: is_enabled is not None,
    )
    _open_workspace_page(client, "suggestions", _SETTLED_NEXT_STEP_SWITCH)

    for is_wanted_enabled in (not was_enabled, was_enabled):
        client.page.click(_SETTLED_NEXT_STEP_SWITCH)
        _wait_for_value(
            f"The chat app's next-step suggestions switch after a press on the {client.name}",
            reads.is_next_step_suggestions_enabled,
            lambda is_enabled, is_wanted_enabled=is_wanted_enabled: is_enabled is is_wanted_enabled,
        )


def _grant_the_workspace_and_take_the_grant_back(client: _Client, reads: _WorkspaceReads) -> None:
    # An address no account has is granted as the address itself.
    grantee_email = f"settings-grantee-{get_short_random_string()}@imbue.com"
    page = client.page
    _open_workspace_page(client, "sharing", "#ws-share-add-btn")

    page.fill("#ws-share-add-value", grantee_email)
    page.click("#ws-share-add-btn")
    _wait_for_value(
        f"The addresses the workspace is granted to after a grant from the {client.name}",
        reads.granted_emails,
        lambda emails: emails is not None and grantee_email in emails,
    )

    if page.locator('#ws-share-access-trigger[aria-expanded="false"]').count() > 0:
        page.click("#ws-share-access-trigger")
    page.click(f'button[aria-label="Remove {grantee_email}"]')
    _wait_for_value(
        "The addresses the workspace is granted to once the grant is removed",
        reads.granted_emails,
        lambda emails: emails is not None and grantee_email not in emails,
    )


def _switch_the_accounts_plan(client: _Client, connector_url: str, account: SyncE2EAccount) -> None:
    def plan_name() -> str:
        return str(_ask_connector(connector_url, account, "GET", "/account")["plan_name"])

    _open_account_page(client, account, 'select[name="plan"]')
    if plan_name() == _LARGER_PLAN:
        return

    client.page.select_option('select[name="plan"]', _LARGER_PLAN)
    client.page.get_by_role("button", name="Switch plan").click()

    _wait_for_value(
        f"The account's plan after a switch from the {client.name}", plan_name, lambda name: name == _LARGER_PLAN
    )


def _record_a_resize_of_the_cloud_machine(client: _Client, connector_url: str, account: SyncE2EAccount) -> None:
    def machine() -> Mapping[str, Any]:
        return _machine_of(connector_url, account, client.agent_id)

    memory_units = machine()["memory_units"]
    wanted_units = memory_units + _MACHINE_UNIT_STEP
    _open_workspace_page(client, "general", "#machine-size-memory_gb")
    # The size is drawn into the element its loading line had, and an id Mithril only takes away from an
    # element stays on it as the text "null".
    ids_in_the_section = client.page.eval_on_selector_all(
        "#machine-size-section [id]", "(elements) => elements.map((element) => element.id)"
    )

    client.page.select_option("#machine-size-memory_gb", str(wanted_units))
    client.page.click("#machine-resize-btn")

    recorded = _wait_for_value(
        f"The machine's recorded target after a resize from the {client.name}",
        machine,
        lambda listed: listed["target_memory_units"] == wanted_units,
    )
    # Nothing is applied until the machine restarts, which is the machine-resize suite's to test.
    assert recorded["memory_units"] == memory_units
    client.page.wait_for_selector("#machine-size-restart-btn", state="visible", timeout=_UI_TIMEOUT_MS)
    assert "machine-size-current" in ids_in_the_section
    assert not {"null", "undefined"} & set(ids_in_the_section), ids_in_the_section


def _press_the_email_notifications_switch(client: _Client, connector_url: str, account: SyncE2EAccount) -> None:
    def is_email_enabled() -> bool:
        return bool(
            _ask_connector(connector_url, account, "GET", "/accounts/me/notification-preferences")["email_enabled"]
        )

    switch = f'[data-email-notifications="{account.user_id}"]'
    was_enabled = is_email_enabled()
    _open_account_page(client, account, switch)

    for is_wanted_enabled in (not was_enabled, was_enabled):
        client.page.wait_for_selector(
            f'{switch}[aria-checked="{str(not is_wanted_enabled).lower()}"]', timeout=_UI_TIMEOUT_MS
        )
        client.page.click(switch)
        _wait_for_value(
            f"The account's email preference after a press on the {client.name}",
            is_email_enabled,
            lambda is_enabled, is_wanted_enabled=is_wanted_enabled: is_enabled is is_wanted_enabled,
        )


def _change_the_accounts_name_and_picture(
    client: _Client, connector_url: str, account: SyncE2EAccount, scratch_dir: Path
) -> None:
    def profile() -> Mapping[str, Any]:
        return _ask_connector(connector_url, account, "GET", "/accounts/api/profile")

    new_name = f"Settings {get_short_random_string()}"
    picture_file = scratch_dir / f"picture-{client.name}.png"
    picture_file.write_bytes(_ONE_PIXEL_PNG)
    picture_before = profile()["profile_picture_url"]
    _open_account_page(client, account, "#profile-name")

    client.page.fill("#profile-name", new_name)
    client.page.click("#profile-name-save")
    _wait_for_value(
        f"The account's display name after a change from the {client.name}",
        lambda: profile()["display_name"],
        lambda name: name == new_name,
    )

    client.page.set_input_files(_PROFILE_PICTURE_FILE_INPUT, str(picture_file))
    client.page.wait_for_selector("#profile-picture-use", state="visible", timeout=_UI_TIMEOUT_MS)
    client.page.click("#profile-picture-use")
    _wait_for_value(
        f"The account's picture after one is chosen on the {client.name}",
        lambda: profile()["profile_picture_url"],
        lambda picture_url: picture_url is not None and picture_url != picture_before,
    )

    client.page.wait_for_selector("#profile-picture-remove", state="visible", timeout=_UI_TIMEOUT_MS)
    client.page.click("#profile-picture-remove")
    _wait_for_value(
        "The account's picture once it is removed",
        lambda: profile()["profile_picture_url"],
        lambda picture_url: picture_url is None,
    )


def _see_what_the_machine_can_connect(client: _Client) -> None:
    """The page is drawn from the machine's doorway: over SSH for the desktop, over the signed listener for the web."""
    _open_workspace_page(client, "permissions", "#settings-permission-sections")

    client.page.get_by_text("GitHub", exact=True).first.wait_for(state="visible", timeout=_UI_TIMEOUT_MS)

    assert client.page.locator('[data-perm-nav="add-connection"]').count() == 1


# What only the desktop app has.


def _read_studio_config(state_dir: Path) -> dict[str, Any]:
    config_file = state_dir / "config.toml"
    return tomllib.loads(config_file.read_text()) if config_file.is_file() else {}


def _read_studio_state_json(state_dir: Path, relative_path: str) -> Any:
    """A JSON file of the desktop app's state directory, or None while the app has written none."""
    state_file = state_dir / relative_path
    return json.loads(state_file.read_text()) if state_file.is_file() else None


def _open_studio_section(client: _Client, section: str, ready_selector: str, account_id: str | None) -> None:
    account_query = "" if account_id is None else f"&{ACCOUNT_QUERY_PARAMETER}={account_id}"
    _open_settings(client, f"/settings?tab=studio&section={section}{account_query}", ready_selector)


def _choose_the_notification_style(client: _Client, state_dir: Path) -> None:
    _open_studio_section(client, "notifications", "#notification-style-cards", None)

    for style in ("cards", "both"):
        client.page.click(f"#notification-style-{style}")
        _wait_for_value(
            f"notification_style in config.toml after choosing {style}",
            lambda: _read_studio_config(state_dir).get("notification_style"),
            lambda stored, style=style: stored == style,
        )


def _press_the_error_reporting_switch(client: _Client, state_dir: Path) -> None:
    was_reporting = _read_studio_config(state_dir).get("report_unexpected_errors", True)
    _open_studio_section(client, "error-reporting", "#report-errors-toggle", None)

    for is_reporting in (not was_reporting, was_reporting):
        client.page.click("#report-errors-toggle")
        _wait_for_value(
            f"report_unexpected_errors in config.toml after a press toward {is_reporting}",
            lambda: _read_studio_config(state_dir).get("report_unexpected_errors"),
            lambda stored, is_reporting=is_reporting: stored is is_reporting,
        )


def _choose_the_display_zoom(client: _Client, state_dir: Path) -> None:
    _open_studio_section(client, "display", "#display-zoom-select", None)

    for percent in (110, 100):
        client.page.select_option("#display-zoom-select", str(percent))
        _wait_for_value(
            f"display-zoom.json after choosing {percent}%",
            lambda: _read_studio_state_json(state_dir, "display-zoom.json"),
            lambda stored, percent=percent: stored == {"percent": percent},
        )


def _allow_agents_to_run_commands_and_take_it_back(client: _Client, state_dir: Path) -> None:
    page = client.page
    _open_studio_section(client, "this-computer", "#remote-execution-switch", None)

    page.click("#remote-execution-switch")
    page.wait_for_selector("#remote-execution-warning", state="visible", timeout=_UI_TIMEOUT_MS)
    is_confirmable_before_the_warning_is_read = page.is_enabled("#remote-execution-confirm")
    page.click("#remote-execution-acknowledge")
    page.click("#remote-execution-confirm")
    _wait_for_value(
        "allow_agent_command_execution in config.toml after the warning is acknowledged",
        lambda: _read_studio_config(state_dir).get("allow_agent_command_execution"),
        lambda is_allowed: is_allowed is True,
    )

    page.wait_for_selector('#remote-execution-switch[aria-checked="true"]', timeout=_UI_TIMEOUT_MS)
    page.click("#remote-execution-switch")
    _wait_for_value(
        "allow_agent_command_execution once the switch is pressed back",
        lambda: _read_studio_config(state_dir).get("allow_agent_command_execution"),
        lambda is_allowed: is_allowed is False,
    )
    assert not is_confirmable_before_the_warning_is_read


def _press_the_memory_warning_switch(client: _Client, state_dir: Path) -> None:
    def is_warning_kept() -> bool:
        stored = _read_studio_state_json(state_dir, "device_resource_warnings.json")
        return stored is not None and stored["memory_warning_percent"] is not None

    switch = "#device-warning-memory-switch"
    _open_studio_section(client, "this-computer", switch, None)
    was_warning = is_warning_kept()

    for is_warning in (not was_warning, was_warning):
        client.page.wait_for_selector(
            f'{switch}[aria-checked="{str(not is_warning).lower()}"]', timeout=_UI_TIMEOUT_MS
        )
        client.page.click(switch)
        _wait_for_value(
            f"memory_warning_percent in device_resource_warnings.json after a press toward {is_warning}",
            is_warning_kept,
            lambda is_kept, is_warning=is_warning: is_kept is is_warning,
        )


def _keep_a_microphone_choice(client: _Client, state_dir: Path) -> None:
    def kept_choice() -> str | None:
        record = _read_studio_state_json(state_dir, f"workspace_install_settings/{client.agent_id}.json")
        return None if record is None else record.get("client_permissions", {}).get("microphone")

    _open_settings(
        client,
        f"{_workspace_settings_route(client.agent_id, 'permissions')}&perm_section=client-permissions",
        _MICROPHONE_CHOICE.format("denied"),
    )

    client.page.click(_MICROPHONE_CHOICE.format("denied"))
    _wait_for_value(
        "The workspace's record on this computer after Don't allow", kept_choice, lambda choice: choice == "denied"
    )

    client.page.click(_MICROPHONE_CHOICE.format("default"))
    _wait_for_value(
        "The workspace's record once the choice is back on the default", kept_choice, lambda choice: choice is None
    )


def _choose_the_workspaces_timezone(client: _Client, run: _RunInWorkspace) -> None:
    def recorded_zone() -> str | None:
        recorded = run(f"cat {USER_TIMEZONE_PATH}")
        return None if recorded is None else recorded.strip()

    page = client.page
    _open_workspace_page(client, "timezone", "#timezone-select")
    zone_before = recorded_zone()
    offered_zones = page.eval_on_selector_all(
        "#timezone-select option", "(options) => options.map((option) => option.value).filter((zone) => zone !== '')"
    )
    wanted_zone = next(zone for zone in offered_zones if zone != zone_before)

    page.select_option("#timezone-select", wanted_zone)
    page.click("#timezone-save-btn")

    _wait_for_value(
        f"The workspace's recorded timezone after {wanted_zone} was chosen for it",
        recorded_zone,
        lambda zone: zone == wanted_zone,
    )


def _mngr_agents(root_name: str, host_config_root: Path) -> dict[str, dict[str, Any]]:
    """Every agent the desktop app's own mngr lists, by agent id.

    mngr exits non-zero when any provider of the app's profile could not be read, and still lists the agents
    of the ones that could, so the listing is taken whatever the exit status.
    """
    finished = run_mngr_for_profile(
        ["list", "--format", "json", "--on-error", "continue"],
        mngr_host_dir=mngr_host_dir_for(root_name),
        mngr_prefix=mngr_prefix_for(root_name),
        cwd=host_config_root,
        timeout=_MNGR_LIST_TIMEOUT_SECONDS,
    )
    json_start = finished.stdout.find("{")
    listing = _json_or_none(finished.stdout[json_start:]) if json_start >= 0 else None
    assert listing is not None, (
        f"`mngr list` printed no listing (exit {finished.returncode}): {finished.stderr[-500:]}"
    )
    return {str(agent["id"]): agent for agent in listing["agents"]}


def _resize_the_container(client: _Client, root_name: str, host_config_root: Path, container_name: str) -> None:
    def nano_cpus() -> int:
        return int(_docker_inspect(container_name, "{{.HostConfig.NanoCpus}}"))

    def cpu_quota() -> str | None:
        quota = _run_in_container(container_name)("cat /sys/fs/cgroup/cpu.max")
        return None if quota is None else quota.strip()

    page = client.page
    cpu_count_before = nano_cpus() // _NANO_CPUS_PER_CPU
    wanted_cpu_count = 2 if cpu_count_before != 2 else 3
    _open_workspace_page(client, "general", "#machine-size-cpu_count")
    _wait_for_filled(page, "#machine-size-cpu_count")

    page.fill("#machine-size-cpu_count", str(wanted_cpu_count))
    page.click("#machine-resize-btn")

    _wait_for_value(
        f"The container's CPU cap after a resize to {wanted_cpu_count} CPUs",
        nano_cpus,
        lambda capped: capped == wanted_cpu_count * _NANO_CPUS_PER_CPU,
    )
    # The resize restarts the workspace, whose services then have to answer again.
    _wait_for_value(
        "The workspace's host state after the resize's restart",
        lambda: _mngr_agents(root_name, host_config_root).get(client.agent_id, {}).get("host", {}).get("state"),
        lambda state: state == "RUNNING",
        _RESTART_TIMEOUT_SECONDS,
    )
    _wait_for_value(
        "The container's own cpu.max after the restart",
        cpu_quota,
        lambda quota: quota == f"{wanted_cpu_count * _CPU_PERIOD_MICROSECONDS} {_CPU_PERIOD_MICROSECONDS}",
        _RESTART_TIMEOUT_SECONDS,
    )


def _docker_inspect(container_name: str, format_text: str) -> str:
    """What Docker itself holds for the container, which is where its limits are kept."""
    finished = subprocess.run(
        ["docker", "inspect", "--format", format_text, container_name],
        capture_output=True,
        text=True,
        timeout=_WORKSPACE_COMMAND_TIMEOUT_SECONDS,
        check=True,
    )
    return finished.stdout.strip()


def _change_the_accounts_update_window(
    client: _Client, account: SyncE2EAccount, state_dir: Path, reads: _WorkspaceReads
) -> None:
    def account_settings() -> Mapping[str, Any]:
        stored = _read_studio_state_json(state_dir, f"account_documents/settings/{account.user_id}.json")
        return {} if stored is None or not stored["documents"] else stored["documents"][0]["metadata"]

    page = client.page
    _open_the_updates_page_past_its_offer(client)
    _open_studio_section(client, "updates", "#update-window-start-app", account.user_id)
    start_hour_before = int(page.input_value("#update-window-start-app"))
    end_hour = int(page.input_value("#update-window-end-app"))
    wanted_start_hour = next(hour for hour in range(24) if hour not in (start_hour_before, end_hour))

    page.select_option("#update-window-start-app", str(wanted_start_hour))

    _wait_for_value(
        f"The account's settings after its window's first hour is set to {wanted_start_hour}",
        lambda: account_settings().get("update_window_start_hour"),
        lambda hour: hour == wanted_start_hour,
    )
    _wait_for_value(
        "The account's window as the running workspace holds it",
        lambda: (reads.update_settings() or {}).get("window_start_hour"),
        lambda hour: hour == wanted_start_hour,
    )


# The journeys.


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1700, func_only=False)
def test_the_desktop_changes_the_settings_of_a_workspace_on_this_computer(
    subtests: pytest.Subtests,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    release_e2e_run: None,
) -> None:
    root_name = f"minds-ci-e2e{get_short_random_string()}"
    default_workspace_template_path, host_config_root = prepare_electron_workspace_inputs(
        tmp_path, monkeypatch, root_name
    )
    container_name_prefix = mngr_prefix_for(root_name)
    state_dir = minds_dir_for_role(MindsPathRole.STATE, root_name)

    def change_every_setting(workspace: Frame) -> None:
        page = workspace.page
        agent_id = workspace_coordinate_from_subdomain(workspace.url)
        client = _Client(
            kind=_ClientKind.DESKTOP, page=page, base_url=backend_origin_from_page(page), agent_id=agent_id
        )
        container_names = running_workspace_container_names(container_name_prefix)
        assert len(container_names) == 1, f"Expected one running workspace container: {container_names}"
        run = _run_in_container(container_names[0])
        reads = _reads_through_a_shell(run)

        def workspace_label(name: str) -> Callable[[], str | None]:
            return lambda: _mngr_agents(root_name, host_config_root).get(agent_id, {}).get("labels", {}).get(name)

        with subtests.test(msg="General: the name"):
            _rename_the_workspace(client, workspace_label(WORKSPACE_DISPLAY_NAME_LABEL))
        with subtests.test(msg="General: the color"):
            _recolor_the_workspace(client, workspace_label(WORKSPACE_COLOR_LABEL))
        with subtests.test(msg="Updates: the release channel"):
            _change_the_release_channel(client, reads)
        with subtests.test(msg="Updates: the workspace's own choice"):
            _change_the_workspaces_own_update_choice(client, reads)
        with subtests.test(msg="Suggestions: the next-step switch"):
            _press_the_suggestions_switch(client, reads)
        with subtests.test(msg="Timezone: a zone chosen for the workspace"):
            _choose_the_workspaces_timezone(client, run)
        with subtests.test(msg="Permissions: the microphone choice"):
            _keep_a_microphone_choice(client, state_dir)
        with subtests.test(msg="Studio: the notification style"):
            _choose_the_notification_style(client, state_dir)
        with subtests.test(msg="Studio: error reporting"):
            _press_the_error_reporting_switch(client, state_dir)
        with subtests.test(msg="Studio: the display zoom"):
            _choose_the_display_zoom(client, state_dir)
        with subtests.test(msg="Studio: commands from agents"):
            _allow_agents_to_run_commands_and_take_it_back(client, state_dir)
        with subtests.test(msg="Studio: the memory warning"):
            _press_the_memory_warning_switch(client, state_dir)
        # Last, since it restarts the workspace.
        with subtests.test(msg="General: the machine's size"):
            _resize_the_container(client, root_name, host_config_root, container_names[0])

    try:
        create_workspace_via_electron(
            default_workspace_template_path,
            f"settings-{get_short_random_string()}",
            find_free_port(),
            host_config_dir=host_config_root,
            on_workspace_ready=change_every_setting,
            first_run_provider_choice=LeaveFirstRunProviderPageSignedOut(),
        )
    finally:
        remove_containers_named_with_prefix(container_name_prefix)


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1700, func_only=False)
def test_the_desktop_changes_the_settings_of_an_imbue_cloud_workspace_and_of_its_account(
    subtests: pytest.Subtests,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    release_e2e_pool: ReleaseE2EPool,
) -> None:
    # The app asks the pool for a slice at the run's own commit, and drives the machine it gets.
    monkeypatch.setenv(WORKSPACE_BRANCH_ENV_VAR, str(release_e2e_pool.ref))
    require_the_checkouts_doorway_machine_package()
    runtime = prepare_desktop_e2e_runtime(tmp_path, monkeypatch, sync_e2e_env)
    template_path = clone_template_at_commit(runtime.template_path, str(release_e2e_pool.ref), tmp_path)
    connector_url = sync_e2e_env.connector_url
    account = sync_e2e_account

    try:
        with electron_app_session(template_path, find_free_port(), runtime.host_config_root) as (browser, page):
            origin = sign_in_desktop_headless(runtime, page, account)
            wait_for_account_imbue_cloud_provider(runtime, account.user_id)
            workspace = drive_create_flow(
                browser,
                page,
                template_path,
                f"settings-{get_short_random_string()}",
                launch_mode="IMBUE_CLOUD",
                region=str(release_e2e_pool.region),
                first_run_provider_choice=LeaveFirstRunProviderPageSignedOut(),
                account_id=account.user_id,
            )
            agent_id = workspace_coordinate_from_subdomain(workspace.url)
            client = _Client(kind=_ClientKind.DESKTOP, page=page, base_url=origin, agent_id=agent_id)
            reads = _reads_through_a_shell(_run_through_app_mngr(runtime, agent_id))

            with subtests.test(msg="General: the name"):
                _rename_the_workspace(client, _record_field(connector_url, account, agent_id, "display_name"))
            with subtests.test(msg="General: the color"):
                _recolor_the_workspace(client, _record_field(connector_url, account, agent_id, "color"))
            with subtests.test(msg="Updates: the release channel"):
                _change_the_release_channel(client, reads)
            with subtests.test(msg="Updates: the workspace's own choice"):
                _change_the_workspaces_own_update_choice(client, reads)
            with subtests.test(msg="Updates: the account's window"):
                _change_the_accounts_update_window(client, account, runtime.state_root, reads)
            with subtests.test(msg="Suggestions: the next-step switch"):
                _press_the_suggestions_switch(client, reads)
            with subtests.test(msg="Sharing: a grant"):
                _grant_the_workspace_and_take_the_grant_back(client, reads)
            with subtests.test(msg="Backup: off and on"):
                _turn_backups_off_and_on(client, reads)
            with subtests.test(msg="Backup: the interval"):
                _change_the_backup_interval(client, reads)
            with subtests.test(msg="Backup: verification"):
                _turn_backup_verification_off_and_on(client, reads)
            with subtests.test(msg="Permissions: what the machine can connect"):
                _see_what_the_machine_can_connect(client)
            with subtests.test(msg="Account: the plan"):
                _switch_the_accounts_plan(client, connector_url, account)
            with subtests.test(msg="General: the machine's size"):
                _record_a_resize_of_the_cloud_machine(client, connector_url, account)
            with subtests.test(msg="Account: email notifications"):
                _press_the_email_notifications_switch(client, connector_url, account)
            with subtests.test(msg="Account: the name and the picture"):
                _change_the_accounts_name_and_picture(client, connector_url, account, tmp_path)
    finally:
        release_account_pool_hosts_best_effort(runtime.connector.base_url, account)


@pytest.mark.minds_snapshot_resume
@pytest.mark.timeout(1700, func_only=False)
def test_the_web_changes_the_settings_of_an_imbue_cloud_workspace_and_of_its_account(
    request: pytest.FixtureRequest,
    subtests: pytest.Subtests,
    tmp_path: Path,
    web_session: WebSession,
    sync_e2e_account: SyncE2EAccount,
    release_e2e_pool: ReleaseE2EPool,
) -> None:
    connector_url = str(web_session.connector_url)
    account = sync_e2e_account
    workspace = create_workspace_from_web(
        web_session,
        f"settings-{get_short_random_string()}",
        str(release_e2e_pool.region),
        LeaveFirstRunProviderPageSignedOut(),
        test_id=request.node.nodeid,
    )
    agent_id = str(workspace.agent_id)

    try:
        # The workspace stays framed on the page that created it, which is where what it holds is read
        # from; its settings are changed on a second page of the same browser.
        client = _Client(
            kind=_ClientKind.WEB,
            page=web_session.context.new_page(),
            base_url=str(web_session.web_url),
            agent_id=agent_id,
        )
        reads = _reads_through_the_frame(workspace.page)

        with subtests.test(msg="General: the name"):
            _rename_the_workspace(client, _record_field(connector_url, account, agent_id, "display_name"))
        with subtests.test(msg="General: the color"):
            _recolor_the_workspace(client, _record_field(connector_url, account, agent_id, "color"))
        with subtests.test(msg="Backup: off and on"):
            _turn_backups_off_and_on(client, reads)
        with subtests.test(msg="Backup: the interval"):
            _change_the_backup_interval(client, reads)
        with subtests.test(msg="Updates: the release channel"):
            _change_the_release_channel(client, reads)
        with subtests.test(msg="Updates: the workspace's own choice"):
            _change_the_workspaces_own_update_choice(client, reads)
        with subtests.test(msg="Suggestions: the next-step switch"):
            _press_the_suggestions_switch(client, reads)
        with subtests.test(msg="Sharing: a grant"):
            _grant_the_workspace_and_take_the_grant_back(client, reads)
        with subtests.test(msg="Permissions: what the machine can connect"):
            _see_what_the_machine_can_connect(client)
        with subtests.test(msg="Account: the channel for new workspaces"):
            _keep_the_channel_for_new_workspaces(client)
        with subtests.test(msg="Account: the plan"):
            _switch_the_accounts_plan(client, connector_url, account)
        with subtests.test(msg="General: the machine's size"):
            _record_a_resize_of_the_cloud_machine(client, connector_url, account)
        with subtests.test(msg="Account: email notifications"):
            _press_the_email_notifications_switch(client, connector_url, account)
        with subtests.test(msg="Account: the name and the picture"):
            _change_the_accounts_name_and_picture(client, connector_url, account, tmp_path)
        with subtests.test(msg="A workspace opened by its own address is given its account's settings"):
            _open_the_workspace_by_its_address_after_the_accounts_settings_changed(
                client, connector_url, account, workspace.page
            )
    finally:
        destroy_web_workspace_best_effort(workspace)


def _create_a_workspace_on_this_computer_under_the_account(
    browser: Browser, page: Page, template_path: Path, account: SyncE2EAccount
) -> str:
    """Create a Docker workspace from the account's create form, as its owner does; return its agent id.

    A create on this computer that backs up asks an account with no master password whether to set one,
    between the form's submit and the creating page, so what follows the submit is driven here.
    """
    submit_create_form(
        page, template_path, f"settings-{get_short_random_string()}", launch_mode="DOCKER", account_id=account.user_id
    )
    _decline_the_master_password_question_if_asked(page)
    page.wait_for_selector("#creating", state="attached", timeout=_UI_TIMEOUT_MS)
    workspace = wait_for_workspace_ready_or_failure(browser, page, _LOCAL_CREATE_TIMEOUT_SECONDS)
    complete_first_run(page, workspace, LeaveFirstRunProviderPageSignedOut(), label="settings")
    return workspace_coordinate_from_subdomain(workspace.url)


def _web_card_of(web_page: Page, agent_id: str) -> Mapping[str, Any] | None:
    """The home page's card of one workspace as the web client draws it now, or None while it draws none."""
    card = web_page.query_selector(f'[data-row-kind][data-agent-id="{agent_id}"]')
    return None if card is None else card.evaluate(_READ_WEB_CARD_SCRIPT)


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1700, func_only=False)
def test_the_web_offers_no_restart_resize_or_removal_on_a_workspace_this_computer_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
) -> None:
    runtime = prepare_desktop_e2e_runtime(tmp_path, monkeypatch, sync_e2e_env)
    account = sync_e2e_account

    try:
        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            browser,
            page,
        ):
            sign_in_desktop_headless(runtime, page, account)
            agent_id = _create_a_workspace_on_this_computer_under_the_account(
                browser, page, runtime.template_path, account
            )
            # A second browser beside the app's, on the Playwright the app's session already runs.
            with signed_in_web_session(browser.browser_type, sync_e2e_env.connector_url, account) as web:
                web_page = web.context.new_page()
                web_page.goto(str(web.web_url), wait_until="domcontentloaded")
                # Until its share is up the workspace is a card the web cannot open; then one it can.
                card = _wait_for_value(
                    "The web's card of the workspace this computer runs",
                    lambda: _web_card_of(web_page, agent_id),
                    lambda drawn: drawn is not None and drawn["kind"] == "live",
                    _WEB_ACCESS_TIMEOUT_SECONDS,
                )
                web_page.goto(
                    f"{web.web_url}{_workspace_settings_route(agent_id, 'general')}", wait_until="domcontentloaded"
                )
                web_page.wait_for_selector("#machine-on-other-device", state="visible", timeout=_UI_TIMEOUT_MS)
                where_it_is_managed = web_page.inner_text("#machine-on-other-device")
                ids_on_the_page = web_page.eval_on_selector_all(
                    "[id]", "(elements) => elements.map((element) => element.id)"
                )
    finally:
        remove_containers_named_with_prefix(runtime.mngr_prefix)

    assert card is not None
    assert card["runControls"] == []
    assert where_it_is_managed.startswith("This workspace runs on ")
    assert where_it_is_managed.endswith("Restart, resize or remove it from the Imbue Studio desktop app.")
    # Its name and color are its record's, which the web changes; its machine is not the web's to act on.
    assert "rename-section" in ids_on_the_page
    assert not {"machine-size-section", "destroy-btn", "null", "undefined"} & set(ids_on_the_page), ids_on_the_page


def _keep_the_channel_for_new_workspaces(client: _Client) -> None:
    page = client.page
    _open_settings(client, ACCOUNT_SETTINGS_ROUTE, "#new-workspace-channel")

    page.select_option("#new-workspace-channel", "beta")

    cookies = [cookie for cookie in page.context.cookies() if cookie["name"] == "minds_web_channel"]
    assert [cookie["value"] for cookie in cookies] == ["beta"]
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#new-workspace-channel", state="visible", timeout=_UI_TIMEOUT_MS)
    assert page.input_value("#new-workspace-channel") == "beta"


def _open_the_workspace_by_its_address_after_the_accounts_settings_changed(
    client: _Client, connector_url: str, account: SyncE2EAccount, frame_page: Page
) -> None:
    """A workspace holds its account's update window, and is given it again whenever it is opened.

    The window is changed where no client is on the workspace to hand it on (in the account's settings at the
    connector, as a change made on another computer arrives), and the workspace is then loaded by its own
    address. The web is served no list of workspaces with its page, so the workspace's page is up before the
    list has its row.
    """
    reads = _reads_through_the_frame(frame_page)
    held_before = _wait_for_value(
        "The workspace's update settings", reads.update_settings, lambda settings: settings is not None
    )
    assert held_before is not None
    wanted_start_hour = next(
        hour for hour in range(24) if hour not in (held_before["window_start_hour"], held_before["window_end_hour"])
    )
    # Every page on the workspace is taken off it, so that nothing hands the change on as it is made.
    frame_page.goto("about:blank")
    client.page.goto("about:blank")
    documents = _ask_connector(connector_url, account, "GET", f"/sync/documents/{_SETTINGS_DOCUMENT_KIND}")[
        "documents"
    ]
    current = next((document for document in documents if document["doc_id"] == _SETTINGS_DOCUMENT_ID), None)
    _ask_connector(
        connector_url,
        account,
        "PUT",
        f"/sync/documents/{_SETTINGS_DOCUMENT_KIND}/{_SETTINGS_DOCUMENT_ID}",
        {
            "kind": _SETTINGS_DOCUMENT_KIND,
            "doc_id": _SETTINGS_DOCUMENT_ID,
            # The window's two hours are written as a pair.
            "metadata": {
                "settings_format": 1,
                **({} if current is None else current["metadata"]),
                "update_window_start_hour": wanted_start_hour,
                "update_window_end_hour": held_before["window_end_hour"],
            },
            "state": "active",
            "revision": (0 if current is None else current["revision"]) + 1,
        },
    )

    frame_page.goto(f"{client.base_url}/workspace/{client.agent_id}", wait_until="domcontentloaded")

    _wait_for_value(
        "The account's window as the workspace holds it once it is opened by its own address",
        lambda: (reads.update_settings() or {}).get("window_start_hour"),
        lambda hour: hour == wanted_start_hour,
    )
