"""Release test for mngr schedule add, list, run, and remove with Modal deployment.

This test requires Modal credentials and network access.

End-to-end flow:
1. Deploy a trigger that runs a headless echo command
2. List triggers while the trigger is deployed
3. Run the trigger via schedule run
4. Verify the echo output is returned (proves end-to-end execution)
5. Remove the trigger via schedule remove
6. Verify the trigger is gone from the list
7. Verify the deploy logged each phase's time, left the project untouched, and step 2 listed the trigger's record
"""

import json
import re
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr_schedule.implementations.modal.deploy import get_modal_app_name
from imbue.mngr_schedule.testing import CHECKOUT_MNGR_COMMAND
from imbue.mngr_schedule.testing import REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS
from imbue.mngr_schedule.testing import TEST_TRIGGER_SCHEDULE_CRON
from imbue.mngr_schedule.testing import build_disable_plugin_args
from imbue.mngr_schedule.testing import build_subprocess_env
from imbue.mngr_schedule.testing import deploy_test_trigger
from imbue.mngr_schedule.testing import find_project_changes
from imbue.mngr_schedule.testing import remove_test_trigger
from imbue.mngr_schedule.testing import run_command

# Only the schedule and modal plugins are needed for this test.
# All other plugins are disabled to avoid needing their credentials
# (e.g. ANTHROPIC_API_KEY for the claude plugin).
_ENABLED_PLUGINS = frozenset({"schedule", "modal"})

