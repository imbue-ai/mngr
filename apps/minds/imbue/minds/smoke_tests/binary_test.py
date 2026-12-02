from pathlib import Path

import pytest

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.minds.desktop_client.default_workspace_template_worktree import current_worktree_branch
from imbue.minds.envs.primitives import DevEnvName
from imbue.minds.smoke_tests.backend import resolve_smoke_backend
from imbue.minds.smoke_tests.backend import resolve_smoke_client_config_path
from imbue.minds.smoke_tests.binary import app_environment
from imbue.minds.smoke_tests.binary import app_log_dir
from imbue.minds.smoke_tests.binary import app_mngr_executable
from imbue.minds.smoke_tests.binary import app_mngr_host_dir
from imbue.minds.smoke_tests.binary import app_state_dir
from imbue.minds.smoke_tests.binary import bundled_root_name_or_none
from imbue.minds.smoke_tests.binary import cached_build_dir
from imbue.minds.smoke_tests.binary import default_workspace_name_base_for_run
from imbue.minds.smoke_tests.binary import is_studio_binary_selected
from imbue.minds.smoke_tests.binary import launch_target_for
from imbue.minds.smoke_tests.binary import packaged_studio_binary
from imbue.minds.smoke_tests.binary import profile_file_launch_env
from imbue.minds.smoke_tests.binary import published_build_cache_key
from imbue.minds.smoke_tests.binary import published_build_cache_root
from imbue.minds.smoke_tests.binary import published_build_layout_or_none
from imbue.minds.smoke_tests.binary import published_channel_studio_binary
from imbue.minds.smoke_tests.binary import resolve_studio_binary
from imbue.minds.smoke_tests.binary import template_checkout_launch_env
from imbue.minds.smoke_tests.data_types import SmokeBackend
from imbue.minds.smoke_tests.data_types import StudioBinary
from imbue.minds.smoke_tests.data_types import StudioBinaryKind
from imbue.minds.smoke_tests.primitives import ReleaseChannelName
from imbue.minds.smoke_tests.primitives import SMOKE_BINARY_PATH_ENV_VAR
from imbue.minds.smoke_tests.primitives import SMOKE_CHANNEL_ENV_VAR
from imbue.minds.smoke_tests.primitives import SMOKE_DEV_CHECKOUT_ENV_VAR
from imbue.minds.smoke_tests.primitives import SmokeConfigError
from imbue.minds.smoke_tests.primitives import SmokeRunId
from imbue.minds.testing import make_git_repo
from imbue.mngr.utils.testing import run_git_command

_BUNDLED_ROOT_NAME_RELATIVE_PATH = Path("pyproject/imbue/minds/config/envs/_bundled/root_name")


def _staging_backend() -> SmokeBackend:
    env_name = DevEnvName("staging")
    return resolve_smoke_backend(env_name, resolve_smoke_client_config_path(env_name))


def _write_linux_build(build_dir: Path, bundled_root_name: str | None) -> Path:
    """Lay out ``<build>/opt/Imbue Studio/imbue-studio`` the way the unpacked ``.deb`` does."""
    app_dir = build_dir / "opt" / "Imbue Studio"
    app_dir.mkdir(parents=True)
    executable = app_dir / "imbue-studio"
    executable.write_text("#!/bin/sh\n")
    if bundled_root_name is not None:
        root_name_file = app_dir / "resources" / _BUNDLED_ROOT_NAME_RELATIVE_PATH
        root_name_file.parent.mkdir(parents=True)
        root_name_file.write_text(bundled_root_name + "\n")
    return executable


def _write_macos_build(parent: Path) -> Path:
    """Lay out ``<parent>/Imbue Studio.app/Contents/MacOS/Imbue Studio`` the way the unpacked ``.zip`` does."""
    executable = parent / "Imbue Studio.app" / "Contents" / "MacOS" / "Imbue Studio"
    executable.parent.mkdir(parents=True)
    executable.write_text("")
    return executable


