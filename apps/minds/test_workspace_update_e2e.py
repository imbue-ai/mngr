"""A workspace's update, run from start to finish by its own agent, on each kind of workspace and client.

Each test starts an update from the workspace's Updates tab, to a release that exists only inside that
workspace (a commit beside its own that adds one marker file, tagged ``ci-update-target``), and waits for the
workspace to say what the run came to. An update is an agent run of several minutes, so these run on release
dispatches alone: in the minds-snapshot offload sandbox, which holds Electron, a browser and Docker, with the
per-run CI env and its pool forwarded in for the tests that need them (the fixtures skip on any other run).
"""

import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final
from urllib.parse import urlsplit

import pytest
from loguru import logger
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame
from playwright.sync_api import Page
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.bootstrap import mngr_host_dir_for
from imbue.minds.bootstrap import mngr_prefix_for
from imbue.minds.desktop_client.e2e_workspace_runner import FirstRunProviderChoice
from imbue.minds.desktop_client.e2e_workspace_runner import LeaveFirstRunProviderPageSignedOut
from imbue.minds.desktop_client.e2e_workspace_runner import PROVIDER_CHOOSER_ANTHROPIC_LANE_SELECTOR
from imbue.minds.desktop_client.e2e_workspace_runner import SignInOnFirstRunProviderPage
from imbue.minds.desktop_client.e2e_workspace_runner import backend_origin_from_page
from imbue.minds.desktop_client.e2e_workspace_runner import create_workspace_via_electron
from imbue.minds.desktop_client.e2e_workspace_runner import drive_create_flow
from imbue.minds.desktop_client.e2e_workspace_runner import electron_app_session
from imbue.minds.desktop_client.e2e_workspace_runner import find_free_port
from imbue.minds.desktop_client.e2e_workspace_runner import sign_in_from_provider_chooser_list
from imbue.minds.desktop_client.e2e_workspace_runner import workspace_coordinate_from_subdomain
from imbue.minds.desktop_client.update_service import SIGN_IN_CHAT_PATH
from imbue.minds.desktop_client.workspace_defaults import WORKSPACE_BRANCH_ENV_VAR
from imbue.minds.testing import DesktopE2ERuntime
from imbue.minds.testing import ReleaseE2EPool
from imbue.minds.testing import SIGN_IN_BUTTON_SELECTOR
from imbue.minds.testing import SyncE2EAccount
from imbue.minds.testing import SyncE2EEnv
from imbue.minds.testing import UPDATED_VERDICT
from imbue.minds.testing import UPDATE_TARGET_MARKER_PATH
from imbue.minds.testing import UPDATE_TARGET_MARKER_TEXT
from imbue.minds.testing import UPDATE_TARGET_TAG
from imbue.minds.testing import UpdateOutcome
from imbue.minds.testing import UpdatesTabReading
from imbue.minds.testing import WebWorkspace
from imbue.minds.testing import clone_template_at_commit
from imbue.minds.testing import exec_in_workspace_container
from imbue.minds.testing import find_web_workspace_frame
from imbue.minds.testing import open_updates_tab_until
from imbue.minds.testing import prepare_desktop_e2e_runtime
from imbue.minds.testing import prepare_electron_workspace_inputs
from imbue.minds.testing import press_schedule_specific_version
from imbue.minds.testing import press_update_to_specific_version
from imbue.minds.testing import read_update_state_through_app
from imbue.minds.testing import read_update_state_through_frame
from imbue.minds.testing import release_account_pool_hosts_best_effort
from imbue.minds.testing import remove_containers_named_with_prefix
from imbue.minds.testing import require_the_checkouts_doorway_machine_package
from imbue.minds.testing import run_mngr_for_profile
from imbue.minds.testing import running_workspace_container_names
from imbue.minds.testing import sign_in_desktop_headless
from imbue.minds.testing import wait_for_account_imbue_cloud_provider
from imbue.minds.testing import wait_for_update_outcome
from imbue.minds.testing import wait_for_updates_tab
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.testing import get_short_random_string