# Covers every command's budget, so a stuck command reports before pytest-timeout fires.
_ADD_TIMEOUT_SECONDS: Final[int] = 600
_LIST_TIMEOUT_SECONDS: Final[int] = 60
_RUN_TIMEOUT_SECONDS: Final[int] = 120
_CLEANUP_RESERVE_SECONDS: Final[int] = 2 * REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS
_TEST_TIMEOUT_SECONDS: Final[int] = (
    _ADD_TIMEOUT_SECONDS
    + 2 * _LIST_TIMEOUT_SECONDS
    + _RUN_TIMEOUT_SECONDS
    + REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS
    + _CLEANUP_RESERVE_SECONDS
)


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(_TEST_TIMEOUT_SECONDS)
def test_schedule_run_and_remove_modal_trigger(scheduled_project_dir: Path) -> None:
    """Exercise the full Modal schedule lifecycle: add, list, run, verify, remove.

    The load-bearing assertions distinguish real behavior from a no-op:
    `schedule run` must echo "hello-from-schedule-run" back through stdout,
    which only happens if the headless command actually executed inside the
    Modal container (not merely that the CLI exited 0); after `remove` the
    trigger must disappear from `schedule list`; `add` must log every deploy
    phase's time; and `schedule list` before the remove must show the
    trigger's creation record with its fields.
    """
    trigger_name = "test-schedule-run"
    app_name = get_modal_app_name(trigger_name)
    env = build_subprocess_env()
    disable_args = build_disable_plugin_args(_ENABLED_PLUGINS)

    try:
        # Step 1: Deploy a trigger that runs mngr create with a headless agent type.
        # mngr create detects headless agent types (StreamingHeadlessAgentMixin)
        # and streams their output when --foreground is set.  The -S flag
        # configures the headless_command agent type's command at runtime.
        add_result = deploy_test_trigger(
            trigger_name,
            env,
            _ENABLED_PLUGINS,
            command="create",
            args="--type headless_command --foreground"
            " -S agent_types.headless_command.command='echo hello-from-schedule-run'",
            project_dir=scheduled_project_dir,
            timeout=_ADD_TIMEOUT_SECONDS,
        )
        assert add_result.returncode == 0, (
            f"schedule add failed with exit code {add_result.returncode}\n"
            f"stdout: {add_result.stdout}\nstderr: {add_result.stderr}"
        )

        # Step 2: List triggers while the trigger is deployed
        list_result = run_command(
            [*CHECKOUT_MNGR_COMMAND, "schedule", "list", "--provider", "modal", "--format=json", *disable_args],
            env=env,
            timeout_seconds=_LIST_TIMEOUT_SECONDS,
            cwd=None,
        )

        # Step 3: Run the trigger immediately via schedule run
        run_result = run_command(
            [*CHECKOUT_MNGR_COMMAND, "schedule", "run", trigger_name, "--provider", "modal", *disable_args],
            env=env,
            timeout_seconds=_RUN_TIMEOUT_SECONDS,
            cwd=None,
        )
        assert run_result.returncode == 0, (
            f"schedule run failed\nstdout: {run_result.stdout}\nstderr: {run_result.stderr}"
        )

        # Step 4: Verify the echo output proves the command ran end-to-end.
        # mngr create with a headless agent type streams its stdout synchronously.
        # run_scheduled_trigger() returns it via fn.remote(), and schedule run
        # prints it to stdout.
        assert "hello-from-schedule-run" in run_result.stdout, (
            f"Expected 'hello-from-schedule-run' in output (proves the "
            f"headless command executed inside the container).\n"
            f"stdout: {run_result.stdout}\nstderr: {run_result.stderr}"
        )

        # Step 5: Remove the trigger
        remove_result = run_command(
            [
                *CHECKOUT_MNGR_COMMAND,
                "schedule",
                "remove",
                trigger_name,
                "--provider",
                "modal",
                "--force",
                *disable_args,
            ],
            env=env,
            timeout_seconds=REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS,
            cwd=None,
        )
        assert remove_result.returncode == 0, (
            f"schedule remove failed\nstdout: {remove_result.stdout}\nstderr: {remove_result.stderr}"
        )

        # Step 6: Verify the trigger is gone from schedule list
        list_after_result = run_command(
            [*CHECKOUT_MNGR_COMMAND, "schedule", "list", "--provider", "modal", "--format=json", *disable_args],
            env=env,
            timeout_seconds=_LIST_TIMEOUT_SECONDS,
            cwd=None,
        )
        assert list_after_result.returncode == 0, (
            f"schedule list after remove failed\nstdout: {list_after_result.stdout}\nstderr: {list_after_result.stderr}"
        )
        list_after_data = json.loads(list_after_result.stdout)
        remaining_names = [s["trigger"]["name"] for s in list_after_data.get("schedules", [])]
        assert trigger_name not in remaining_names, (
            f"Trigger '{trigger_name}' still appears in schedule list after removal: {remaining_names}"
        )

        # Step 7: Verify the deploy log and the step 2 record, last so neither can hide a run or remove failure
        assert app_name in add_result.stdout or app_name in add_result.stderr, (
            f"Expected app name '{app_name}' in output\nstdout: {add_result.stdout}\nstderr: {add_result.stderr}"
        )
        phase_timing_patterns = (
            r"Packaged target repo in \d+\.\ds",
            r"Ensured Modal environment '\S+' exists in \d+\.\ds",
            r"Staged deploy files in \d+\.\ds",
            r"Prepared mngr build context in \d+\.\ds",
            r"Finished `modal deploy` in \d+\.\ds",
            rf"Schedule '{trigger_name}' deployed to Modal app '{app_name}' in \d+\.\ds",
        )
        missing_patterns = [
            pattern for pattern in phase_timing_patterns if re.search(pattern, add_result.stderr) is None
        ]
        assert missing_patterns == [], f"Phase timing lines missing: {missing_patterns}\nstderr: {add_result.stderr}"
        assert find_project_changes(scheduled_project_dir) == []

        assert list_result.returncode == 0, (
            f"schedule list failed\nstdout: {list_result.stdout}\nstderr: {list_result.stderr}"
        )
        schedules = json.loads(list_result.stdout).get("schedules", [])
        matching = [s for s in schedules if s["trigger"]["name"] == trigger_name]
        assert len(matching) == 1, (
            f"Expected 1 schedule named '{trigger_name}', found {len(matching)} in {schedules}\n"
            f"add stdout: {add_result.stdout[:500]}\n"
            f"add stderr: {add_result.stderr[:500]}\n"
            f"list stdout: {list_result.stdout[:500]}\n"
            f"list stderr: {list_result.stderr[:500]}\n"
            f"MNGR_PREFIX: {env.get('MNGR_PREFIX', 'NOT SET')}"
        )
        record = matching[0]
        assert record["trigger"]["command"] == "CREATE"
        assert record["trigger"]["schedule_cron"] == TEST_TRIGGER_SCHEDULE_CRON
        assert record["trigger"]["provider"] == "modal"
        assert record["app_name"] == app_name
        assert record["hostname"] != ""
        assert record["working_directory"] != ""
        assert record["full_commandline"] != ""

    finally:
        # Best-effort cleanup in case a step failed before remove
        remove_test_trigger(trigger_name, env, _ENABLED_PLUGINS)
