"""Unit tests for deploy.py and verification.py pure functions."""

import json
import os
import re
import subprocess
import tarfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pluggy
import pytest
from dotenv import dotenv_values
from inline_snapshot import snapshot
from loguru import logger

from imbue.mngr import hookimpl
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.providers.deploy_utils import MngrInstallMode
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import commit_file
from imbue.mngr.utils.testing import git_output
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_modal.instance import plan_dockerfile_layers
from imbue.mngr_modal.modal_cli import ModalAppListing
from imbue.mngr_schedule.data_types import ScheduleTriggerDefinition
from imbue.mngr_schedule.data_types import ScheduledMngrCommand
from imbue.mngr_schedule.errors import ScheduleDeployError
from imbue.mngr_schedule.implementations.modal.deploy import _build_full_commandline
from imbue.mngr_schedule.implementations.modal.deploy import _build_package_mode_dockerfile
from imbue.mngr_schedule.implementations.modal.deploy import _collect_deploy_files
from imbue.mngr_schedule.implementations.modal.deploy import _describe_directory_size
from imbue.mngr_schedule.implementations.modal.deploy import _ensure_staged_env_has_gh_token
from imbue.mngr_schedule.implementations.modal.deploy import _find_deployed_modal_app_id
from imbue.mngr_schedule.implementations.modal.deploy import _forward_output
from imbue.mngr_schedule.implementations.modal.deploy import _get_mngr_repo_root
from imbue.mngr_schedule.implementations.modal.deploy import _get_mngr_schedule_source_dir
from imbue.mngr_schedule.implementations.modal.deploy import _resolve_timezone_from_paths
from imbue.mngr_schedule.implementations.modal.deploy import _run_modal_deploy
from imbue.mngr_schedule.implementations.modal.deploy import _stage_consolidated_env
from imbue.mngr_schedule.implementations.modal.deploy import build_deploy_config
from imbue.mngr_schedule.implementations.modal.deploy import detect_local_timezone
from imbue.mngr_schedule.implementations.modal.deploy import detect_mngr_install_mode
from imbue.mngr_schedule.implementations.modal.deploy import export_repo_tree_at_commit
from imbue.mngr_schedule.implementations.modal.deploy import find_repo_root
from imbue.mngr_schedule.implementations.modal.deploy import get_mngr_dockerfile_path
from imbue.mngr_schedule.implementations.modal.deploy import get_modal_app_name
from imbue.mngr_schedule.implementations.modal.deploy import package_directory_as_tarball
from imbue.mngr_schedule.implementations.modal.deploy import package_project
from imbue.mngr_schedule.implementations.modal.deploy import package_repo_at_commit
from imbue.mngr_schedule.implementations.modal.deploy import parse_upload_spec
from imbue.mngr_schedule.implementations.modal.deploy import plan_mngr_image_layers
from imbue.mngr_schedule.implementations.modal.deploy import resolve_cron_timezone
from imbue.mngr_schedule.implementations.modal.deploy import resolve_mngr_install_mode
from imbue.mngr_schedule.implementations.modal.deploy import stage_deploy_files
from imbue.mngr_schedule.implementations.modal.deploy import unpack_current_tarball_in_place


def test_get_modal_app_name_prefixes_with_mngr_schedule() -> None:
    """get_modal_app_name should prefix the trigger name with 'mngr-schedule-'."""
    assert get_modal_app_name("nightly") == "mngr-schedule-nightly"
    assert get_modal_app_name("my-trigger") == "mngr-schedule-my-trigger"


def test_forward_output_writes_stderr_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    """_forward_output should write stderr lines to sys.stderr."""
    _forward_output("some stderr line\n", is_stdout=False)
    captured = capsys.readouterr()
    assert "some stderr line" in captured.err


def test_forward_output_logs_stdout_via_loguru() -> None:
    """_forward_output should log stdout lines via loguru at BUILD level."""
    captured: list[str] = []

    def sink(message: Any) -> None:
        captured.append(message.record["message"])

    handler_id = logger.add(sink, level=0, format="{message}")
    try:
        _forward_output("build output line\n", is_stdout=True)
    finally:
        logger.remove(handler_id)
    assert any("build output line" in msg for msg in captured)


def test_run_modal_deploy_logs_how_long_the_deploy_took() -> None:
    with capture_loguru(level="INFO") as log_output:
        _run_modal_deploy(["bash", "-c", "echo deployed-61842"], dict(os.environ), "nightly", 30.0)

    assert re.search(r"Finished `modal deploy` in \d+\.\ds", log_output.getvalue())


@pytest.mark.parametrize("redirect", ["", ">&2"], ids=["stdout", "stderr"])
def test_run_modal_deploy_logs_when_each_image_build_starts(redirect: str) -> None:
    with capture_loguru(level="INFO") as log_output:
        _run_modal_deploy(
            ["bash", "-c", f"echo 'Building image im-Build61842' {redirect}"], dict(os.environ), "nightly", 30.0
        )

    assert re.search(r"Started building image im-Build61842 \d+\.\ds into `modal deploy`", log_output.getvalue())


def test_run_modal_deploy_reports_exit_code_and_elapsed_time_on_failure() -> None:
    with pytest.raises(ScheduleDeployError, match=r"exit code 37 after \d+\.\ds"):
        _run_modal_deploy(["bash", "-c", "exit 37"], dict(os.environ), "nightly", 30.0)


def test_run_modal_deploy_reports_when_it_times_out() -> None:
    with pytest.raises(ScheduleDeployError, match="did not finish within 1s"):
        _run_modal_deploy(["sleep", "61842"], dict(os.environ), "nightly", 1.0)


def test_describe_directory_size_counts_files_in_nested_directories(tmp_path: Path) -> None:
    context_dir = tmp_path / "context"
    (context_dir / "nested").mkdir(parents=True)
    (context_dir / "nested" / "large.bin").write_bytes(b"x" * 1000)
    (context_dir / "small.txt").write_bytes(b"y" * 24)

    assert _describe_directory_size(context_dir) == snapshot("1.0 KB in 2 files")


def test_detect_local_timezone_returns_string() -> None:
    """detect_local_timezone should return a non-empty timezone string."""
    result = detect_local_timezone()
    assert isinstance(result, str)
    assert len(result) > 0