_WORKSPACE_CHECKOUT_PATH: Final[str] = "/home/user/workspace"
# How long the tab may take to leave "Checking for updates" for what the workspace says of itself.
_TAB_READ_TIMEOUT_SECONDS: Final[float] = 180.0
# An update's agent prepares, applies and verifies in five to ten minutes; twice that is a run gone wrong.
_UPDATE_TIMEOUT_SECONDS: Final[float] = 1200.0
_DOCKER_EXEC_TIMEOUT_SECONDS: Final[int] = 60
_FRAME_EVENTS_PAUSE_MS: Final[float] = 500.0

# Makes the update's target in a workspace's checkout without touching its HEAD, index or working tree.
_MAKE_UPDATE_TARGET_SCRIPT: Final[str] = f"""
set -eu
cd {_WORKSPACE_CHECKOUT_PATH}
export GIT_INDEX_FILE="$(mktemp -u)"
export GIT_AUTHOR_NAME=minds-ci GIT_AUTHOR_EMAIL=minds-ci@imbue.com
export GIT_COMMITTER_NAME=minds-ci GIT_COMMITTER_EMAIL=minds-ci@imbue.com
git read-tree HEAD
blob="$(printf '%s' {shlex.quote(UPDATE_TARGET_MARKER_TEXT)} | git hash-object -w --stdin)"
git update-index --add --cacheinfo "100644,$blob,{UPDATE_TARGET_MARKER_PATH}"
commit="$(git commit-tree "$(git write-tree)" -p HEAD -m 'A release for the update release tests to update to')"
git tag --force {UPDATE_TARGET_TAG} "$commit"
rm -f "$GIT_INDEX_FILE"
"""


class _TabDrivenUpdate(FrozenModel):
    """What one update started from the Updates tab showed and came to."""

    tab_before: UpdatesTabReading = Field(description="The tab once it had read the workspace, before the press")
    outcome: UpdateOutcome = Field(description="What the workspace said the run came to")
    tab_after: UpdatesTabReading = Field(description="The tab once the run had ended")
    marker_text: str | None = Field(description="The marker file's text in the workspace after the run, or None")


def _anthropic_api_key_or_skip() -> SecretStr:
    anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not anthropic_api_key:
        pytest.skip("ANTHROPIC_API_KEY is required: an update is run by the workspace's agent")
    return SecretStr(anthropic_api_key)


def _is_read_of_the_workspace(reading: UpdatesTabReading) -> bool:
    return reading.situation not in (None, "checking") and reading.versions is not None


def _update_local_workspace_from_its_tab(workspace: Frame, container_name_prefix: str) -> _TabDrivenUpdate:
    page = workspace.page
    backend_origin = backend_origin_from_page(page)
    agent_id = workspace_coordinate_from_subdomain(workspace.url)
    container_names = running_workspace_container_names(container_name_prefix)
    assert len(container_names) == 1, f"Expected one running workspace container: {container_names}"
    made = exec_in_workspace_container(
        container_names[0], _MAKE_UPDATE_TARGET_SCRIPT, timeout=_DOCKER_EXEC_TIMEOUT_SECONDS
    )
    assert made.returncode == 0, f"Making the update target failed: {made.stderr}"

    tab_before = open_updates_tab_until(
        page,
        backend_origin,
        agent_id,
        "the workspace's own version",
        _TAB_READ_TIMEOUT_SECONDS,
        _is_read_of_the_workspace,
    )
    press_update_to_specific_version(page, UPDATE_TARGET_TAG)
    outcome = wait_for_update_outcome(
        lambda: read_update_state_through_app(page, backend_origin, agent_id), _UPDATE_TIMEOUT_SECONDS
    )
    tab_after = open_updates_tab_until(
        page, backend_origin, agent_id, "what the update came to", _TAB_READ_TIMEOUT_SECONDS, _is_read_of_the_workspace
    )
    marker = exec_in_workspace_container(
        container_names[0],
        f"cat {_WORKSPACE_CHECKOUT_PATH}/{UPDATE_TARGET_MARKER_PATH}",
        timeout=_DOCKER_EXEC_TIMEOUT_SECONDS,
    )
    return _TabDrivenUpdate(
        tab_before=tab_before,
        outcome=outcome,
        tab_after=tab_after,
        marker_text=marker.stdout if marker.returncode == 0 else None,
    )


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1500, func_only=False)
def test_a_local_workspace_updates_to_the_version_named_on_its_updates_tab(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    release_e2e_run: None,
) -> None:
    api_key = _anthropic_api_key_or_skip()
    root_name = f"minds-ci-e2e{get_short_random_string()}"
    default_workspace_template_path, host_config_root = prepare_electron_workspace_inputs(
        tmp_path, monkeypatch, root_name
    )
    container_name_prefix = mngr_prefix_for(root_name)
    updates: list[_TabDrivenUpdate] = []

    try:
        create_workspace_via_electron(
            default_workspace_template_path,
            f"update-{get_short_random_string()}",
            find_free_port(),
            host_config_dir=host_config_root,
            on_workspace_ready=lambda workspace: updates.append(
                _update_local_workspace_from_its_tab(workspace, container_name_prefix)
            ),
            first_run_provider_choice=SignInOnFirstRunProviderPage(api_key=api_key),
        )
    finally:
        remove_containers_named_with_prefix(container_name_prefix)

    update = updates[0]
    assert update.outcome.verdict == UPDATED_VERDICT, update.outcome
    assert update.outcome.installed_version == UPDATE_TARGET_TAG
    assert update.marker_text == UPDATE_TARGET_MARKER_TEXT
    # A workspace on the user's own computer has no machine of Imbue's under it to say anything of.
    assert update.tab_before.machine_version_line is None
    assert update.tab_after.machine_version_line is None