def test_nothing_selected_names_the_three_ways_to_name_a_build() -> None:
    assert is_studio_binary_selected({"PATH": "/usr/bin"}) is False
    with pytest.raises(SmokeConfigError) as excinfo:
        resolve_studio_binary(_staging_backend(), {"PATH": "/usr/bin"})
    for env_var in (SMOKE_CHANNEL_ENV_VAR, SMOKE_BINARY_PATH_ENV_VAR, SMOKE_DEV_CHECKOUT_ENV_VAR):
        assert env_var in str(excinfo.value)


def test_an_explicit_executable_wins_over_the_dev_checkout_and_the_channel(tmp_path: Path) -> None:
    executable = _write_linux_build(tmp_path, bundled_root_name="minds-staging")
    environ = {
        SMOKE_BINARY_PATH_ENV_VAR: str(executable),
        SMOKE_DEV_CHECKOUT_ENV_VAR: "1",
        SMOKE_CHANNEL_ENV_VAR: "alpha",
    }
    assert is_studio_binary_selected(environ) is True

    binary = resolve_studio_binary(_staging_backend(), environ)

    assert binary.kind == StudioBinaryKind.PACKAGED
    assert binary.executable == executable
    assert binary.main_js is None
    assert str(binary.root_name) == "minds-staging"


def test_a_packaged_build_baked_for_another_tier_is_refused(tmp_path: Path) -> None:
    executable = _write_linux_build(tmp_path, bundled_root_name="minds")
    with pytest.raises(SmokeConfigError, match="baked for the 'production' tier"):
        packaged_studio_binary(executable, _staging_backend(), label="a production build")


def test_a_packaged_build_without_a_bundled_root_name_runs_as_the_backend_s_tier(tmp_path: Path) -> None:
    executable = _write_linux_build(tmp_path, bundled_root_name=None)
    binary = packaged_studio_binary(executable, _staging_backend(), label="an unbundled build")
    assert str(binary.root_name) == "minds-staging"
    assert str(binary.label) == "an unbundled build"


def test_a_macos_build_is_refused_outside_a_folder_named_applications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _write_macos_build(tmp_path / "Downloads")
    with pytest.raises(SmokeConfigError, match="outside any folder named 'Applications'"):
        resolve_studio_binary(_staging_backend(), {SMOKE_BINARY_PATH_ENV_VAR: str(outside)})

    inside = _write_macos_build(tmp_path / "Applications" / "a build")
    assert resolve_studio_binary(_staging_backend(), {SMOKE_BINARY_PATH_ENV_VAR: str(inside)}).executable == inside

    monkeypatch.chdir(inside.parents[3])
    relative = inside.relative_to(inside.parents[3])
    assert resolve_studio_binary(_staging_backend(), {SMOKE_BINARY_PATH_ENV_VAR: str(relative)}).executable == relative

    linked_applications = tmp_path / "linked" / "Applications"
    linked_applications.parent.mkdir()
    linked_applications.symlink_to(outside.parents[3])
    linked = linked_applications / outside.relative_to(outside.parents[3])
    with pytest.raises(SmokeConfigError, match="outside any folder named 'Applications'"):
        resolve_studio_binary(_staging_backend(), {SMOKE_BINARY_PATH_ENV_VAR: str(linked)})


def test_a_missing_executable_is_refused_by_path(tmp_path: Path) -> None:
    with pytest.raises(SmokeConfigError, match="does not exist"):
        resolve_studio_binary(_staging_backend(), {SMOKE_BINARY_PATH_ENV_VAR: str(tmp_path / "absent")})


def test_bundled_root_name_is_read_from_the_linux_and_macos_layouts(tmp_path: Path) -> None:
    linux_executable = _write_linux_build(tmp_path / "linux", bundled_root_name="minds-staging")
    assert bundled_root_name_or_none(linux_executable) == "minds-staging"

    macos_executable = _write_macos_build(tmp_path / "mac")
    macos_root_name_file = macos_executable.parent.parent / "Resources" / _BUNDLED_ROOT_NAME_RELATIVE_PATH
    macos_root_name_file.parent.mkdir(parents=True)
    macos_root_name_file.write_text("minds\n")
    assert bundled_root_name_or_none(macos_executable) == "minds"

    assert bundled_root_name_or_none(_write_linux_build(tmp_path / "bare", bundled_root_name=None)) is None