def test_resolve_cron_timezone_returns_explicit_valid_zone() -> None:
    """An explicit, valid IANA zone is used verbatim (independent of the deploy machine)."""
    assert resolve_cron_timezone("America/Los_Angeles") == "America/Los_Angeles"
    assert resolve_cron_timezone("UTC") == "UTC"


def test_resolve_cron_timezone_falls_back_to_local_when_none() -> None:
    """With no explicit zone, it falls back to the deploy machine's local timezone."""
    assert resolve_cron_timezone(None) == detect_local_timezone()


def test_resolve_cron_timezone_rejects_unknown_zone() -> None:
    """A non-IANA timezone name raises rather than silently deploying a bad schedule."""
    with pytest.raises(ScheduleDeployError, match="not a known IANA timezone"):
        resolve_cron_timezone("Pacific/Nowhere")


def test_package_repo_at_commit_packages_a_project_without_scripts_or_origin_with_its_git_history(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    commit = commit_file(temp_git_repo, "feature.txt", "feature", "Add feature")
    dest_dir = tmp_path / "dest"

    package_repo_at_commit(commit, dest_dir, temp_git_repo)

    packaged = tmp_path / "packaged"
    with tarfile.open(dest_dir / "current.tar.gz", "r:gz") as tf:
        tf.extractall(packaged, filter="data")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert git_output(packaged, "rev-list", "--count", "HEAD") == "2"
    assert (packaged / "feature.txt").read_text() == "feature"


def test_package_repo_at_commit_raises_when_the_project_lacks_the_commit(temp_git_repo: Path, tmp_path: Path) -> None:
    missing_commit = "0" * 40

    with pytest.raises(ScheduleDeployError, match=f"Failed to package repo at commit {missing_commit}"):
        package_repo_at_commit(missing_commit, tmp_path / "dest", temp_git_repo)


def test_build_deploy_config_returns_all_keys() -> None:
    trigger = ScheduleTriggerDefinition(
        name="test",
        command=ScheduledMngrCommand.CREATE,
        args="--message hello",
        schedule_cron="0 3 * * *",
        provider="modal",
        is_enabled=True,
    )
    result = build_deploy_config(
        app_name="test-app",
        trigger=trigger,
        cron_schedule="0 3 * * *",
        cron_timezone="America/Los_Angeles",
        target_repo_path="/code/project",
        auto_merge_branch="main",
    )
    assert result["app_name"] == "test-app"
    assert result["cron_schedule"] == "0 3 * * *"
    assert result["cron_timezone"] == "America/Los_Angeles"
    assert result["trigger"]["name"] == "test"
    assert result["trigger"]["command"] == "CREATE"
    assert result["trigger"]["args"] == "--message hello"
    assert result["target_repo_path"] == "/code/project"
    assert result["auto_merge_branch"] == "main"


def test_resolve_timezone_reads_etc_timezone(tmp_path: Path) -> None:
    etc_timezone = tmp_path / "timezone"
    etc_timezone.write_text("America/New_York\n")
    etc_localtime = tmp_path / "localtime"

    result = _resolve_timezone_from_paths(etc_timezone, etc_localtime)
    assert result == "America/New_York"


def test_resolve_timezone_falls_back_to_localtime_symlink(tmp_path: Path) -> None:
    etc_timezone = tmp_path / "timezone"
    etc_localtime = tmp_path / "localtime"
    # Create a symlink that looks like a zoneinfo path
    zoneinfo_dir = tmp_path / "usr" / "share" / "zoneinfo" / "Europe" / "London"
    zoneinfo_dir.parent.mkdir(parents=True)
    zoneinfo_dir.touch()
    etc_localtime.symlink_to(zoneinfo_dir)

    result = _resolve_timezone_from_paths(etc_timezone, etc_localtime)
    assert result == "Europe/London"


def test_resolve_timezone_returns_utc_when_nothing_found(tmp_path: Path) -> None:
    etc_timezone = tmp_path / "timezone"
    etc_localtime = tmp_path / "localtime"

    result = _resolve_timezone_from_paths(etc_timezone, etc_localtime)
    assert result == "UTC"


def test_resolve_timezone_skips_empty_etc_timezone(tmp_path: Path) -> None:
    etc_timezone = tmp_path / "timezone"
    etc_timezone.write_text("  \n")
    etc_localtime = tmp_path / "localtime"

    result = _resolve_timezone_from_paths(etc_timezone, etc_localtime)
    assert result == "UTC"


def test_build_full_commandline_shell_escapes_spaces_in_arguments() -> None:
    argv = ["mngr", "schedule", "add", "--args", "hello world"]
    result = _build_full_commandline(argv)
    assert result == "mngr schedule add --args 'hello world'"


@pytest.fixture()
def run_staging(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> Callable[[Path | None], Path]:
    """Return a callable that runs stage_deploy_files and returns the staging dir.

    Accepts an optional repo_root (creates an empty one if not provided).
    The caller should create any files they want staged BEFORE calling this.
    """

    def _run(repo_root: Path | None = None) -> Path:
        if repo_root is None:
            repo_root = tmp_path / "repo"
            repo_root.mkdir(exist_ok=True)
        staging_dir = tmp_path / "staging"
        mngr_ctx = temp_mngr_ctx
        stage_deploy_files(staging_dir, mngr_ctx, repo_root)
        return staging_dir

    return _run


def test_stage_deploy_files_creates_home_directory_structure(
    run_staging: Callable[[Path | None], Path],
) -> None:
    """stage_deploy_files should stage files into home/ mirroring their destination paths."""
    staging_dir = run_staging(None)

    # Files should be staged under home/ with their natural paths,
    # and claude.json should have dialog-suppression fields injected
    staged_file = staging_dir / "home" / ".claude.json"
    assert staged_file.exists()
    staged_data = json.loads(staged_file.read_text())
    assert staged_data["bypassPermissionsModeAccepted"] is True


def test_stage_deploy_files_stages_multiple_home_files(
    run_staging: Callable[[Path | None], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stage_deploy_files stages multiple home files preserving directory structure."""
    # Deploy destinations are ~/.{root_name}; pin the default so the host dir
    # (~/.mngr) and the staged destination (home/.mngr/) are the canonical pair.
    monkeypatch.setenv("MNGR_ROOT_NAME", "mngr")
    mngr_dir = Path.home() / ".mngr"
    mngr_dir.mkdir(parents=True, exist_ok=True)
    mngr_config = mngr_dir / "config.toml"
    mngr_config.write_text("[test]\nroundtrip = true\n")

    staging_dir = run_staging(None)

    # claude.json should be staged with generated defaults (dialog-suppression fields)
    staged_claude = staging_dir / "home" / ".claude.json"
    assert staged_claude.exists()
    staged_claude_data = json.loads(staged_claude.read_text())
    assert staged_claude_data["bypassPermissionsModeAccepted"] is True
    # mngr config should be staged preserving directory structure
    staged_config = staging_dir / "home" / ".mngr" / "config.toml"
    assert staged_config.exists()
    assert staged_config.read_text() == "[test]\nroundtrip = true\n"


def test_stage_deploy_files_creates_secrets_dir(
    run_staging: Callable[[Path | None], Path],
) -> None:
    """stage_deploy_files should always create the secrets/ directory."""
    staging_dir = run_staging(None)

    secrets_dir = staging_dir / "secrets"
    assert secrets_dir.exists()
    assert secrets_dir.is_dir()


def test_stage_deploy_files_creates_subdirs_with_claude_defaults(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should always stage generated claude defaults in home/."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx
    stage_deploy_files(staging_dir, mngr_ctx, repo_root)

    home_dir = staging_dir / "home"
    assert home_dir.exists()
    # Claude plugin always ships generated defaults
    assert (home_dir / ".claude" / "settings.json").exists()
    assert (home_dir / ".claude.json").exists()

    project_dir = staging_dir / "project"
    assert project_dir.exists()
    # project/ stays empty when no plugin stages relative-path files; the
    # cron_runner Dockerfile guards `cp` with `if [ -d /staging/project ]`,
    # so an empty (and therefore Modal-omitted) dir is fine.
    assert list(project_dir.iterdir()) == []


def test_stage_deploy_files_stages_project_files(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should stage relative paths under project/."""

    class _ProjectFilePlugin:
        @staticmethod
        @hookimpl
        def get_files_for_deploy(mngr_ctx: MngrContext) -> dict[Path, Path | str]:
            return {Path("config/settings.toml"): "[settings]\nkey = 1\n"}

    plugin_manager.register(_ProjectFilePlugin())
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx
    stage_deploy_files(staging_dir, mngr_ctx, repo_root)

    staged_file = staging_dir / "project" / "config" / "settings.toml"
    assert staged_file.exists()
    assert staged_file.read_text() == "[settings]\nkey = 1\n"


def _make_mngr_ctx_with_hook_returning(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    files: dict[Path, Path | str],
    temp_mngr_ctx: MngrContext,
) -> MngrContext:
    """Create a MngrContext with an extra plugin that returns the given files."""

    class _TestPlugin:
        @staticmethod
        @hookimpl
        def get_files_for_deploy(mngr_ctx: MngrContext) -> dict[Path, Path | str]:
            return files

    plugin_manager.register(_TestPlugin())
    return temp_mngr_ctx


def test_collect_deploy_files_accepts_relative_path(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_deploy_files should accept relative paths as project files."""
    mngr_ctx = _make_mngr_ctx_with_hook_returning(
        plugin_manager,
        tmp_path,
        {Path("relative/config.toml"): "content"},
        temp_mngr_ctx,
    )

    result = _collect_deploy_files(mngr_ctx, repo_root=tmp_path)
    assert Path("relative/config.toml") in result


def test_collect_deploy_files_rejects_absolute_path(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_deploy_files should raise ScheduleDeployError for absolute paths."""
    mngr_ctx = _make_mngr_ctx_with_hook_returning(
        plugin_manager,
        tmp_path,
        {Path("/etc/config.toml"): "content"},
        temp_mngr_ctx,
    )

    with pytest.raises(ScheduleDeployError, match="must be relative or start with '~'"):
        _collect_deploy_files(mngr_ctx, repo_root=tmp_path)


def test_collect_deploy_files_resolves_collision(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """_collect_deploy_files should resolve collisions when two plugins register the same path."""

    class _PluginA:
        @staticmethod
        @hookimpl
        def get_files_for_deploy(mngr_ctx: MngrContext) -> dict[Path, Path | str]:
            return {Path("~/.config/test.toml"): "content-a"}

    class _PluginB:
        @staticmethod
        @hookimpl
        def get_files_for_deploy(mngr_ctx: MngrContext) -> dict[Path, Path | str]:
            return {Path("~/.config/test.toml"): "content-b"}

    plugin_manager.register(_PluginA())
    plugin_manager.register(_PluginB())

    mngr_ctx = temp_mngr_ctx
    result = _collect_deploy_files(mngr_ctx, repo_root=tmp_path)

    # Should still succeed, with one entry (last one wins)
    assert Path("~/.config/test.toml") in result


def test_parse_upload_spec_valid_file(tmp_path: Path) -> None:
    """parse_upload_spec should parse a valid SOURCE:DEST spec with an existing file."""
    source = tmp_path / "myfile.txt"
    source.write_text("content")

    result = parse_upload_spec(f"{source}:~/.config/myfile.txt")
    assert result == (source, "~/.config/myfile.txt")


def test_parse_upload_spec_valid_directory(tmp_path: Path) -> None:
    """parse_upload_spec should parse a valid SOURCE:DEST spec with an existing directory."""
    source_dir = tmp_path / "mydir"
    source_dir.mkdir()

    result = parse_upload_spec(f"{source_dir}:config/")
    assert result == (source_dir, "config/")


def test_parse_upload_spec_rejects_missing_colon() -> None:
    """parse_upload_spec should reject specs without a colon."""
    with pytest.raises(ValueError, match="SOURCE:DEST"):
        parse_upload_spec("/some/path")


def test_parse_upload_spec_rejects_nonexistent_source() -> None:
    """parse_upload_spec should reject specs where the source does not exist."""
    with pytest.raises(ValueError, match="does not exist"):
        parse_upload_spec("/nonexistent/file:dest")


def test_parse_upload_spec_rejects_absolute_dest(tmp_path: Path) -> None:
    """parse_upload_spec should reject absolute destinations."""
    source = tmp_path / "exists.txt"
    source.write_text("content")

    with pytest.raises(ValueError, match="must be relative or start with '~'"):
        parse_upload_spec(f"{source}:/absolute/path")


def test_stage_consolidated_env_includes_env_files(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env should include vars from --env-file."""
    env_file = tmp_path / "custom.env"
    env_file.write_text("CUSTOM_VAR=hello\n")

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = temp_mngr_ctx
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx, env_files=[env_file])

    result = (output_dir / ".env").read_text()
    assert 'CUSTOM_VAR="hello"' in result


def test_stage_consolidated_env_includes_pass_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env should include vars from --pass-env."""
    monkeypatch.setenv("MY_PASS_VAR", "passed_value")

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = temp_mngr_ctx
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx, pass_env=["MY_PASS_VAR"])

    result = (output_dir / ".env").read_text()
    assert 'MY_PASS_VAR="passed_value"' in result


def test_stage_consolidated_env_merges_env_files_and_pass_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env should merge env files and pass-env vars."""
    env_file = tmp_path / "extra.env"
    env_file.write_text("FILE_KEY=from_file\n")

    monkeypatch.setenv("SHELL_KEY", "from_shell")

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = temp_mngr_ctx
    _stage_consolidated_env(
        output_dir,
        mngr_ctx=mngr_ctx,
        pass_env=["SHELL_KEY"],
        env_files=[env_file],
    )

    result = (output_dir / ".env").read_text()
    assert 'FILE_KEY="from_file"' in result
    assert 'SHELL_KEY="from_shell"' in result


def test_ensure_staged_env_has_gh_token_accepts_a_passed_gh_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bare_temp_mngr_ctx: MngrContext,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "gh-token-for-tests")
    staging_dir = tmp_path / "staging"
    (staging_dir / "secrets").mkdir(parents=True)
    _stage_consolidated_env(staging_dir / "secrets", mngr_ctx=bare_temp_mngr_ctx, pass_env=["GH_TOKEN"])

    _ensure_staged_env_has_gh_token(staging_dir)


@pytest.mark.parametrize("pass_env", [[], ["OTHER_VAR"]])
def test_ensure_staged_env_has_gh_token_raises_when_gh_token_is_not_staged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bare_temp_mngr_ctx: MngrContext,
    pass_env: list[str],
) -> None:
    monkeypatch.setenv("GH_TOKEN", "gh-token-for-tests")
    monkeypatch.setenv("OTHER_VAR", "other")
    staging_dir = tmp_path / "staging"
    (staging_dir / "secrets").mkdir(parents=True)
    _stage_consolidated_env(staging_dir / "secrets", mngr_ctx=bare_temp_mngr_ctx, pass_env=pass_env)

    with pytest.raises(ScheduleDeployError, match="--pass-env GH_TOKEN"):
        _ensure_staged_env_has_gh_token(staging_dir)


def test_stage_consolidated_env_skips_missing_pass_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bare_temp_mngr_ctx: MngrContext,
) -> None:
    """_stage_consolidated_env should skip pass-env vars not in the environment."""
    monkeypatch.delenv("NONEXISTENT_VAR", raising=False)

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = bare_temp_mngr_ctx
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx, pass_env=["NONEXISTENT_VAR"])

    # No .env file should be created since no env vars were found and no plugins registered
    assert not (output_dir / ".env").exists()


def test_stage_consolidated_env_creates_no_file_when_empty(
    tmp_path: Path,
    bare_temp_mngr_ctx: MngrContext,
) -> None:
    """_stage_consolidated_env should not create .env when no env vars are available and no plugins contribute."""
    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = bare_temp_mngr_ctx
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx)

    assert not (output_dir / ".env").exists()


def test_stage_consolidated_env_preserves_values_with_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bare_temp_mngr_ctx: MngrContext,
) -> None:
    """_stage_consolidated_env should preserve values containing ' # ' (potential inline comments)."""
    monkeypatch.setenv("PASSWORD", "abc # def")

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    mngr_ctx = bare_temp_mngr_ctx
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx, pass_env=["PASSWORD"])

    # Verify the written .env file can be parsed back correctly
    parsed = dotenv_values(output_dir / ".env")
    assert parsed["PASSWORD"] == "abc # def"


def test_modify_env_vars_for_deploy_plugin_adds_vars(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """modify_env_vars_for_deploy plugin can add env vars by mutating the dict."""

    class _EnvPlugin:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars["MY_PLUGIN_VAR"] = "plugin_value"

    plugin_manager.register(_EnvPlugin())
    mngr_ctx = temp_mngr_ctx
    env_vars: dict[str, str] = {}
    mngr_ctx.pm.hook.modify_env_vars_for_deploy(mngr_ctx=mngr_ctx, env_vars=env_vars)
    assert env_vars["MY_PLUGIN_VAR"] == "plugin_value"


def test_modify_env_vars_for_deploy_plugin_removes_vars(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """modify_env_vars_for_deploy plugin can remove env vars via pop/del."""

    class _RemovalPlugin:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars.pop("REMOVE_ME", None)

    plugin_manager.register(_RemovalPlugin())
    mngr_ctx = temp_mngr_ctx
    env_vars = {"REMOVE_ME": "old_value", "KEEP_ME": "kept"}
    mngr_ctx.pm.hook.modify_env_vars_for_deploy(mngr_ctx=mngr_ctx, env_vars=env_vars)
    assert "REMOVE_ME" not in env_vars
    assert env_vars["KEEP_ME"] == "kept"


def test_modify_env_vars_for_deploy_plugins_see_each_others_changes(
    plugin_manager: pluggy.PluginManager,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """Plugins called later see mutations made by earlier plugins.

    Uses tryfirst to ensure _PluginA runs before _PluginB, demonstrating
    that plugins can control ordering via pluggy's tryfirst/trylast.
    """

    class _PluginA:
        @staticmethod
        @hookimpl(tryfirst=True)
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars["FROM_A"] = "value_a"

    class _PluginB:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            # B runs after A and can see A's addition
            if "FROM_A" in env_vars:
                env_vars["SAW_A"] = "true"

    plugin_manager.register(_PluginA())
    plugin_manager.register(_PluginB())
    mngr_ctx = temp_mngr_ctx
    env_vars: dict[str, str] = {}
    mngr_ctx.pm.hook.modify_env_vars_for_deploy(mngr_ctx=mngr_ctx, env_vars=env_vars)
    assert env_vars["FROM_A"] == "value_a"
    assert env_vars["SAW_A"] == "true"


def test_stage_consolidated_env_includes_plugin_env_vars(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env should include env vars contributed by plugins."""

    class _EnvPlugin:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars["PLUGIN_VAR"] = "plugin_value"

    plugin_manager.register(_EnvPlugin())
    mngr_ctx = temp_mngr_ctx

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx)

    result = (output_dir / ".env").read_text()
    assert 'PLUGIN_VAR="plugin_value"' in result


def test_stage_consolidated_env_plugin_can_remove_env_vars(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env should remove env vars when plugin deletes keys."""

    class _RemovalPlugin:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars.pop("REMOVE_ME", None)

    plugin_manager.register(_RemovalPlugin())
    monkeypatch.setenv("REMOVE_ME", "should_be_removed")

    mngr_ctx = temp_mngr_ctx
    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    _stage_consolidated_env(output_dir, mngr_ctx=mngr_ctx, pass_env=["REMOVE_ME"])

    # The .env file may or may not exist depending on whether other plugins
    # contribute env vars. If it exists, REMOVE_ME must not be in it.
    env_file_path = output_dir / ".env"
    assert not env_file_path.exists() or "REMOVE_ME" not in env_file_path.read_text()


def test_stage_consolidated_env_plugin_overrides_have_highest_precedence(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """_stage_consolidated_env plugin env vars should override pass-env and env-file vars."""
    env_file = tmp_path / "base.env"
    env_file.write_text("MY_VAR=from_file\n")

    monkeypatch.setenv("MY_VAR", "from_env")

    class _OverridePlugin:
        @staticmethod
        @hookimpl
        def modify_env_vars_for_deploy(env_vars: dict[str, str]) -> None:
            env_vars["MY_VAR"] = "from_plugin"

    plugin_manager.register(_OverridePlugin())
    mngr_ctx = temp_mngr_ctx

    output_dir = tmp_path / "secrets"
    output_dir.mkdir()
    _stage_consolidated_env(
        output_dir,
        mngr_ctx=mngr_ctx,
        pass_env=["MY_VAR"],
        env_files=[env_file],
    )

    result = (output_dir / ".env").read_text()
    assert 'MY_VAR="from_plugin"' in result
    # Should only appear once (plugin value replaces env/file values)
    assert result.count("MY_VAR=") == 1


def test_stage_deploy_files_stages_upload_file(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should stage uploaded files to the correct destination."""
    source_file = tmp_path / "local_config.toml"
    source_file.write_text("[config]\nkey = true\n")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx

    stage_deploy_files(
        staging_dir,
        mngr_ctx,
        repo_root,
        uploads=[(source_file, "~/.config/myapp.toml")],
    )

    staged = staging_dir / "home" / ".config" / "myapp.toml"
    assert staged.exists()
    assert staged.read_text() == "[config]\nkey = true\n"


def test_stage_deploy_files_stages_upload_directory(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should stage uploaded directories recursively."""
    source_dir = tmp_path / "my_configs"
    source_dir.mkdir()
    (source_dir / "a.txt").write_text("file-a")
    sub_dir = source_dir / "sub"
    sub_dir.mkdir()
    (sub_dir / "b.txt").write_text("file-b")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx

    stage_deploy_files(
        staging_dir,
        mngr_ctx,
        repo_root,
        uploads=[(source_dir, "configs")],
    )

    # Relative dest should go under project/
    assert (staging_dir / "project" / "configs" / "a.txt").read_text() == "file-a"
    assert (staging_dir / "project" / "configs" / "sub" / "b.txt").read_text() == "file-b"


def test_stage_deploy_files_with_pass_env(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should include --pass-env vars in the consolidated env file."""
    monkeypatch.setenv("TEST_API_KEY", "sk-test-123")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx

    stage_deploy_files(
        staging_dir,
        mngr_ctx,
        repo_root,
        pass_env=["TEST_API_KEY"],
    )

    staged_env = staging_dir / "secrets" / ".env"
    assert staged_env.exists()
    assert 'TEST_API_KEY="sk-test-123"' in staged_env.read_text()


def test_stage_deploy_files_with_exclude_user_settings(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files with include_user_settings=False should skip mngr home files but still include claude defaults."""
    # Create a home file that would normally be included
    mngr_dir = Path.home() / ".mngr"
    mngr_dir.mkdir(parents=True, exist_ok=True)
    mngr_config = mngr_dir / "config.toml"
    mngr_config.write_text("[test]\nvalue = 1\n")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx

    stage_deploy_files(
        staging_dir,
        mngr_ctx,
        repo_root,
        include_user_settings=False,
    )

    home_dir = staging_dir / "home"
    # mngr config should NOT be included when user settings are excluded
    assert not (home_dir / ".mngr" / "config.toml").exists()
    # But claude defaults are always shipped
    assert (home_dir / ".claude" / "settings.json").exists()
    assert (home_dir / ".claude.json").exists()


def test_detect_mngr_install_mode_returns_valid_mode() -> None:
    """detect_mngr_install_mode should return either PACKAGE or EDITABLE."""
    result = detect_mngr_install_mode()
    assert result in (MngrInstallMode.PACKAGE, MngrInstallMode.EDITABLE)


def test_resolve_mngr_install_mode_passes_through_concrete_modes() -> None:
    """resolve_mngr_install_mode should pass through EDITABLE and PACKAGE unchanged."""
    assert resolve_mngr_install_mode(MngrInstallMode.EDITABLE) == MngrInstallMode.EDITABLE
    assert resolve_mngr_install_mode(MngrInstallMode.PACKAGE) == MngrInstallMode.PACKAGE


def test_resolve_mngr_install_mode_resolves_auto() -> None:
    """resolve_mngr_install_mode should resolve AUTO to a concrete mode."""
    result = resolve_mngr_install_mode(MngrInstallMode.AUTO)
    assert result in (MngrInstallMode.PACKAGE, MngrInstallMode.EDITABLE)


def test_get_mngr_schedule_source_dir_returns_dir_with_pyproject() -> None:
    """_get_mngr_schedule_source_dir should return a directory containing pyproject.toml."""
    result = _get_mngr_schedule_source_dir()
    assert (result / "pyproject.toml").exists()


def test_get_mngr_repo_root_returns_git_repo_root() -> None:
    """_get_mngr_repo_root should return the git repo root of the mngr monorepo."""
    result = _get_mngr_repo_root()
    assert result.is_dir()
    assert (result / ".git").exists()


def test_stage_deploy_files_does_not_stage_mngr_source(
    tmp_path: Path,
    plugin_manager: pluggy.PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
    set_test_api_key: None,
) -> None:
    """stage_deploy_files should not stage mngr source (it is handled separately)."""
    monkeypatch.chdir(tmp_path)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    staging_dir = tmp_path / "staging"
    mngr_ctx = temp_mngr_ctx

    stage_deploy_files(
        staging_dir,
        mngr_ctx,
        repo_root,
    )

    # mngr source should NOT be in the staging directory (it is staged
    # separately in deploy_schedule for better Docker layer caching)
    assert not (staging_dir / "mngr_schedule_src").exists()


def test_get_mngr_dockerfile_path_editable_returns_resources_dockerfile() -> None:
    """get_mngr_dockerfile_path returns the mngr resources Dockerfile for EDITABLE mode."""
    result = get_mngr_dockerfile_path(MngrInstallMode.EDITABLE)
    assert result.exists()
    assert result.name == "Dockerfile"
    assert "resources" in str(result)


def test_get_mngr_dockerfile_path_package_returns_resources_dockerfile() -> None:
    """get_mngr_dockerfile_path returns the mngr resources Dockerfile for PACKAGE mode."""
    result = get_mngr_dockerfile_path(MngrInstallMode.PACKAGE)
    assert result.exists()
    assert result.name == "Dockerfile"


def test_get_mngr_dockerfile_path_skip_returns_editable_dockerfile() -> None:
    """get_mngr_dockerfile_path returns the editable Dockerfile for SKIP mode."""
    result = get_mngr_dockerfile_path(MngrInstallMode.SKIP)
    assert result.exists()
    assert "resources" in str(result)


def test_get_mngr_dockerfile_path_auto_raises() -> None:
    """get_mngr_dockerfile_path raises for AUTO mode."""
    with pytest.raises(ScheduleDeployError, match="AUTO mode must be resolved"):
        get_mngr_dockerfile_path(MngrInstallMode.AUTO)


def test_build_package_mode_dockerfile_replaces_monorepo_install() -> None:
    """_build_package_mode_dockerfile replaces monorepo-specific steps with pip install."""
    mngr_dockerfile = (
        "FROM python:3.11-slim\n"
        "RUN apt-get update && apt-get install -y git\n"
        "COPY . /code/\n"
        "RUN mkdir -p /code/mngr/ && tar -xzf /code/current.tar.gz -C /code/mngr/\n"
        "WORKDIR /code/mngr/\n"
        "RUN uv sync --all-packages\n"
        "RUN uv tool install -e /code/mngr/libs/mngr\n"
        'CMD ["sh", "-c", "tail -f /dev/null"]\n'
    )
    result = _build_package_mode_dockerfile(mngr_dockerfile)

    # Should contain the pip install replacement
    assert "uv pip install --system imbue-mngr imbue-mngr-schedule" in result
    # Should preserve the FROM and system deps
    assert "FROM python:3.11-slim" in result
    assert "apt-get update" in result
    # Should NOT contain monorepo-specific steps
    assert "COPY . /code/" not in result
    assert "tar -xzf" not in result
    assert "uv sync" not in result
    assert "uv tool install -e" not in result
    # Should preserve CMD
    assert "CMD" in result


def test_build_package_mode_dockerfile_preserves_env_vars() -> None:
    """_build_package_mode_dockerfile preserves ENV instructions before the install section."""
    mngr_dockerfile = (
        "FROM python:3.11-slim\n"
        "ENV UV_LINK_MODE=copy\n"
        "COPY . /code/\n"
        "RUN tar -xzf /code/current.tar.gz -C /code/mngr/\n"
        "WORKDIR /code/mngr/\n"
        "RUN uv tool install -e /code/mngr/libs/mngr\n"
    )
    result = _build_package_mode_dockerfile(mngr_dockerfile)
    assert "ENV UV_LINK_MODE=copy" in result


def test_build_package_mode_dockerfile_recognizes_post_source_setup_sentinel() -> None:
    """_build_package_mode_dockerfile treats `RUN bash scripts/post-source-setup.sh` as the
    install-section end sentinel, matching the current mngr Dockerfile shape."""
    mngr_dockerfile = (
        "FROM python:3.12-slim\n"
        "RUN apt-get update && apt-get install -y git\n"
        "ENV UV_LINK_MODE=copy\n"
        "WORKDIR /code/mngr/\n"
        "COPY . /code/mngr/\n"
        "RUN bash scripts/post-source-setup.sh\n"
        'CMD ["sh", "-c", "tail -f /dev/null"]\n'
    )
    result = _build_package_mode_dockerfile(mngr_dockerfile)

    # The pip install replacement must land in place of the COPY+script block.
    assert "uv pip install --system imbue-mngr imbue-mngr-schedule" in result
    # The script call itself must be stripped along with the install section.
    assert "scripts/post-source-setup.sh" not in result
    # COPY must be stripped.
    assert "COPY . /code/mngr/" not in result
    # System deps and ENV before the install section must be preserved.
    assert "apt-get update" in result
    assert "ENV UV_LINK_MODE=copy" in result
    # CMD after the install section must be preserved.
    assert 'CMD ["sh", "-c", "tail -f /dev/null"]' in result


def test_build_package_mode_dockerfile_raises_on_missing_sentinel() -> None:
    """_build_package_mode_dockerfile raises if the install section end sentinel is missing."""
    mngr_dockerfile = (
        "FROM python:3.11-slim\n"
        "COPY . /code/\n"
        "RUN tar -xzf /code/current.tar.gz -C /code/mngr/\n"
        "WORKDIR /code/mngr/\n"
        "RUN uv sync --all-packages\n"
        # Missing 'RUN uv tool install' sentinel
        'CMD ["sh", "-c", "tail -f /dev/null"]\n'
    )
    with pytest.raises(ScheduleDeployError, match="could not find the end of the monorepo install section"):
        _build_package_mode_dockerfile(mngr_dockerfile)


def test_build_package_mode_dockerfile_works_with_real_dockerfile() -> None:
    """_build_package_mode_dockerfile produces valid output from the actual mngr Dockerfile."""
    dockerfile_path = get_mngr_dockerfile_path(MngrInstallMode.EDITABLE)
    mngr_dockerfile_content = dockerfile_path.read_text()
    result = _build_package_mode_dockerfile(mngr_dockerfile_content)

    # Must contain pip install replacement
    assert "uv pip install --system imbue-mngr imbue-mngr-schedule" in result
    # Must NOT contain monorepo-specific steps
    assert "COPY . /code/" not in result
    assert "uv sync" not in result
    assert "uv tool install -e" not in result
    # Must preserve the FROM instruction
    assert "FROM" in result
    # Must preserve system deps
    assert "apt-get" in result


def _sources_copied_by(instruction: str) -> list[str]:
    """The source paths of a COPY or ADD instruction line, e.g. ``["."]`` for ``COPY . /code/mngr/``."""
    words = [word for word in instruction.split()[1:] if not word.startswith("--")]
    return words[:-1]


def test_real_mngr_dockerfile_copies_the_source_tree_only_from_its_last_layers() -> None:
    """Only the layers from the whole-tree COPY on depend on the mngr commit being deployed."""
    plan = plan_dockerfile_layers(get_mngr_dockerfile_path(MngrInstallMode.EDITABLE).read_text())

    sources_copied_by_layer = [
        [source for line in batch if line.startswith(("COPY ", "ADD ")) for source in _sources_copied_by(line)]
        for batch in plan.instruction_batches
    ]
    whole_tree_layer_idxs = [idx for idx, sources in enumerate(sources_copied_by_layer) if "." in sources]
    assert len(whole_tree_layer_idxs) == 1
    sources_copied_below_the_source_tree = [
        source for sources in sources_copied_by_layer[: whole_tree_layer_idxs[0]] for source in sources
    ]
    assert sources_copied_below_the_source_tree == ["apps/minds/scripts/git-manifest.json"]


def test_package_mode_dockerfile_plans_layers_on_the_mngr_dockerfile_base_image() -> None:
    mngr_dockerfile = get_mngr_dockerfile_path(MngrInstallMode.PACKAGE).read_text()

    package_mode_plan = plan_dockerfile_layers(_build_package_mode_dockerfile(mngr_dockerfile))

    assert package_mode_plan.base_image == plan_dockerfile_layers(mngr_dockerfile).base_image


def test_plan_mngr_image_layers_keys_the_base_layer_by_the_deploy_start_in_utc() -> None:
    dockerfile_contents = "FROM python:3.12-slim\nRUN true\n"

    plan = plan_mngr_image_layers(
        dockerfile_contents, datetime(2026, 12, 31, 20, 30, tzinfo=ZoneInfo("America/New_York"))
    )

    assert plan.base_layer_refresh_key == "2027-01"
    assert plan.dockerfile_layers == plan_dockerfile_layers(dockerfile_contents)


def test_find_repo_root_returns_the_root_from_a_subdirectory(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    (repo_dir / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)

    result = find_repo_root(repo_dir / "sub")

    assert result is not None
    assert result.resolve() == repo_dir.resolve()


def test_find_repo_root_returns_none_outside_git_repo(tmp_path: Path) -> None:
    assert find_repo_root(tmp_path) is None


def test_package_project_raises_when_git_fails_inside_a_repository(temp_git_repo: Path, tmp_path: Path) -> None:
    run_git_command(temp_git_repo, "config", "core.repositoryformatversion", "2")
    dest_dir = tmp_path / "dest"

    with pytest.raises(ScheduleDeployError, match="Could not read the git repository at"):
        package_project(temp_git_repo, dest_dir)

    assert not dest_dir.exists()


def test_package_project_raises_for_a_git_entry_that_git_does_not_read(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".git").write_text(f"gitdir: {tmp_path / 'missing'}\n")
    dest_dir = tmp_path / "dest"

    with pytest.raises(ScheduleDeployError, match="but git does not read"):
        package_project(project_dir, dest_dir)

    assert not dest_dir.exists()


def test_package_project_raises_for_a_repository_without_commits(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    run_git_command(project_dir, "init", "-q")
    dest_dir = tmp_path / "dest"

    with pytest.raises(ScheduleDeployError, match="HEAD is not a commit"):
        package_project(project_dir, dest_dir)

    assert not dest_dir.exists()


def test_package_project_packages_head_of_a_git_project_and_leaves_the_project_untouched(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    (temp_git_repo / "uncommitted.txt").write_text("uncommitted")
    run_git_command(temp_git_repo, "add", "uncommitted.txt")
    head_commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    status_before = git_output(temp_git_repo, "status", "--porcelain")
    dest_dir = tmp_path / "dest"

    packaged_commit = package_project(temp_git_repo, dest_dir)

    packaged = tmp_path / "packaged"
    with tarfile.open(dest_dir / "current.tar.gz", "r:gz") as tf:
        tf.extractall(packaged, filter="data")
    assert packaged_commit == head_commit
    assert git_output(packaged, "rev-parse", "HEAD") == head_commit
    assert not (packaged / "uncommitted.txt").exists()
    assert git_output(temp_git_repo, "status", "--porcelain") == status_before
    assert not (temp_git_repo / ".mngr").exists()


def test_package_project_packages_a_directory_outside_git_whole(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    (project_dir / "sub").mkdir(parents=True)
    (project_dir / "sub" / "file.txt").write_text("content")
    dest_dir = tmp_path / "dest"

    packaged_commit = package_project(project_dir, dest_dir)

    assert packaged_commit is None
    with tarfile.open(dest_dir / "current.tar.gz", "r:gz") as tf:
        assert sorted(tf.getnames()) == [".", "./sub", "./sub/file.txt"]
        header_keys = {key for member in tf.getmembers() for key in member.pax_headers}
    assert [key for key in header_keys if "xattr" in key] == []


def test_package_project_packages_head_again_after_a_directory_was_packaged_whole(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    head_commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    dest_dir = tmp_path / "dest"
    package_project(temp_git_repo, dest_dir)
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / "file.txt").write_text("content")
    package_project(plain_dir, dest_dir)

    package_project(temp_git_repo, dest_dir)

    packaged = tmp_path / "packaged"
    with tarfile.open(dest_dir / "current.tar.gz", "r:gz") as tf:
        tf.extractall(packaged, filter="data")
    assert git_output(packaged, "rev-parse", "HEAD") == head_commit


def test_package_directory_as_tarball_creates_tarball(tmp_path: Path) -> None:
    """package_directory_as_tarball creates a current.tar.gz from the source directory."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "file1.txt").write_text("hello")
    (source_dir / "file2.txt").write_text("world")
    sub_dir = source_dir / "subdir"
    sub_dir.mkdir()
    (sub_dir / "nested.txt").write_text("nested content")

    dest_dir = tmp_path / "dest"
    package_directory_as_tarball(source_dir, dest_dir)

    tarball = dest_dir / "current.tar.gz"
    assert tarball.exists()
    assert tarball.stat().st_size > 0


def test_package_directory_as_tarball_contents_extractable(tmp_path: Path) -> None:
    """package_directory_as_tarball produces a tarball that extracts correctly."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "hello.txt").write_text("hello world")
    sub_dir = source_dir / "sub"
    sub_dir.mkdir()
    (sub_dir / "nested.txt").write_text("nested")

    dest_dir = tmp_path / "dest"
    package_directory_as_tarball(source_dir, dest_dir)

    # Extract and verify contents
    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir()
    with tarfile.open(dest_dir / "current.tar.gz", "r:gz") as tf:
        tf.extractall(extract_dir)

    assert (extract_dir / "hello.txt").read_text() == "hello world"
    assert (extract_dir / "sub" / "nested.txt").read_text() == "nested"


def test_package_directory_as_tarball_creates_dest_dir(tmp_path: Path) -> None:
    """package_directory_as_tarball creates the destination directory if it does not exist."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "file.txt").write_text("content")

    dest_dir = tmp_path / "nonexistent" / "nested" / "dest"
    assert not dest_dir.exists()

    package_directory_as_tarball(source_dir, dest_dir)

    assert dest_dir.exists()
    assert (dest_dir / "current.tar.gz").exists()


def test_export_repo_tree_at_commit_writes_the_files_tracked_at_that_commit_without_git_history(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    init_git_repo(repo_dir)
    (repo_dir / "sub").mkdir()
    (repo_dir / "sub" / "tracked.txt").write_text("tracked at the exported commit")
    (repo_dir / "run.sh").write_text("#!/bin/sh\necho 51873\n")
    (repo_dir / "run.sh").chmod(0o755)
    (repo_dir / "link.md").symlink_to("README.md")
    run_git_command(repo_dir, "add", ".")
    run_git_command(repo_dir, "commit", "-m", "Add a nested file, a script and a symlink")
    exported_commit = run_git_command(repo_dir, "rev-parse", "HEAD").stdout.strip()
    (repo_dir / "sub" / "tracked.txt").write_text("changed after the exported commit")
    run_git_command(repo_dir, "commit", "-am", "Change the tracked file")
    (repo_dir / "untracked.txt").write_text("never committed")

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "left_by_an_earlier_export.txt").write_text("stale")

    export_repo_tree_at_commit(exported_commit, dest_dir, repo_dir)

    exported_paths = sorted(str(path.relative_to(dest_dir)) for path in dest_dir.rglob("*"))
    assert exported_paths == ["README.md", "link.md", "run.sh", "sub", "sub/tracked.txt"]
    assert (dest_dir / "sub" / "tracked.txt").read_text() == "tracked at the exported commit"
    assert os.access(dest_dir / "run.sh", os.X_OK)
    assert os.readlink(dest_dir / "link.md") == "README.md"


def test_export_repo_tree_at_commit_raises_for_an_unknown_commit(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    init_git_repo(repo_dir)

    with pytest.raises(ScheduleDeployError, match="Failed to export repo at commit"):
        export_repo_tree_at_commit("0" * 40, tmp_path / "dest", repo_dir)


def test_unpack_current_tarball_in_place_extracts_and_cleans_up(tmp_path: Path) -> None:
    """unpack_current_tarball_in_place extracts current.tar.gz and removes tarball + checkpoint markers."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "hello.txt").write_text("hi")
    (source_dir / "sub").mkdir()
    (source_dir / "sub" / "nested.txt").write_text("nested")

    dest_dir = tmp_path / "dest"
    package_directory_as_tarball(source_dir, dest_dir)
    (dest_dir / "abc123.checkpoint").touch()
    (dest_dir / "def456.checkpoint").touch()

    unpack_current_tarball_in_place(dest_dir)

    # Tarball + checkpoint markers gone, contents extracted in place.
    assert not (dest_dir / "current.tar.gz").exists()
    assert not list(dest_dir.glob("*.checkpoint"))
    assert (dest_dir / "hello.txt").read_text() == "hi"
    assert (dest_dir / "sub" / "nested.txt").read_text() == "nested"


def test_unpack_current_tarball_in_place_raises_when_tarball_missing(tmp_path: Path) -> None:
    """unpack_current_tarball_in_place raises ScheduleDeployError when current.tar.gz is absent."""
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    with pytest.raises(ScheduleDeployError, match="Expected tarball at"):
        unpack_current_tarball_in_place(dest_dir)


def test_find_deployed_modal_app_id_skips_a_stopped_app_of_the_same_name() -> None:
    apps = (
        ModalAppListing(app_id="ap-verify-run", description="mngr-schedule-nightly", state="stopped"),
        ModalAppListing(app_id="ap-cron", description="mngr-schedule-nightly", state="deployed"),
        ModalAppListing(app_id="ap-other", description="mngr-schedule-other", state="deployed"),
    )

    assert _find_deployed_modal_app_id(apps, "mngr-schedule-nightly") == "ap-cron"


def test_find_deployed_modal_app_id_returns_none_when_every_match_is_stopped() -> None:
    apps = (ModalAppListing(app_id="ap-verify-run", description="mngr-schedule-nightly", state="stopped"),)

    assert _find_deployed_modal_app_id(apps, "mngr-schedule-nightly") is None
