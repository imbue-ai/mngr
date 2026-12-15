"""Integration tests for the schedule CLI command."""

import os
from pathlib import Path
from typing import Final

import click
import pluggy
import pytest
from click.testing import CliRunner

import imbue.mngr_schedule.cli.remove as remove_module
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.utils.testing import ORIGIN_URL_CREDENTIAL
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_schedule.cli.commands import schedule
from imbue.mngr_schedule.data_types import ScheduleTriggerDefinition
from imbue.mngr_schedule.data_types import ScheduledMngrCommand
from imbue.mngr_schedule.implementations.local.deploy import deploy_local_schedule

# Arbitrary, and unlike any status a real uv, shell, or CLI error path returns.
_STUB_UV_EXIT_CODE: Final[int] = 91


def test_schedule_defaults_to_add_subcommand(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that 'mngr schedule' without a subcommand defaults to 'add'."""
    result = cli_runner.invoke(
        schedule,
        [],
        obj=plugin_manager,
    )
    # Should fail for missing --schedule (from add), not "No such command"
    assert result.exit_code != 0
    assert "--schedule is required" in result.output


def test_schedule_add_defaults_command_to_create(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule add defaults --command to 'create' when not specified."""
    result = cli_runner.invoke(
        schedule,
        ["add"],
        obj=plugin_manager,
    )
    # Should fail for missing --schedule, not missing --command
    assert result.exit_code != 0
    assert "--schedule is required" in result.output


def test_schedule_add_requires_schedule(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule add requires --schedule."""
    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "--schedule is required" in result.output


def test_schedule_add_requires_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule add requires --provider."""
    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "--provider is required" in result.output


def test_schedule_add_rejects_unsupported_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule add rejects providers that are not local or modal."""
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "ssh",
        ],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "not supported for schedules" in result.output


def test_schedule_add_rejects_timezone_for_local_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that --timezone is rejected for the local provider (modal-only option)."""
    _prepend_failing_crontab_to_path(tmp_path / "stub-bin", monkeypatch)
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--args",
            "--reuse",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "local",
            "--timezone",
            "America/Los_Angeles",
        ],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "only supported for the modal provider" in result.output


def test_schedule_add_rejects_auto_merge_for_local_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_git_command(temp_git_repo_cwd, "remote", "add", "origin", "git@github.com:someone/proj.git")
    _prepend_failing_crontab_to_path(tmp_path / "stub-bin", monkeypatch)

    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--args",
            "--reuse",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "local",
            "--auto-merge",
        ],
        obj=plugin_manager,
    )

    assert result.exit_code == 2
    assert "--auto-merge is only supported for the modal provider" in result.output


