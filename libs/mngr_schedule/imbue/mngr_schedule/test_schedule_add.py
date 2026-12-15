"""Release tests for mngr schedule add with Modal deployment.

These tests require Modal credentials and network access.
"""

from pathlib import Path
from typing import Final

import pytest

from imbue.mngr_schedule.implementations.modal.deploy import get_modal_app_name
from imbue.mngr_schedule.testing import CHECKOUT_MNGR_COMMAND
from imbue.mngr_schedule.testing import MODAL_APP_CLEANUP_RESERVE_SECONDS
from imbue.mngr_schedule.testing import build_subprocess_env
from imbue.mngr_schedule.testing import find_project_changes
from imbue.mngr_schedule.testing import run_schedule_add_and_stop_app

# Each test here deploys to Modal and stops the app afterwards, all
# inside one pytest-timeout budget. Every command's budget is what that cap
# leaves once the rest of the test is paid for, so a stuck command reports
# before pytest-timeout fires.
_TEST_TIMEOUT_SECONDS: Final[int] = 720
# Held back for the cleanup and the interpreter work around it: twice
# what the cleanup itself can spend.
_AFTER_DEPLOY_RESERVE_SECONDS: Final[int] = 2 * MODAL_APP_CLEANUP_RESERVE_SECONDS
_DEPLOY_TIMEOUT_SECONDS: Final[int] = _TEST_TIMEOUT_SECONDS - _AFTER_DEPLOY_RESERVE_SECONDS


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(_TEST_TIMEOUT_SECONDS)
def test_schedule_add_with_verification(scheduled_project_dir: Path) -> None:
    """Test that schedule add with quick verification deploys and verifies.

    This test verifies the full flow including post-deploy verification:
    1. CLI deploys the cron function to Modal
    2. Invokes the function once via modal run
    3. Waits for the agent to start
    4. Destroys the verification agent
    5. Cleanup: stop/delete the deployed app
    """
    trigger_name = "test-schedule-verify"
    app_name = get_modal_app_name(trigger_name)
    env = build_subprocess_env()

    with run_schedule_add_and_stop_app(
        [
            *CHECKOUT_MNGR_COMMAND,
            "schedule",
            "add",
            trigger_name,
            "--command",
            "create",
            "--args",
            "test-agent --type command --no-connect --no-ensure-clean -- echo hello-verify",
            "--schedule",
            "0 3 * * *",
            "--provider",
            "modal",
            "--verify",
            "quick",
            "--no-ensure-safe-commands",
        ],
        app_name=app_name,
        env=env,
        timeout_seconds=_DEPLOY_TIMEOUT_SECONDS,
        cwd=scheduled_project_dir,
    ) as result:
        assert result.returncode == 0, (
            f"schedule add with verify failed\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert app_name in result.stdout or app_name in result.stderr, (
            f"Expected app name '{app_name}' in output\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert find_project_changes(scheduled_project_dir) == []


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(_TEST_TIMEOUT_SECONDS)
def test_schedule_add_with_full_verification(scheduled_project_dir: Path) -> None:
    """Test that schedule add with full verification deploys and waits.

    Full-verify polls the agent's lifecycle state inside the cron runner's
    container until it reaches a terminal state (DONE/STOPPED). This is a
    different code path from quick-verify (which destroys the agent
    immediately): it exercises `_poll_until_done` and `mngr list` polling.

    The triggered agent finishes immediately, so the poll loop should exit on
    its first iteration.
    """
    trigger_name = "test-schedule-full-verify"
    app_name = get_modal_app_name(trigger_name)
    env = build_subprocess_env()

    with run_schedule_add_and_stop_app(
        [
            *CHECKOUT_MNGR_COMMAND,
            "schedule",
            "add",
            trigger_name,
            "--command",
            "create",
            "--args",
            "test-agent --type command --no-connect --no-ensure-clean -- echo hello-full-verify",
            "--schedule",
            "0 3 * * *",
            "--provider",
            "modal",
            "--verify",
            "full",
            "--no-ensure-safe-commands",
        ],
        app_name=app_name,
        env=env,
        timeout_seconds=_DEPLOY_TIMEOUT_SECONDS,
        cwd=scheduled_project_dir,
    ) as result:
        assert result.returncode == 0, (
            f"schedule add with full verify failed\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert app_name in result.stdout or app_name in result.stderr, (
            f"Expected app name '{app_name}' in output\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert find_project_changes(scheduled_project_dir) == []
