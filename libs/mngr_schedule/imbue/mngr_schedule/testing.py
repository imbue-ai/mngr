"""Shared test utilities for mngr-schedule release tests.

These helpers are used by test_schedule_add.py and test_schedule_run.py
for end-to-end tests that require real Modal credentials and network access.
"""

import importlib.metadata
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import psutil
from loguru import logger

from imbue.imbue_common.pure import pure
from imbue.mngr.utils.testing import generate_test_environment_name
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_modal.modal_cli import parse_modal_app_listings

# Read the real home directory at import time, BEFORE any autouse fixture
# overrides HOME. We do NOT pass real HOME to subprocesses: they run under the
# test-isolated HOME (matching the isolated MNGR_HOST_DIR / MNGR_ROOT_NAME) so
# the subprocess mngr stays within its tmp sandbox instead of reading or writing
# the developer's real home. We only use the real home to read ~/.modal.toml
# below and pass the tokens in as env vars.
REAL_HOME: Path = Path.home()

REPO_ROOT: Path = Path(__file__).resolve().parents[4]

# Runs a command from the checkout's environment in any working directory.
_CHECKOUT_UV_RUN: Final[tuple[str, ...]] = ("uv", "run", "--project", str(REPO_ROOT))
CHECKOUT_MNGR_COMMAND: Final[tuple[str, ...]] = (*_CHECKOUT_UV_RUN, "mngr")

# `cleanup_modal_app` runs inside a test, so it spends from the same
# per-test timeout the test body does. Both of its Modal calls get this long.
MODAL_APP_CLEANUP_TIMEOUT_SECONDS: Final[int] = 30
MODAL_APP_CLEANUP_RESERVE_SECONDS: Final[int] = 2 * MODAL_APP_CLEANUP_TIMEOUT_SECONDS

REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS: Final[int] = 60

TEST_TRIGGER_SCHEDULE_CRON: Final[str] = "0 3 * * *"

_KILLED_PROCESS_EXIT_WAIT_SECONDS: Final[float] = 10.0

# Paths a deploy must not create in the project it packages.
_DEPLOY_LEFTOVER_PATHS: Final[tuple[str, ...]] = (".venv", "uv.lock", ".mngr")


@pure
def _decode_partial_output(partial_output: bytes | None) -> str:
    return partial_output.decode("utf-8", errors="replace") if partial_output is not None else ""


def _kill_process_tree(root_pid: int) -> None:
    """SIGKILL a process and every descendant, including those in sessions of their own, then wait for them to exit."""
    root = psutil.Process(root_pid)
    descendants = root.children(recursive=True)
    for process in (root, *descendants):
        try:
            process.kill()
        except psutil.NoSuchProcess:
            logger.debug("Process {} exited before it could be killed", process.pid)
    _, survivors = psutil.wait_procs(descendants, timeout=_KILLED_PROCESS_EXIT_WAIT_SECONDS)
    if survivors:
        logger.warning("Processes still running after SIGKILL: {}", [process.pid for process in survivors])


def run_command(
    command: Sequence[str],
    env: Mapping[str, str],
    timeout_seconds: float,
    cwd: Path | None,
) -> subprocess.CompletedProcess[str]:
    """Run ``command`` to completion and capture its output.

    If the wait ends early, kills the command and every process still descended from it. On
    timeout it also prints the output captured so far and re-raises the ``subprocess.TimeoutExpired``.
    """
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=cwd
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as timeout_error:
            print(
                f"`{shlex.join(command)}` timed out after {timeout_seconds:.0f}s.\n"
                f"Its stdout until then:\n{_decode_partial_output(timeout_error.stdout)}\n"
                f"Its stderr until then:\n{_decode_partial_output(timeout_error.stderr)}",
                file=sys.stderr,
            )
            raise
        finally:
            if process.returncode is None:
                _kill_process_tree(process.pid)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def find_project_changes(project_dir: Path) -> list[str]:
    """The project's `git status --porcelain` lines, then each of _DEPLOY_LEFTOVER_PATHS that exists in it."""
    status_lines = run_git_command(project_dir, "status", "--porcelain").stdout.splitlines()
    return [*status_lines, *(path for path in _DEPLOY_LEFTOVER_PATHS if (project_dir / path).exists())]