def test_schedule_update_raises_not_implemented(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule update raises NotImplementedError with shared options."""
    result = cli_runner.invoke(
        schedule,
        [
            "update",
            "--name",
            "my-trigger",
            "--disabled",
        ],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert result.exception is not None
    assert isinstance(result.exception, NotImplementedError)
    assert "schedule update is not implemented yet" in str(result.exception)


def test_schedule_add_accepts_positional_name(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule add accepts name as a positional argument (no UsageError about name)."""
    result = cli_runner.invoke(
        schedule,
        ["add", "my-trigger", "--command", "create"],
        obj=plugin_manager,
    )
    # Should fail due to missing --schedule, not because of positional name
    assert result.exit_code != 0
    assert "Cannot specify both" not in result.output


def test_schedule_update_accepts_positional_name(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that schedule update accepts name as a positional argument (no UsageError)."""
    result = cli_runner.invoke(
        schedule,
        ["update", "my-trigger", "--disabled"],
        obj=plugin_manager,
    )
    assert not isinstance(result.exception, (click.UsageError, SystemExit))


def test_schedule_add_rejects_both_positional_and_option_name(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that specifying both positional name and --name is an error."""
    result = cli_runner.invoke(
        schedule,
        ["add", "pos-name", "--name", "opt-name"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Cannot specify both" in result.output


def test_schedule_add_and_update_share_options(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that add and update accept the same trigger options."""
    shared_args = [
        "--name",
        "test-trigger",
        "--command",
        "create",
        "--schedule",
        "0 3 * * *",
        "--provider",
        "modal",
        "--verify",
        "none",
    ]

    # add will fail trying to load the modal provider in the test env
    # but it should not be a UsageError or click error
    add_result = cli_runner.invoke(
        schedule,
        ["add", *shared_args],
        obj=plugin_manager,
    )
    # Should fail with ScheduleDeployError (wrapped as ClickException), not a UsageError
    assert add_result.exit_code != 0
    assert not isinstance(add_result.exception, click.UsageError)

    update_result = cli_runner.invoke(
        schedule,
        ["update", *shared_args],
        obj=plugin_manager,
    )
    assert isinstance(update_result.exception, NotImplementedError)


def test_schedule_add_accepts_verify_none(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --verify none is accepted."""
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "modal",
            "--verify",
            "none",
        ],
        obj=plugin_manager,
    )
    # Should fail at deploy (no git repo), NOT at verify option parsing
    assert result.exit_code != 0
    assert not isinstance(result.exception, click.UsageError)


def test_schedule_add_accepts_verify_full(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --verify full is accepted."""
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "modal",
            "--verify",
            "full",
        ],
        obj=plugin_manager,
    )
    # Should fail at deploy (no git repo), NOT at verify option parsing
    assert result.exit_code != 0
    assert not isinstance(result.exception, click.UsageError)


def test_schedule_add_rejects_invalid_verify_value(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --verify with an invalid value is rejected by click."""
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "modal",
            "--verify",
            "invalid",
        ],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Invalid value" in result.output


def test_schedule_add_snapshot_raises_not_implemented(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --snapshot raises NotImplementedError."""
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "modal",
            "--snapshot",
            "snap-123",
        ],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, NotImplementedError)
    assert "--snapshot is not yet implemented" in str(result.exception)


def test_schedule_add_with_default_flags_from_a_detached_head_reaches_the_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
) -> None:
    run_git_command(temp_git_repo_cwd, "checkout", "-q", "--detach")

    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *", "--provider", "modal"],
        obj=plugin_manager,
    )

    assert result.exit_code != 0
    assert "Failed to load provider 'modal'" in result.output


def test_schedule_add_auto_merge_without_a_github_origin_fails_before_loading_the_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
) -> None:
    origin_url = f"https://oauth2:{ORIGIN_URL_CREDENTIAL}@gitlab.com/someone/proj.git"
    run_git_command(temp_git_repo_cwd, "remote", "add", "origin", origin_url)

    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *", "--provider", "modal", "--auto-merge"],
        obj=plugin_manager,
    )

    assert result.exit_code != 0
    assert "but origin is https://gitlab.com/someone/proj.git." in result.output
    assert ORIGIN_URL_CREDENTIAL not in result.output
    assert "Failed to load provider" not in result.output


def test_schedule_add_auto_merge_without_an_origin_fails_before_loading_the_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
) -> None:
    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *", "--provider", "modal", "--auto-merge"],
        obj=plugin_manager,
    )

    assert result.exit_code != 0
    assert "but the project has no origin remote." in result.output
    assert "Failed to load provider" not in result.output


def test_schedule_add_auto_merge_with_a_github_origin_on_a_branch_reaches_the_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
) -> None:
    run_git_command(temp_git_repo_cwd, "remote", "add", "origin", "git@github.com:someone/proj.git")

    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *", "--provider", "modal", "--auto-merge"],
        obj=plugin_manager,
    )

    assert result.exit_code != 0
    assert "Failed to load provider 'modal'" in result.output


def test_schedule_add_auto_merge_from_a_detached_head_fails_before_loading_the_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_git_repo_cwd: Path,
) -> None:
    run_git_command(temp_git_repo_cwd, "remote", "add", "origin", "git@github.com:someone/proj.git")
    run_git_command(temp_git_repo_cwd, "checkout", "-q", "--detach")

    result = cli_runner.invoke(
        schedule,
        ["add", "--command", "create", "--schedule", "0 2 * * *", "--provider", "modal", "--auto-merge"],
        obj=plugin_manager,
    )

    assert result.exit_code != 0
    assert "--auto-merge requires a git branch" in result.output
    assert "Failed to load provider" not in result.output


def test_schedule_add_auto_merge_branch_without_auto_merge_is_a_usage_error(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    result = cli_runner.invoke(
        schedule,
        [
            "add",
            "--command",
            "create",
            "--schedule",
            "0 2 * * *",
            "--provider",
            "modal",
            "--auto-merge-branch",
            "main",
        ],
        obj=plugin_manager,
    )

    assert result.exit_code == 2
    assert "--auto-merge-branch only applies with --auto-merge." in result.output


def _prepend_stub_uv_to_path(stub_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow the real ``uv`` with a stub that exits immediately.

    Running a deployed trigger for real creates an agent, which is unbounded
    work that outlives the test that started it. Deployment snapshots the
    ambient PATH into run.sh, so a stub found first on PATH at deploy time is
    what the script later runs: call this before deploying the trigger under
    test. The rest of PATH stays reachable so the script's shebang still
    resolves ``bash``.
    """
    stub_dir.mkdir()
    stub_uv = stub_dir / "uv"
    stub_uv.write_text(f"#!/bin/sh\nexit {_STUB_UV_EXIT_CODE}\n")
    stub_uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")


def _prepend_failing_crontab_to_path(stub_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow the real ``crontab`` with a stub that fails, so a local deploy installs no cron entry."""
    stub_dir.mkdir()
    stub_crontab = stub_dir / "crontab"
    stub_crontab.write_text("#!/bin/sh\nexit 1\n")
    stub_crontab.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")


def _deploy_local_trigger(
    mngr_ctx: MngrContext,
    name: str,
) -> None:
    """Deploy a local trigger for testing."""
    trigger = ScheduleTriggerDefinition(
        name=name,
        command=ScheduledMngrCommand.CREATE,
        args="--message hello",
        schedule_cron="0 2 * * *",
        provider="local",
    )
    deploy_local_schedule(
        trigger,
        mngr_ctx,
        crontab_reader=lambda: "",
        crontab_writer=lambda _: None,
        git_hash_resolver=lambda: "fakehash",
    )


def test_schedule_remove_requires_names(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Running remove without any trigger names should show a usage error."""
    result = cli_runner.invoke(
        schedule,
        ["remove", "--provider", "local", "--force"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Missing argument" in result.output


def test_schedule_remove_requires_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Running remove without --provider should show an error."""
    result = cli_runner.invoke(
        schedule,
        ["remove", "some-trigger", "--force"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Missing option" in result.output or "required" in result.output.lower()


def test_schedule_remove_local_missing_trigger_with_force(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Removing a nonexistent trigger with --force should succeed (idempotent)."""
    result = cli_runner.invoke(
        schedule,
        ["remove", "nonexistent-trigger", "--provider", "local", "--force"],
        obj=plugin_manager,
    )
    # Should succeed (no triggers found means nothing to remove)
    assert result.exit_code == 0


def test_schedule_remove_local_prompts_without_force(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Without --force, remove should prompt and abort on 'n' input."""
    _deploy_local_trigger(temp_mngr_ctx, "test-prompt-trigger")

    result = cli_runner.invoke(
        schedule,
        ["remove", "test-prompt-trigger", "--provider", "local"],
        obj=plugin_manager,
        input="n\n",
    )
    # User declined: function returns normally, CliRunner reports exit_code=0.
    # The trigger was NOT removed because the user declined.
    assert "Are you sure" in result.output
    assert "Removed schedule" not in result.output


def test_schedule_remove_local_force_skips_prompt_and_dispatches(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """With --force and a deployed trigger, remove should skip the prompt
    and reach the provider dispatch branch.

    Mirror of `test_schedule_remove_local_prompts_without_force`. Covers
    the CLI wiring of the found-trigger `--force` path only: the crontab
    text manipulation is covered by the unit tests in `cli/remove_test.py`
    and the full add+remove lifecycle against the real `crontab` binary is
    covered by the release test in `test_schedule_local_lifecycle.py`.
    """
    _deploy_local_trigger(temp_mngr_ctx, "test-force-trigger")

    result = cli_runner.invoke(
        schedule,
        ["remove", "test-force-trigger", "--provider", "local", "--force"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0, f"remove failed: {result.output}"
    assert "Are you sure" not in result.output
    assert "Removed schedule" in result.output


def test_schedule_remove_local_force_dispatches_to_provider_remove(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remove with --force dispatches to the provider's remove function
    with the resolved trigger name.

    Complements `test_schedule_remove_local_force_skips_prompt_and_dispatches`
    by asserting directly on the dispatch call rather than on its
    downstream side effects. The real `remove_local_schedule` is
    monkey-patched with a recorder so the claim is about the CLI wiring
    only: the real implementation is exercised by `cli/remove_test.py`
    unit tests and the `test_schedule_local_lifecycle.py` release test.
    """
    _deploy_local_trigger(temp_mngr_ctx, "dispatch-target")

    dispatched: list[str] = []

    def fake_remove(name: str, _mngr_ctx: MngrContext) -> None:
        dispatched.append(name)

    monkeypatch.setattr(remove_module, "remove_local_schedule", fake_remove)

    result = cli_runner.invoke(
        schedule,
        ["remove", "dispatch-target", "--provider", "local", "--force"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0, f"remove failed: {result.output}"
    assert dispatched == ["dispatch-target"]


def test_schedule_run_requires_name(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Running schedule run without a trigger name should show a usage error."""
    result = cli_runner.invoke(
        schedule,
        ["run", "--provider", "local"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Missing argument" in result.output


def test_schedule_run_requires_provider(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Running schedule run without --provider should show an error."""
    result = cli_runner.invoke(
        schedule,
        ["run", "some-trigger"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "Missing option" in result.output or "required" in result.output.lower()


def test_schedule_run_local_nonexistent_trigger(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Running a nonexistent local trigger should fail with a clear error."""
    result = cli_runner.invoke(
        schedule,
        ["run", "nonexistent-trigger", "--provider", "local"],
        obj=plugin_manager,
    )
    assert result.exit_code != 0
    assert "No local schedule record found" in result.output


def test_schedule_run_local_deployed_trigger(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running a deployed local trigger should execute run.sh and propagate its exit code."""
    _prepend_stub_uv_to_path(tmp_path / "stub-bin", monkeypatch)
    _deploy_local_trigger(temp_mngr_ctx, "test-run-trigger")

    result = cli_runner.invoke(
        schedule,
        ["run", "test-run-trigger", "--provider", "local"],
        obj=plugin_manager,
    )

    assert result.exit_code == _STUB_UV_EXIT_CODE, f"run failed: {result.output}"


def test_schedule_list_local_empty(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Listing schedules on local with no triggers should succeed with empty output."""
    result = cli_runner.invoke(
        schedule,
        ["list", "--provider", "local"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0


def test_schedule_list_local_with_trigger(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Listing schedules on local should show deployed triggers."""
    _deploy_local_trigger(temp_mngr_ctx, "test-list-trigger")

    result = cli_runner.invoke(
        schedule,
        ["list", "--provider", "local"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0
    assert "test-list-trigger" in result.output


def test_schedule_list_local_json(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Listing schedules with --format=json should produce JSON output."""
    _deploy_local_trigger(temp_mngr_ctx, "test-json-trigger")

    result = cli_runner.invoke(
        schedule,
        ["list", "--provider", "local", "--format=json"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0
    assert "test-json-trigger" in result.output


def test_schedule_list_local_jsonl(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Listing schedules with --format=jsonl should produce JSONL output."""
    _deploy_local_trigger(temp_mngr_ctx, "test-jsonl-trigger")

    result = cli_runner.invoke(
        schedule,
        ["list", "--provider", "local", "--format=jsonl"],
        obj=plugin_manager,
    )
    assert result.exit_code == 0
    assert "test-jsonl-trigger" in result.output