def _read_update_state_of_the_framed_workspace(page: Page) -> Mapping[str, Any] | None:
    """The update state of the workspace the web client's page is showing; None while the page frames none."""
    # Playwright learns of a frame only while one of its own calls is running, so the page is given a moment
    # before its frames are read: a read that found none would otherwise never see one arrive.
    page.wait_for_timeout(_FRAME_EVENTS_PAUSE_MS)
    workspace_frame = find_web_workspace_frame(page)
    return None if workspace_frame is None else read_update_state_through_frame(workspace_frame)


@pytest.mark.minds_snapshot_resume
@pytest.mark.timeout(1500, func_only=False)
def test_a_workspace_created_from_the_web_updates_from_its_updates_tab(web_workspace: WebWorkspace) -> None:
    page = web_workspace.page
    web_url = str(web_workspace.session.web_url)
    agent_id = str(web_workspace.agent_id)

    tab_before = open_updates_tab_until(
        page,
        web_url,
        agent_id,
        "the workspace's version and its machine's",
        _TAB_READ_TIMEOUT_SECONDS,
        lambda reading: _is_read_of_the_workspace(reading) and reading.machine_version_line is not None,
    )
    press_update_to_specific_version(page, UPDATE_TARGET_TAG)
    page.goto(f"{web_url}/workspace/{agent_id}", wait_until="domcontentloaded")
    outcome = wait_for_update_outcome(
        lambda: _read_update_state_of_the_framed_workspace(page), _UPDATE_TIMEOUT_SECONDS
    )

    assert tab_before.machine_version_line is not None
    assert outcome.verdict == UPDATED_VERDICT, outcome
    assert outcome.installed_version == UPDATE_TARGET_TAG