def _get_all_plugin_names() -> frozenset[str]:
    """Discover all installed mngr plugin entry point names."""
    return frozenset(ep.name for ep in importlib.metadata.entry_points(group="mngr"))


def build_disable_plugin_args(enabled_plugins: frozenset[str]) -> list[str]:
    """Build --disable-plugin CLI args for all plugins NOT in enabled_plugins.

    Scans installed mngr entry points and produces --disable-plugin flags
    for everything except the specified set. This gives subprocess tests
    explicit control over which plugins are active, matching the
    enabled_plugins fixture pattern used for in-process tests.
    """
    all_plugins = _get_all_plugin_names()
    to_disable = sorted(all_plugins - enabled_plugins)
    args: list[str] = []
    for name in to_disable:
        args.extend(["--disable-plugin", name])
    return args


def load_modal_creds_from_home() -> dict[str, str]:
    """Return MODAL_TOKEN_{ID,SECRET} loaded from the developer's active
    ~/.modal.toml profile, or an empty dict if the file is missing or
    doesn't define an active profile with both tokens.

    ~/.modal.toml is TOML with one section per profile; the active one
    has `active = true`. Modal's SDK reads this file normally, but tests
    run subprocesses under an isolated HOME (see the REAL_HOME comment),
    so the file becomes invisible -- we pull the tokens out here and
    pass them through as env vars instead.
    """
    modal_toml = REAL_HOME / ".modal.toml"
    if not modal_toml.is_file():
        return {}
    data = tomllib.loads(modal_toml.read_text())
    for profile in data.values():
        if not isinstance(profile, dict) or not profile.get("active"):
            continue
        token_id = profile.get("token_id")
        token_secret = profile.get("token_secret")
        if isinstance(token_id, str) and isinstance(token_secret, str):
            return {"MODAL_TOKEN_ID": token_id, "MODAL_TOKEN_SECRET": token_secret}
    return {}


def build_subprocess_env() -> dict[str, str]:
    """Build environment for subprocess calls that need Modal credentials.

    Keeps the test-isolated HOME (matching the isolated MNGR_HOST_DIR /
    MNGR_ROOT_NAME) so the subprocess mngr stays within its tmp sandbox rather
    than touching the developer's real home. Modal credentials come from
    env vars in CI/offload; locally we fall back to reading them out of
    the developer's ~/.modal.toml and passing them in as
    MODAL_TOKEN_ID/MODAL_TOKEN_SECRET so HOME can remain isolated.

    Keeps the autouse-set MNGR_HOST_DIR / MNGR_ROOT_NAME so the subprocess
    mngr operates on an isolated tmp profile and does not load the repo's
    .mngr/settings.toml (which would trip the is_allowed_in_pytest=false
    guard). The Modal SSH key will be auto-generated on first use inside
    the tmp profile.

    Deliberately does NOT strip PYTEST_CURRENT_TEST: the Modal backend's
    TEST_ENV_PATTERN guard and the config is_allowed_in_pytest check rely
    on that marker, and evading them has leaked un-sweepable Modal envs
    in the past.
    """
    env = os.environ.copy()
    has_modal_env_creds = "MODAL_TOKEN_ID" in env and "MODAL_TOKEN_SECRET" in env
    if not has_modal_env_creds:
        env.update(load_modal_creds_from_home())
    # Ensure the prefix starts with mngr_test- so the Modal backend's guard
    # accepts it and the cleanup script can identify these environments.
    env["MNGR_PREFIX"] = f"{generate_test_environment_name()}-"
    return env


def resolve_modal_environment(deploy_output: str) -> str | None:
    """Extract the Modal environment name from schedule add output.

    Parses the 'env: <name>' from the deploy log line. Returns None
    if the environment cannot be determined.
    """
    match = re.search(r"env:\s*(\S+)\)", deploy_output)
    if match:
        return match.group(1)
    return None