def test_a_channel_cannot_be_tested_against_a_tier_without_a_feed() -> None:
    with pytest.raises(SmokeConfigError):
        published_channel_studio_binary(ReleaseChannelName("alpha"), _staging_backend())


def test_the_published_build_layout_follows_what_the_feed_publishes() -> None:
    linux = published_build_layout_or_none("linux", "x86_64")
    assert linux is not None
    assert str(linux.platform) == "linux"
    assert linux.executable_relative_path == Path("opt/Imbue Studio/imbue-studio")

    mac = published_build_layout_or_none("darwin", "arm64")
    assert mac is not None
    assert str(mac.platform) == "mac"
    assert mac.executable_relative_path == Path("Imbue Studio.app/Contents/MacOS/Imbue Studio")

    assert published_build_layout_or_none("darwin", "x86_64") is None
    assert published_build_layout_or_none("linux", "aarch64") is None


def test_the_launch_target_of_a_packaged_build_has_no_main_script(tmp_path: Path) -> None:
    executable = _write_linux_build(tmp_path, bundled_root_name="minds-staging")
    target = launch_target_for(packaged_studio_binary(executable, _staging_backend(), label="packaged"))
    assert target.executable == executable
    assert target.main_js is None


def test_the_app_logs_under_the_tier_directory_of_the_data_home(tmp_path: Path) -> None:
    assert app_log_dir(tmp_path, "minds") == tmp_path / "production" / "logs"
    assert app_log_dir(tmp_path, "minds-staging") == tmp_path / "staging" / "logs"


def test_the_app_keeps_its_state_under_the_tier_directory_of_the_data_home(tmp_path: Path) -> None:
    assert app_state_dir(tmp_path, "minds") == tmp_path / "production" / "state"
    assert app_state_dir(tmp_path, "minds-staging") == tmp_path / "staging" / "state"


def test_the_app_keeps_its_mngr_host_dir_under_the_tier_s_state_directory_of_the_data_home(tmp_path: Path) -> None:
    assert app_mngr_host_dir(tmp_path, "minds") == tmp_path / "production" / "state" / "mngr"
    assert app_mngr_host_dir(tmp_path, "minds-staging") == tmp_path / "staging" / "state" / "mngr"


def test_a_packaged_build_runs_its_own_venv_s_mngr_and_the_dev_checkout_runs_this_checkout_s(tmp_path: Path) -> None:
    executable = _write_linux_build(tmp_path / "build", bundled_root_name="minds-staging")
    packaged = packaged_studio_binary(executable, _staging_backend(), label="packaged")
    dev_checkout = StudioBinary(
        kind=StudioBinaryKind.DEV_CHECKOUT,
        executable=tmp_path / "electron",
        main_js=tmp_path / "main.js",
        label=NonEmptyStr("this checkout's Electron"),
        root_name=NonEmptyStr("minds-staging"),
    )
    test_venv_bin_dir = tmp_path / "checkout" / ".venv" / "bin"

    assert app_mngr_executable(packaged, tmp_path / "data", test_venv_bin_dir) == (
        tmp_path / "data" / "staging" / "state" / ".venv" / "bin" / "mngr"
    )
    assert app_mngr_executable(dev_checkout, tmp_path / "data", test_venv_bin_dir) == test_venv_bin_dir / "mngr"