# The run record a workspace keeps of its update, which says the verdict with no client to ask through.
_RUN_RECORD_PATH: Final[str] = "data/.state/update-apply/run.json"
# `mngr exec` prints the record inside a JSON string, so its quotes arrive escaped.
_RECORDED_VERDICT_PATTERN: Final[re.Pattern[str]] = re.compile(r'verdict\\?": \\?"([A-Z_]+)')
_MNGR_EXEC_TIMEOUT_SECONDS: Final[int] = 120
_RUN_RECORD_POLL_SECONDS: Final[float] = 20.0
_SCHEDULE_SHOWN_TIMEOUT_SECONDS: Final[float] = 60.0
_CHOOSER_TIMEOUT_SECONDS: Final[float] = 120.0
# The window the app's sign-in asks a workspace for, found by the query of the address the app opens it at.
_SIGN_IN_WINDOW_IFRAME_SELECTOR: Final[str] = f'iframe[src*="{urlsplit(SIGN_IN_CHAT_PATH).query}"]'
_AUTO_UPDATE_OFFER_ACCEPT: Final[str] = "#ws-auto-update-pitch-accept"
_OFFER_WINDOW_START: Final[str] = "#update-window-start-pitch"
_OFFER_WINDOW_END: Final[str] = "#update-window-end-pitch"
_CUSTOM_WINDOW_CHOICE: Final[str] = '[data-auto-update-choice="custom_window"] input[type=radio]'
_WORKSPACE_WINDOW_START: Final[str] = "#update-window-start-workspace"
_WORKSPACE_WINDOW_END: Final[str] = "#update-window-end-workspace"
_UPDATE_WINDOW_HOURS: Final[int] = 3
_SELECT_TIMEOUT_MS: Final[float] = 15_000.0
_BETWEEN_SELECTS_MS: Final[float] = 800.0
_WINDOW_WRITE_SETTLE_MS: Final[float] = 5_000.0


def _prepare_the_app_for_the_runs_pool(monkeypatch: pytest.MonkeyPatch, pool: ReleaseE2EPool) -> None:
    """Have the app ask the pool for a slice at the run's own commit, and drive the machine it gets.

    The app names the ref its create builds from as the one it wants a slice stamped with, and takes that ref
    from this variable. Set before the app is launched, whose launch leaves a value it finds.
    """
    monkeypatch.setenv(WORKSPACE_BRANCH_ENV_VAR, str(pool.ref))
    require_the_checkouts_doorway_machine_package()


def _create_from_the_runs_pool(
    browser: Browser,
    page: Page,
    runtime: DesktopE2ERuntime,
    template_path: Path,
    account: SyncE2EAccount,
    pool: ReleaseE2EPool,
    choice: FirstRunProviderChoice,
) -> str:
    """Create an Imbue Cloud workspace through the app's create form; return its agent id."""
    wait_for_account_imbue_cloud_provider(runtime, account.user_id)
    workspace = drive_create_flow(
        browser,
        page,
        template_path,
        f"update-{get_short_random_string()}",
        launch_mode="IMBUE_CLOUD",
        region=str(pool.region),
        first_run_provider_choice=choice,
        account_id=account.user_id,
    )
    return workspace_coordinate_from_subdomain(workspace.url)


def _is_frame_inside(frame: Frame, ancestor: Frame) -> bool:
    current: Frame | None = frame
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent_frame
    return False


def _provider_chooser_frame_of_the_sign_in_window(page: Page) -> Frame | None:
    """The frame holding the provider chooser in the window the app's sign-in opened, or None while there is none.

    The workspace opens that window a few seconds after it is entered, at the address the app asked for,
    over whatever chat was open before. A signed-out chat under it shows the same chooser
    and takes clicks until it is covered, so the chooser is taken from the window that was asked for.
    """
    page.wait_for_timeout(_FRAME_EVENTS_PAUSE_MS)
    try:
        for frame in page.frames:
            window_element = frame.query_selector(_SIGN_IN_WINDOW_IFRAME_SELECTOR)
            window_frame = None if window_element is None else window_element.content_frame()
            if window_frame is None:
                continue
            for candidate in page.frames:
                if _is_frame_inside(candidate, window_frame) and candidate.query_selector(
                    PROVIDER_CHOOSER_ANTHROPIC_LANE_SELECTOR
                ):
                    return candidate
    except PlaywrightError as e:
        # A frame that is navigating has no document to look in; the next look finds it.
        logger.debug("The sign-in window could not be looked for this time: {}", e)
    return None