def cleanup_modal_app(
    app_name: str,
    env: dict[str, str],
    modal_environment: str | None,
    *,
    cwd: Path | None = None,
) -> None:
    """Stop and clean up a Modal app created during testing.

    Both 'modal app list' and 'modal app stop' are given --env so they target
    the per-run Modal environment that the tests deploy into. Without --env,
    Modal queries the user's default environment and silently fails to find
    the test app, leaking Modal resources.

    ``cwd`` is passed through to the Modal subprocesses; callers that need
    Modal to see a specific working directory (for repo context etc.) should
    set it.
    """
    if modal_environment is None:
        logger.warning("Cannot clean up Modal app '{}': environment unknown", app_name)
        return
    try:
        list_result = run_command(
            [*_CHECKOUT_UV_RUN, "modal", "app", "list", "--json", "--env", modal_environment],
            env=env,
            timeout_seconds=MODAL_APP_CLEANUP_TIMEOUT_SECONDS,
            cwd=cwd,
        )
        if list_result.returncode == 0:
            apps = parse_modal_app_listings(json.loads(list_result.stdout))
            for app in apps:
                if app.description == app_name:
                    run_command(
                        # --yes: newer Modal CLIs prompt to confirm `app
                        # stop` and abort when run non-interactively (as in
                        # CI), which would otherwise leak the test app.
                        [*_CHECKOUT_UV_RUN, "modal", "app", "stop", app.app_id, "--env", modal_environment, "--yes"],
                        env=env,
                        timeout_seconds=MODAL_APP_CLEANUP_TIMEOUT_SECONDS,
                        cwd=cwd,
                    )
    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError) as exc:
        logger.warning("Failed to clean up Modal app '{}': {}", app_name, exc)


@contextmanager
def run_schedule_add_and_stop_app(
    command: Sequence[str],
    app_name: str,
    env: dict[str, str],
    timeout_seconds: float,
    cwd: Path,
) -> Generator[subprocess.CompletedProcess[str], None, None]:
    """Run a ``mngr schedule add`` command and stop the Modal app it deployed on exit, even if the command timed out."""
    try:
        result = run_command(command, env=env, timeout_seconds=timeout_seconds, cwd=cwd)
    except subprocess.TimeoutExpired as timeout_error:
        cleanup_modal_app(
            app_name, env, resolve_modal_environment(_decode_partial_output(timeout_error.stderr)), cwd=cwd
        )
        raise
    try:
        yield result
    finally:
        cleanup_modal_app(app_name, env, resolve_modal_environment(result.stderr), cwd=cwd)


def remove_test_trigger(
    trigger_name: str,
    env: dict[str, str],
    enabled_plugins: frozenset[str],
    *,
    provider: str = "modal",
) -> None:
    """Remove a test trigger via mngr schedule remove. Best-effort cleanup."""
    disable_args = build_disable_plugin_args(enabled_plugins)
    try:
        run_command(
            [
                *CHECKOUT_MNGR_COMMAND,
                "schedule",
                "remove",
                trigger_name,
                "--provider",
                provider,
                "--force",
                *disable_args,
            ],
            env=env,
            timeout_seconds=REMOVE_TEST_TRIGGER_TIMEOUT_SECONDS,
            cwd=None,
        )
    except subprocess.TimeoutExpired:
        logger.warning("Timed out removing test trigger '{}'", trigger_name)


def deploy_test_trigger(
    trigger_name: str,
    env: dict[str, str],
    enabled_plugins: frozenset[str],
    command: str,
    args: str,
    *,
    project_dir: Path,
    provider: str = "modal",
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    """Deploy a test trigger of ``project_dir`` via schedule add. Returns the subprocess result.

    enabled_plugins controls which mngr plugins are active in the subprocess.
    All other installed plugins are disabled via --disable-plugin flags.
    """
    disable_args = build_disable_plugin_args(enabled_plugins)
    return run_command(
        [
            *CHECKOUT_MNGR_COMMAND,
            "schedule",
            "add",
            trigger_name,
            "--command",
            command,
            "--args",
            args,
            "--schedule",
            TEST_TRIGGER_SCHEDULE_CRON,
            "--provider",
            provider,
            "--exclude-user-settings",
            "--exclude-project-settings",
            "--verify",
            "none",
            *disable_args,
        ],
        env=env,
        timeout_seconds=timeout,
        cwd=project_dir,
    )