def test_the_app_runs_on_the_shell_s_environment_with_this_test_process_s_own_taken_out() -> None:
    environ = {
        "HOME": "/home/runner",
        "PATH": "/tmp/pytest_resource_guards_abc:/usr/bin:/code/.venv/bin",
        "TMPDIR": "/tmp",
        "LANG": "en_US.UTF-8",
        "DISPLAY": ":99",
        "PYTEST_CURRENT_TEST": "apps/minds/smoke_tests/test_smoke_journey.py::test_it (call)",
        "_PYTEST_GUARD_DOCKER": "block",
        "_PYTEST_GUARD_PHASE": "call",
        "MNGR_HOST_DIR": "/home/runner/.mngr-test-1234",
        "MNGR_ROOT_NAME": "mngr-test-1234",
        "MINDS_ROOT_NAME": "minds-ci-snapshot",
        "STUDIO_ROOTS_OVERRIDE": "/home/runner/.minds-e2e",
        "UV_OFFLINE": "1",
        "UV_FROZEN": "1",
        "VIRTUAL_ENV": "/code/.venv",
        "_PYTEST_GUARD_WRAPPER_DIR": "/tmp/pytest_resource_guards_abc",
    }
    launch_env = {"STUDIO_ROOTS_OVERRIDE": "/tmp/run/studio-data-home", "MINDS_ROOT_NAME": "minds-staging"}

    app_env = app_environment(environ, launch_env)

    assert app_env == {
        "HOME": "/home/runner",
        "PATH": "/usr/bin:/code/.venv/bin",
        "TMPDIR": "/tmp",
        "LANG": "en_US.UTF-8",
        "DISPLAY": ":99",
        "STUDIO_ROOTS_OVERRIDE": "/tmp/run/studio-data-home",
        "MINDS_ROOT_NAME": "minds-staging",
    }


def test_the_cache_root_is_a_user_level_directory_no_temp_sweep_prunes(tmp_path: Path) -> None:
    home = tmp_path / "home"

    mac = published_build_cache_root("darwin", home, xdg_cache_home=None)
    assert mac == home / "Library" / "Caches" / "imbue-studio-smoke" / "Applications"

    linux = published_build_cache_root("linux", home, xdg_cache_home=None)
    assert linux == home / ".cache" / "imbue-studio-smoke" / "builds"

    honors_xdg = published_build_cache_root("linux", home, xdg_cache_home=tmp_path / "xdg")
    assert honors_xdg == tmp_path / "xdg" / "imbue-studio-smoke" / "builds"


def test_the_cache_key_changes_when_the_published_bytes_change() -> None:
    layout = published_build_layout_or_none("darwin", "arm64")
    assert layout is not None
    rebuilt = published_build_cache_key(
        ReleaseChannelName("alpha"), NonEmptyStr("0.8.6"), layout, NonEmptyStr("Zm9vYmFy")
    )
    original = published_build_cache_key(
        ReleaseChannelName("alpha"), NonEmptyStr("0.8.6"), layout, NonEmptyStr("YmFyZm9v")
    )

    # Same channel and version, different bytes: a republished build never reuses the old tree.
    assert rebuilt != original
    assert str(rebuilt).startswith("alpha-0.8.6-macos-arm64-")


def test_a_cache_miss_populates_once_and_a_hit_does_not(tmp_path: Path) -> None:
    populate_calls: list[Path] = []

    def populate(destination: Path) -> None:
        populate_calls.append(destination)
        (destination / "Studio").write_text("binary")

    first = cached_build_dir(tmp_path, NonEmptyStr("alpha-0.8.6-macos-arm64-abcd"), populate)
    second = cached_build_dir(tmp_path, NonEmptyStr("alpha-0.8.6-macos-arm64-abcd"), populate)

    assert first == second == tmp_path / "alpha-0.8.6-macos-arm64-abcd"
    assert (first / "Studio").read_text() == "binary"
    assert len(populate_calls) == 1
    # Populated somewhere else and published by rename, so a reader never sees a half-written tree.
    assert populate_calls[0] != first


def test_a_failed_populate_publishes_nothing_so_the_next_run_retries(tmp_path: Path) -> None:
    def failing_populate(destination: Path) -> None:
        (destination / "half-written").write_text("partial")
        raise SmokeConfigError("the download died")

    with pytest.raises(SmokeConfigError):
        cached_build_dir(tmp_path, NonEmptyStr("alpha-0.8.6-macos-arm64-abcd"), failing_populate)

    assert not (tmp_path / "alpha-0.8.6-macos-arm64-abcd").exists()
    # Nor any scratch directory: a half-written tree must not survive to be mistaken for a build.
    assert [path.name for path in tmp_path.iterdir() if path.name.startswith("alpha-")] == []