def _connect_the_ai_account_the_tab_asks_for(page: Page, api_key: SecretStr) -> None:
    """Press the tab's "Sign in", and sign in through the provider chooser the workspace then opens."""
    page.click(SIGN_IN_BUTTON_SELECTOR)
    chooser_frame, _, _ = poll_for_value(
        lambda: _provider_chooser_frame_of_the_sign_in_window(page),
        timeout=_CHOOSER_TIMEOUT_SECONDS,
        poll_interval=1.0,
    )
    assert chooser_frame is not None, (
        f"The tab's Sign in opened no window at {_SIGN_IN_WINDOW_IFRAME_SELECTOR} showing the provider chooser; "
        f"the page frames {[frame.url for frame in page.frames]}"
    )
    sign_in_from_provider_chooser_list(chooser_frame, api_key, label="update sign-in")


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1500, func_only=False)
def test_an_imbue_cloud_workspace_updates_from_the_desktop_once_its_ai_account_is_connected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    release_e2e_pool: ReleaseE2EPool,
) -> None:
    api_key = _anthropic_api_key_or_skip()
    _prepare_the_app_for_the_runs_pool(monkeypatch, release_e2e_pool)
    runtime = prepare_desktop_e2e_runtime(tmp_path, monkeypatch, sync_e2e_env)
    template_path = clone_template_at_commit(runtime.template_path, str(release_e2e_pool.ref), tmp_path)

    try:
        with electron_app_session(template_path, find_free_port(), runtime.host_config_root) as (browser, page):
            origin = sign_in_desktop_headless(runtime, page, sync_e2e_account)
            agent_id = _create_from_the_runs_pool(
                browser,
                page,
                runtime,
                template_path,
                sync_e2e_account,
                release_e2e_pool,
                LeaveFirstRunProviderPageSignedOut(),
            )
            tab_before = open_updates_tab_until(
                page,
                origin,
                agent_id,
                "the workspace's version and its machine's",
                _TAB_READ_TIMEOUT_SECONDS,
                lambda reading: _is_read_of_the_workspace(reading) and reading.machine_version_line is not None,
            )

            # An update is an agent's work, so a workspace with no AI account answers a schedule with a sign-in.
            press_schedule_specific_version(page, UPDATE_TARGET_TAG)
            tab_with_no_account = wait_for_updates_tab(
                page,
                "a sign-in asked of the owner",
                _SCHEDULE_SHOWN_TIMEOUT_SECONDS,
                lambda reading: reading.situation == "needs-sign-in",
            )
            state_with_no_account = read_update_state_through_app(page, origin, agent_id)
            _connect_the_ai_account_the_tab_asks_for(page, api_key)

            open_updates_tab_until(
                page,
                origin,
                agent_id,
                "an account to update with",
                _TAB_READ_TIMEOUT_SECONDS,
                lambda reading: _is_read_of_the_workspace(reading) and reading.situation != "needs-sign-in",
            )
            press_update_to_specific_version(page, UPDATE_TARGET_TAG)
            outcome = wait_for_update_outcome(
                lambda: read_update_state_through_app(page, origin, agent_id), _UPDATE_TIMEOUT_SECONDS
            )
            tab_after = open_updates_tab_until(
                page,
                origin,
                agent_id,
                "the machine's version after the update",
                _TAB_READ_TIMEOUT_SECONDS,
                lambda reading: _is_read_of_the_workspace(reading) and reading.machine_version_line is not None,
            )
    finally:
        release_account_pool_hosts_best_effort(runtime, sync_e2e_account)

    assert "Sign in" in tab_with_no_account.action_labels
    assert state_with_no_account is not None
    assert state_with_no_account.get("run") is None
    assert outcome.verdict == UPDATED_VERDICT, outcome
    assert outcome.installed_version == UPDATE_TARGET_TAG
    # The release names the doorway its machine already runs, so the update asks its machine and installs nothing.
    assert tab_after.machine_version_line == tab_before.machine_version_line