def test_profile_file_launch_env_is_empty_when_no_profile_is_requested() -> None:
    assert profile_file_launch_env({"HOME": "/home/runner", "MINDS_SMOKE_TIER": "staging"}) == {}


def test_profile_file_launch_env_hands_the_app_the_requested_trace_path() -> None:
    assert profile_file_launch_env({"MINDS_SMOKE_PROFILE_FILE": "/tmp/run/trace.json"}) == {
        "MINDS_PROFILE_FILE": "/tmp/run/trace.json"
    }


def test_profile_file_launch_env_refuses_a_relative_path() -> None:
    with pytest.raises(SmokeConfigError):
        profile_file_launch_env({"MINDS_SMOKE_PROFILE_FILE": "trace.json"})


def test_template_checkout_launch_env_is_empty_when_no_checkout_is_named() -> None:
    assert template_checkout_launch_env({"HOME": "/home/runner", "MINDS_SMOKE_TIER": "dev-smoke"}) == {}


def test_template_checkout_launch_env_has_the_app_create_from_the_checkout_s_branch_on_imbue_cloud(
    tmp_path: Path,
) -> None:
    template_dir = make_git_repo(tmp_path, "template")
    branch = current_worktree_branch(template_dir)
    assert branch is not None

    assert template_checkout_launch_env({"MINDS_SMOKE_TEMPLATE_DIR": str(template_dir)}) == {
        "MINDS_USE_LOCAL_WORKSPACE_DEFAULTS": "1",
        "MINDS_WORKSPACE_GIT_URL": str(template_dir),
        "MINDS_WORKSPACE_BRANCH": branch,
        "MINDS_DEV_FIRST_RUN_ON_CLOUD": "1",
    }


def test_template_checkout_launch_env_refuses_a_relative_path() -> None:
    with pytest.raises(SmokeConfigError, match="absolute path"):
        template_checkout_launch_env({"MINDS_SMOKE_TEMPLATE_DIR": "default-workspace-template"})


def test_template_checkout_launch_env_refuses_a_directory_that_is_no_checkout(tmp_path: Path) -> None:
    with pytest.raises(SmokeConfigError, match="not a git checkout"):
        template_checkout_launch_env({"MINDS_SMOKE_TEMPLATE_DIR": str(tmp_path)})


def test_template_checkout_launch_env_refuses_a_checkout_that_is_on_no_branch(tmp_path: Path) -> None:
    template_dir = make_git_repo(tmp_path, "template")
    run_git_command(template_dir, "checkout", "--detach")

    with pytest.raises(SmokeConfigError, match="is on no branch"):
        template_checkout_launch_env({"MINDS_SMOKE_TEMPLATE_DIR": str(template_dir)})


@pytest.mark.parametrize(
    ("run_id", "expected_name"),
    [
        ("20261014t101500z", "studio-smoke-20261014t101500z-ab12cd34"),
        ("gh-18273645001-2", "studio-smoke-gh-18273645001-2-ab12cd34"),
        # The app collapses a run of dashes, so the name a workspace gets is the collapsed one.
        ("nightly--7", "studio-smoke-nightly-7-ab12cd34"),
    ],
)
def test_a_run_s_workspace_name_base_is_the_smoke_name_as_the_app_reads_it(run_id: str, expected_name: str) -> None:
    assert default_workspace_name_base_for_run(SmokeRunId(run_id), "ab12cd34") == expected_name


def test_a_run_id_too_long_to_name_a_workspace_is_refused_naming_the_run_id() -> None:
    run_id = SmokeRunId("r" * 40)
    with pytest.raises(SmokeConfigError, match=f"The run id '{run_id}' leaves no usable workspace name"):
        default_workspace_name_base_for_run(run_id, "ab12cd34")