def _open_the_update_window_now(page: Page) -> None:
    """Give the workspace an update window that holds the present hour, so a schedule starts at once.

    A fresh install is still offered automatic updates on the tab, and the offer carries the window; one that
    has answered the offer picks a window of the workspace's own. The two selects are set one after the other
    with a pause: each sends the other's value as last drawn.
    """
    hour = int(page.evaluate("() => new Date().getHours()"))
    start_hour, end_hour = str(hour), str((hour + _UPDATE_WINDOW_HOURS) % 24)
    if page.locator(_AUTO_UPDATE_OFFER_ACCEPT).count() > 0:
        start_select, end_select = _OFFER_WINDOW_START, _OFFER_WINDOW_END
    else:
        page.locator(_CUSTOM_WINDOW_CHOICE).check()
        start_select, end_select = _WORKSPACE_WINDOW_START, _WORKSPACE_WINDOW_END
    page.wait_for_selector(start_select, state="visible", timeout=_SELECT_TIMEOUT_MS)
    page.select_option(start_select, start_hour)
    page.wait_for_timeout(_BETWEEN_SELECTS_MS)
    page.select_option(end_select, end_hour)
    page.wait_for_timeout(_BETWEEN_SELECTS_MS)
    if page.locator(_AUTO_UPDATE_OFFER_ACCEPT).count() > 0:
        page.click(_AUTO_UPDATE_OFFER_ACCEPT)
    page.wait_for_timeout(_WINDOW_WRITE_SETTLE_MS)


def _recorded_verdict(runtime: DesktopE2ERuntime, agent_id: str) -> str | None:
    """The verdict in the workspace's own run record, read with the app's mngr and no app; None while there is none."""
    finished = run_mngr_for_profile(
        [
            "exec",
            agent_id,
            f"cat {_RUN_RECORD_PATH}",
            "--cwd",
            _WORKSPACE_CHECKOUT_PATH,
            "--no-start",
            "--timeout",
            str(_MNGR_EXEC_TIMEOUT_SECONDS),
            "--format",
            "json",
        ],
        mngr_host_dir=mngr_host_dir_for(runtime.root_name),
        mngr_prefix=runtime.mngr_prefix,
        cwd=runtime.host_config_root,
        timeout=_MNGR_EXEC_TIMEOUT_SECONDS + 60,
    )
    match = _RECORDED_VERDICT_PATTERN.search(finished.stdout)
    return None if match is None else match.group(1)


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1700, func_only=False)
def test_an_update_scheduled_from_the_desktop_runs_with_the_app_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    release_e2e_pool: ReleaseE2EPool,
) -> None:
    api_key = _anthropic_api_key_or_skip()
    _prepare_the_app_for_the_runs_pool(monkeypatch, release_e2e_pool)
    runtime = prepare_desktop_e2e_runtime(tmp_path, monkeypatch, sync_e2e_env)
    template_path = clone_template_at_commit(runtime.template_path, str(release_e2e_pool.ref), tmp_path)

    try:
        with electron_app_session(template_path, find_free_port(), runtime.host_config_root) as (browser, page):
            origin = sign_in_desktop_headless(runtime, page, sync_e2e_account)
            agent_id = _create_from_the_runs_pool(
                browser,
                page,
                runtime,
                template_path,
                sync_e2e_account,
                release_e2e_pool,
                SignInOnFirstRunProviderPage(api_key=api_key),
            )
            open_updates_tab_until(
                page,
                origin,
                agent_id,
                "the workspace's own version",
                _TAB_READ_TIMEOUT_SECONDS,
                _is_read_of_the_workspace,
            )
            _open_the_update_window_now(page)
            press_schedule_specific_version(page, UPDATE_TARGET_TAG)
            wait_for_updates_tab(
                page,
                "the schedule it was given",
                _SCHEDULE_SHOWN_TIMEOUT_SECONDS,
                lambda reading: reading.situation == "scheduled",
            )

        # The app is closed from here on: the workspace's own dispatcher starts the run inside its window.
        verdict, _, _ = poll_for_value(
            lambda: _recorded_verdict(runtime, agent_id),
            timeout=_UPDATE_TIMEOUT_SECONDS,
            poll_interval=_RUN_RECORD_POLL_SECONDS,
        )

        with electron_app_session(template_path, find_free_port(), runtime.host_config_root) as (_, page):
            origin = backend_origin_from_page(page)
            outcome = wait_for_update_outcome(
                lambda: read_update_state_through_app(page, origin, agent_id), _TAB_READ_TIMEOUT_SECONDS
            )
    finally:
        release_account_pool_hosts_best_effort(runtime, sync_e2e_account)

    assert outcome.verdict == UPDATED_VERDICT, outcome
    assert verdict == UPDATED_VERDICT
    assert outcome.installed_version == UPDATE_TARGET_TAG
