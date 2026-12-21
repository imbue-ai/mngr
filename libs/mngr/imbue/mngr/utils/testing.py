import gc
import importlib.resources
import inspect
import json
import os
import re
import select
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import typing
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from enum import auto
from io import StringIO
from pathlib import Path
from typing import Any
from typing import Final
from typing import IO
from typing import TypeVar
from uuid import uuid4

import paramiko
import pluggy
import psutil
import pytest
from click.testing import CliRunner
from loguru import logger
from paramiko.common import AUTH_FAILED
from paramiko.common import AUTH_SUCCESSFUL
from paramiko.common import OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
from paramiko.common import OPEN_SUCCEEDED
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.mngr import resources as _mngr_resources
from imbue.mngr.agents.default_plugins.command_agent import CommandAgent
from imbue.mngr.cli.create import create as create_command
from imbue.mngr.config.consts import PROFILES_DIRNAME
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import ConfigStructureError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.hosts.background_tasks import parse_background_tasks
from imbue.mngr.hosts.background_tasks import parse_turn_end
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.hosts.tmux import build_tmux_capture_pane_command
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import CleanupFailure
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.data_types import HostResources
from imbue.mngr.interfaces.data_types import SnapshotInfo
from imbue.mngr.plugins import hookspecs
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import SSHInfo
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.providers.registry import load_all_registries
from imbue.mngr.providers.registry import load_local_backend_only
from imbue.mngr.providers.ssh.instance import SSHHostConfig
from imbue.mngr.providers.ssh.instance import SSHProviderInstance
from imbue.mngr.utils.deps import CLAUDE
from imbue.mngr.utils.env_utils import TEST_ENV_PREFIX
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for

# Resource tracking lists for cleanup verification

# Track test IDs used by this worker/process for cleanup verification.
# Each xdist worker is a separate process with isolated memory, so this
# list only contains IDs from tests run by THIS worker.
worker_test_ids: list[str] = []

# Track Modal app names that were created during tests for cleanup verification.
# This enables detection of leaked apps that weren't properly cleaned up.
worker_modal_app_names: list[str] = []

# Track Modal volume names that were created during tests for cleanup verification.
# Unlike Modal Apps, volumes are global to the account (not app-specific), so they
# must be tracked and cleaned up separately.
worker_modal_volume_names: list[str] = []

# Track Modal environment names that were created during tests for cleanup verification.
# Modal environments are used to scope all resources (apps, volumes, sandboxes) to a
# specific user.
worker_modal_environment_names: list[str] = []

# What a failed Modal delete reported, by the name of the volume or environment it left
# behind, so that the session-end leak report can say why the resource is still there.
worker_modal_cleanup_failure_detail_by_resource_name: dict[str, str] = {}


def register_modal_test_app(app_name: str) -> None:
    """Register a Modal app name for cleanup verification.

    Call this when creating a Modal app during tests to enable leak detection.
    The app_name should match the name used when creating the Modal app.
    """
    if app_name not in worker_modal_app_names:
        worker_modal_app_names.append(app_name)


def register_modal_test_volume(volume_name: str) -> None:
    """Register a Modal volume name for cleanup verification.

    Call this when creating a Modal volume during tests to enable leak detection.
    The volume_name should match the name used when creating the Modal volume.
    """
    if volume_name not in worker_modal_volume_names:
        worker_modal_volume_names.append(volume_name)


def register_modal_test_environment(environment_name: str) -> None:
    """Register a Modal environment name for cleanup verification.

    Call this when creating a Modal environment during tests to enable leak detection.
    The environment_name should match the name used when creating resources in that environment.
    """
    if environment_name not in worker_modal_environment_names:
        worker_modal_environment_names.append(environment_name)


class ModalCleanupOutcome(UpperCaseStrEnum):
    """Outcome of a Modal-side delete call.

    DELETED and NOT_FOUND both mean the resource is gone (whether we did the
    deleting); only FAILED is a reason to keep tracking it for leak detection.

    Distinct from `imbue.mngr.api.data_types.CleanupResult` (Pydantic model
    returned by `mngr cleanup`).
    """

    DELETED = auto()
    NOT_FOUND = auto()
    FAILED = auto()


def record_modal_test_cleanup_failure(resource_name: str, failure_detail: str) -> None:
    """Remember what a failed delete of a Modal volume or environment reported, for the session-end leak report."""
    worker_modal_cleanup_failure_detail_by_resource_name[resource_name] = failure_detail


def deregister_modal_test_volume(volume_name: str) -> None:
    """Stop tracking a Modal volume for leak detection.

    Call only when the caller's delete returned DELETED or NOT_FOUND.
    On FAILED, do NOT call this -- leaving the name tracked lets the
    session-end leak detector surface it, with
    `cleanup_old_modal_test_environments.py` as the safety net (run by a CI
    job on every push to main and pull request).
    """
    if volume_name in worker_modal_volume_names:
        worker_modal_volume_names.remove(volume_name)


def deregister_modal_test_environment(environment_name: str) -> None:
    """Stop tracking a Modal environment for leak detection.

    Call only when the caller's delete returned DELETED or NOT_FOUND.
    On FAILED, do NOT call this -- leaving the name tracked lets the
    session-end leak detector surface it, with
    `cleanup_old_modal_test_environments.py` as the safety net (run by a CI
    job on every push to main and pull request).
    Mirrors `deregister_modal_test_volume`.
    """
    if environment_name in worker_modal_environment_names:
        worker_modal_environment_names.remove(environment_name)


class ModalSubprocessTestEnv(FrozenModel):
    """Environment configuration for Modal subprocess tests."""

    env: dict[str, str] = Field(description="Environment variables for the subprocess")
    prefix: str = Field(description="The mngr prefix for test isolation")
    host_dir: Path = Field(description="Path to the temporary host directory")


def generate_test_environment_name() -> str:
    """Generate a test environment name with current UTC timestamp.

    Format: mngr_test-YYYY-MM-DD-HH-MM-SS
    """
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y-%m-%d-%H-%M-%S")
    return f"{TEST_ENV_PREFIX}{timestamp}"


SHARED_MODAL_ENV_NAME_VAR: Final[str] = "MNGR_TEST_SHARED_MODAL_ENV_NAME"

# Matches a full shared Modal env name and splits it into:
#   group 1: the bare timestamp portion (no trailing dash), matching the shape
#            ``generate_test_environment_name()`` returns. Callers join with a
#            dash to build ``MngrConfig.prefix`` or any other prefix-shape value.
#   group 2: the non-empty suffix (feeds ``ModalProviderConfig.user_id``).
# Unlike ``TEST_ENV_PATTERN`` (which only anchors the timestamp), this pattern
# enforces a literal dash separator and a non-empty suffix that the docstring of
# ``read_shared_modal_env_name`` promises, so malformed values raise loudly
# instead of producing a half-formed split.
_SHARED_MODAL_ENV_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(mngr_test-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})-(.+)$"
)


def read_shared_modal_env_name() -> tuple[str, str] | None:
    """Parse ``MNGR_TEST_SHARED_MODAL_ENV_NAME`` into ``(timestamp_name, user_id_suffix)``.

    When the env var is unset or empty, returns ``None`` -- callers fall back
    to per-test environment creation. Otherwise splits the shared env name on
    the dash between the timestamp and the suffix, returning the bare timestamp
    portion (same shape as ``generate_test_environment_name()``) and the
    suffix. Callers join with ``-`` to reproduce the full shared env name.

    Raises ``ConfigStructureError`` when the env var is set but the value does
    not match the ``mngr_test-YYYY-MM-DD-HH-MM-SS-<suffix>`` pattern (the
    dash separator and a non-empty suffix are both required) -- the justfile
    generates conforming names, so a mismatch is a bug we want to surface
    rather than silently fall back to per-test envs or produce a half-formed
    split.
    """
    raw = os.environ.get(SHARED_MODAL_ENV_NAME_VAR, "")
    if not raw:
        return None
    match = _SHARED_MODAL_ENV_NAME_PATTERN.match(raw)
    if match is None:
        raise ConfigStructureError(
            f"{SHARED_MODAL_ENV_NAME_VAR}={raw!r} does not match the required "
            "'mngr_test-YYYY-MM-DD-HH-MM-SS-<suffix>' pattern."
        )
    return match.group(1), match.group(2)


def isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point HOME at a temporary directory and chdir into it.

    This is the minimal test isolation needed to prevent tests from reading
    or modifying the real home directory. Use this directly for lightweight
    test suites (e.g. minds). For full mngr test isolation (MNGR_HOST_DIR,
    MNGR_PREFIX, tmux server, etc.) use setup_test_mngr_env instead.

    Also writes a minimal .gitconfig with `safe.directory = *` so subprocess
    git invocations (e.g. mngr schedule add shelling out to
    `git rev-parse --show-toplevel` inside /code/mngr on release sandboxes)
    don't get blocked by git's repo-ownership guard. The image-time entry
    /root/.gitconfig is invisible once HOME is redirected, so every
    isolate_home() call must re-establish the exemption.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    # Clear agent config and home env vars so tests resolve config paths relative
    # to the temp HOME, not an inherited agent config dir or the real home.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ORIGINAL_CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MNGR_AGY_USER_HOME", raising=False)

    # Write a minimal .gitconfig with safe.directory='*' so subprocess git
    # calls from this HOME don't trip git's ownership check. isolate_git()
    # overwrites this with a richer config when both are used together.
    gitconfig = tmp_path / ".gitconfig"
    gitconfig.write_text("[safe]\n\tdirectory = *\n")


def put_fake_cli_reporting_version_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary_name: str, version_banner: str
) -> None:
    """Put a ``binary_name`` first on PATH that prints ``version_banner`` for ``--version``."""
    fake_bin_dir = tmp_path / f"fake_{binary_name}_bin"
    fake_bin_dir.mkdir()
    write_executable_script(fake_bin_dir / binary_name, f"#!/bin/sh\necho {shlex.quote(version_banner)}\n")
    monkeypatch.setenv("PATH", f"{fake_bin_dir}{os.pathsep}{os.environ['PATH']}")


@contextmanager
def isolate_tmux_server(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Give a test its own isolated tmux server.

    Creates a per-test TMUX_TMPDIR under /tmp so the test gets its own
    tmux server socket. On teardown, kills the isolated server and
    cleans up the tmpdir.

    Uses /tmp directly (not pytest's tmp_path) because tmux sockets are
    Unix domain sockets with a ~104-byte path length limit on macOS.
    """
    tmux_tmpdir = Path(tempfile.mkdtemp(prefix="mngr-tmux-", dir="/tmp"))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmpdir))
    monkeypatch.delenv("TMUX", raising=False)

    yield

    tmux_tmpdir_str = str(tmux_tmpdir)
    assert tmux_tmpdir_str.startswith("/tmp/mngr-tmux-"), (
        "TMUX_TMPDIR safety check failed! Expected /tmp/mngr-tmux-* path but got: {}. "
        "Refusing to run 'tmux kill-server' to avoid killing the real tmux server.".format(tmux_tmpdir_str)
    )
    socket_path = Path(tmux_tmpdir_str) / "tmux-{}".format(os.getuid()) / "default"
    kill_env = os.environ.copy()
    kill_env.pop("TMUX", None)
    kill_env["TMUX_TMPDIR"] = tmux_tmpdir_str
    subprocess.run(
        ["tmux", "-S", str(socket_path), "kill-server"],
        capture_output=True,
        env=kill_env,
    )
    shutil.rmtree(tmux_tmpdir, ignore_errors=True)


# Environment variables that isolate git from system-level config and
# interactive prompts.  Applied via monkeypatch in isolate_git() and via
# explicit env dict in _git_isolation_env() (used by run_git_command).
_GIT_ISOLATION_ENV: Final[dict[str, str]] = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git_isolation_env() -> dict[str, str]:
    """Return env dict for subprocess git calls with system config isolation.

    Merges the current os.environ with GIT_CONFIG_NOSYSTEM and
    GIT_TERMINAL_PROMPT.  Used by run_git_command() to ensure every
    subprocess git call skips /etc/gitconfig and never prompts
    interactively, regardless of whether an isolate_git() context is
    active.
    """
    return {**os.environ, **_GIT_ISOLATION_ENV}


@contextmanager
def isolate_git(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Isolate git from system config and provide default user config.

    Sets GIT_CONFIG_NOSYSTEM to skip /etc/gitconfig, GIT_TERMINAL_PROMPT to
    prevent interactive credential prompts, and (over)writes a .gitconfig in
    the fake HOME (set by isolate_home) with default user info,
    ``init.defaultBranch``, and ``safe.directory = *``. The .gitconfig is
    always rewritten -- isolate_home() also writes a minimal [safe]-only
    .gitconfig, so overwriting here ensures this function's richer contents
    win regardless of fixture call order.

    ``isolate_home()`` MUST have been called first. This function unconditionally
    overwrites ``Path.home() / ".gitconfig"``, so without HOME redirection it
    would clobber the developer's real ``~/.gitconfig``. The contract is
    enforced via ``assert_home_is_temp_directory()`` -- a misuse raises an
    AssertionError before any write happens.

    Tests that create git repos should use a subdirectory of tmp_path rather
    than tmp_path itself, so that .gitconfig does not appear as an untracked
    file in ``git status --porcelain``.
    """
    # Safety check before the unconditional .gitconfig overwrite below:
    # refuse to run if HOME is not in a temp directory, so a caller who
    # forgets to run isolate_home() first cannot wipe the real ~/.gitconfig.
    assert_home_is_temp_directory()

    for key, value in _GIT_ISOLATION_ENV.items():
        monkeypatch.setenv(key, value)

    # Overwrite the minimal .gitconfig isolate_home() wrote with the richer
    # [user] + [init] + [safe] config this function promises. safe.directory='*'
    # is load-bearing for release tests: they run as root against /code/mngr
    # in the offload sandbox, and the image-time /root/.gitconfig exemption is
    # invisible once isolate_home() points HOME at a tmp dir.
    gitconfig = Path.home() / ".gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test User\n\temail = test@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
        "[safe]\n\tdirectory = *\n"
    )

    yield


def assert_home_is_temp_directory() -> None:
    """Assert that Path.home() is in a temp directory.

    This safety check prevents tests from accidentally modifying the real home
    directory. Should be called before any operation that writes to ~/.

    Raises AssertionError if HOME is not in a recognized temp directory.
    """
    actual_home = Path.home()
    actual_home_str = str(actual_home)
    # pytest's tmp_path uses /tmp on Linux, /var/folders or /private/var on macOS.
    # /private/tmp is also valid: when TMPDIR points into /tmp (e.g. a /tmp/<runner> sandbox),
    # macOS realpath-resolves the /tmp -> /private/tmp symlink, so tmp_path lands under /private/tmp.
    if not (
        actual_home_str.startswith("/tmp")
        or actual_home_str.startswith("/private/tmp")
        or actual_home_str.startswith("/var/folders")
        or actual_home_str.startswith("/private/var")
    ):
        raise AssertionError(
            f"Path.home() returned {actual_home}, which is not in a temp directory. "
            "Tests may be operating on real home directory! "
            "Ensure setup_test_mngr_env autouse fixture has run before this call."
        )


def setup_mngr_test_environment(
    home_dir: Path,
    host_dir: Path,
    prefix: str,
    root_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core environment setup shared by all setup_test_mngr_env fixtures.

    This is the single source of truth for mngr test environment isolation.
    All setup_test_mngr_env fixture definitions (in mngr/conftest.py,
    plugin_testing.py, and plugin-specific overrides like mngr_modal/conftest.py)
    should delegate to this function rather than duplicating the setup logic.

    Callers that need additional env vars (e.g. Modal tokens) should set them
    before calling this function, since isolate_home() overrides HOME.
    """
    isolate_home(home_dir, monkeypatch)
    monkeypatch.setenv("MNGR_HOST_DIR", str(host_dir))
    monkeypatch.setenv("MNGR_PREFIX", prefix)
    monkeypatch.setenv("MNGR_ROOT_NAME", root_name)
    monkeypatch.delenv("MNGR_PROJECT_CONFIG_DIR", raising=False)

    # Unison derives its config directory from $HOME. Since we override HOME
    # above, unison tries to create its config dir inside the temp home, which
    # fails because the expected parent directories don't exist. The UNISON
    # env var overrides this to a path we control.
    unison_dir = home_dir / ".unison"
    unison_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("UNISON", str(unison_dir))

    # Prevent uv from hitting the network or doing unnecessary work during
    # tests. UV_OFFLINE stops network requests (uv tool run was checking for
    # updates, causing ~10s delays on Modal). UV_FROZEN prevents uv.lock
    # updates and the filesystem scan that goes with them.
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_FROZEN", "1")

    # Safety check: verify Path.home() is in a temp directory.
    # If this fails, tests could accidentally modify the real home directory.
    assert_home_is_temp_directory()


@contextmanager
def capture_log_warnings() -> Generator[list[str], None, None]:
    """Capture loguru warning messages, yielding the list they accumulate in.

    Core logic shared by all log_warnings fixtures (in mngr/conftest.py and
    plugin_testing.py). This is the single source of truth so the fixtures stay
    thin delegation wrappers rather than duplicating the handler bookkeeping.

    Tolerates handler removal during the test (e.g. setup_logging() calls
    logger.remove() which clears all handlers, so the handler we added may no
    longer exist by the time teardown runs).
    """
    messages: list[str] = []
    handler_id = logger.add(lambda msg: messages.append(msg.record["message"]), level="WARNING", format="{message}")
    try:
        yield messages
    finally:
        try:
            logger.remove(handler_id)
        except ValueError:
            pass


def get_subprocess_test_env(
    root_name: str = "mngr-test",
    prefix: str | None = None,
    host_dir: Path | None = None,
) -> dict[str, str]:
    """Get environment variables for subprocess calls that prevent loading project config.

    Sets MNGR_ROOT_NAME to a value that doesn't have a corresponding config directory,
    preventing subprocess tests from picking up .mngr/settings.toml which might have
    settings like extra_window that would interfere with tests.

    The root_name parameter defaults to "mngr-test" but can be set to a descriptive
    name for your test category (e.g., "mngr-acceptance-test", "mngr-release-test").

    The prefix parameter, if provided, sets MNGR_PREFIX to a unique value. This is
    important for Modal tests to ensure each test gets its own environment.

    The host_dir parameter, if provided, sets MNGR_HOST_DIR to a unique directory.
    This is important for isolating the user_id file between tests.

    Returns a copy of os.environ with the specified environment variables set.
    """
    env = os.environ.copy()
    env["MNGR_ROOT_NAME"] = root_name
    if prefix is not None:
        env["MNGR_PREFIX"] = prefix
    if host_dir is not None:
        env["MNGR_HOST_DIR"] = str(host_dir)
    return env


def _get_test_verbose_level() -> int:
    """Read the test verbosity level from the MNGR_TEST_VERBOSE env var.

    Returns the number of -v flags to inject (0, 1, or 2).
    Reads from the *current* process environment, not the subprocess env.
    """
    raw = os.environ.get("MNGR_TEST_VERBOSE", "0")
    try:
        return max(0, min(int(raw), 2))
    except ValueError:
        return 0


def run_mngr_subprocess(
    *args: str,
    timeout: float = 120,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    verbose: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a mngr CLI command via subprocess, streaming output with a prefix.

    Output from the subprocess is printed to the test's stdout/stderr in
    real-time, prefixed with the mngr command name so it is easy to
    distinguish from the outer test output.  The full stdout and stderr
    are still captured and returned in the CompletedProcess.

    The verbose parameter controls how many -v flags are injected into the
    mngr command. If None (the default), the value is read from the
    MNGR_TEST_VERBOSE environment variable (0, 1, or 2).
    """
    if verbose is None:
        verbose = _get_test_verbose_level()

    # Inject verbose flags after the subcommand name (click requires
    # options to follow their command, not the top-level group).
    args_list = list(args)
    verbose_flags = ["-v"] * verbose
    first_positional_idx = next(
        (i for i, a in enumerate(args_list) if not a.startswith("-")),
        0,
    )
    # Insert after the first positional arg (the subcommand name)
    insert_at = first_positional_idx + 1
    for i, flag in enumerate(verbose_flags):
        args_list.insert(insert_at + i, flag)
    cmd = ["uv", "run", "mngr", *args_list]

    # Determine a short label for the prefix from the first non-flag arg
    command_label = next((a for a in args if not a.startswith("-")), "mngr")
    prefix = f"[mngr {command_label}] "

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=cwd,
    )

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    deadline = time.monotonic() + timeout

    # Map file objects to their stream name for the select loop.
    # We track the IO objects separately from the selector to avoid
    # type narrowing issues with SelectorKey.fileobj.
    streams: dict[int, tuple[IO[str], str]] = {}
    sel = selectors.DefaultSelector()
    if proc.stdout is not None:
        sel.register(proc.stdout, selectors.EVENT_READ)
        streams[proc.stdout.fileno()] = (proc.stdout, "stdout")
    if proc.stderr is not None:
        sel.register(proc.stderr, selectors.EVENT_READ)
        streams[proc.stderr.fileno()] = (proc.stderr, "stderr")

    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait()
                raise subprocess.TimeoutExpired(cmd, timeout)
            ready = sel.select(timeout=min(0.1, remaining))
            for key, _ in ready:
                fd = key.fd
                stream_io, stream_name = streams[fd]
                line = stream_io.readline()
                if not line:
                    sel.unregister(key.fileobj)
                    continue
                if stream_name == "stdout":
                    stdout_lines.append(line)
                else:
                    stderr_lines.append(line)
                sys.stderr.write(f"{prefix}{line}")
                sys.stderr.flush()
    finally:
        sel.close()

    remaining = deadline - time.monotonic()
    try:
        proc.wait(timeout=max(0, remaining))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise subprocess.TimeoutExpired(cmd, timeout) from None

    return subprocess.CompletedProcess(
        args=cmd,
        returncode=proc.returncode,
        stdout="".join(stdout_lines),
        stderr="".join(stderr_lines),
    )


_TMUX_CLEANUP_SUBPROCESS_TIMEOUT_SECONDS: float = 5.0


def _get_descendant_pids(pid: str) -> list[str]:
    """Recursively get all descendant PIDs of a given process.

    Note: This is the test-cleanup counterpart of Host._collect_session_pids in host.py
    but uses subprocess directly instead of host.execute_command, since this is used for
    test cleanup outside of Host (e.g., in fixtures and context managers). The Host
    version goes through pyinfra which supports both local and SSH execution.

    The whole walk shares one deadline, for the reason given on
    :func:`_run_with_timeout`: this runs inside the caller's ``pytest-timeout``
    window, so an unbounded ``pgrep`` here stalls the test itself. A per-call
    timeout would not be enough, because the walk recurses once per descendant
    and each call would get a fresh budget. Running out returns the PIDs found
    so far, which is what cleanup wants: signalling most of the tree beats
    signalling none of it.
    """
    return _get_descendant_pids_before(pid, time.monotonic() + _TMUX_CLEANUP_SUBPROCESS_TIMEOUT_SECONDS)


def _get_descendant_pids_before(pid: str, deadline: float) -> list[str]:
    """Collect ``pid``'s descendants, giving up on whatever is left at ``deadline``."""
    remaining_seconds = deadline - time.monotonic()
    if remaining_seconds <= 0:
        return []
    try:
        result = subprocess.run(
            ["pgrep", "-P", pid],
            capture_output=True,
            text=True,
            timeout=remaining_seconds,
        )
    except subprocess.TimeoutExpired:
        return []
    descendants: list[str] = []
    if result.returncode == 0 and result.stdout.strip():
        for child_pid in result.stdout.strip().split("\n"):
            if child_pid:
                descendants.append(child_pid)
                descendants.extend(_get_descendant_pids_before(child_pid, deadline))
    return descendants


def _run_with_timeout(*args: str) -> "subprocess.CompletedProcess[bytes]":
    """Run a subprocess command with a hard timeout, swallowing TimeoutExpired.

    Test cleanup runs inside the test's ``pytest-timeout`` window (because
    ``timeout_func_only = true`` counts ``ExitStack`` teardown as test-body
    time). A hung ``tmux`` or ``pkill`` here would block the test indefinitely
    -- even though the next cleanup steps (SIGTERM/SIGKILL via os.kill) do
    not depend on the previous tmux call having returned. Capping every
    subprocess.run lets cleanup keep making forward progress instead of
    stalling on a single stuck step.
    """
    try:
        return subprocess.run(
            list(args),
            capture_output=True,
            timeout=_TMUX_CLEANUP_SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # Empty placeholder so callers checking returncode don't crash.
        return subprocess.CompletedProcess(args=list(args), returncode=-1)


def cleanup_tmux_session(session_name: str) -> None:
    """Clean up a tmux session, all its processes, and any associated activity monitors.

    Note: This mirrors the kill logic in Host.stop_agents (host.py) but uses subprocess
    directly instead of host.execute_command. The Host version goes through pyinfra to
    support both local and SSH execution, while this version is used for test cleanup
    in fixtures and context managers that don't have a Host instance.

    This does a thorough cleanup:
    1. Collects all pane PIDs and their descendant process trees
    2. Sends SIGTERM to all collected processes
    3. Kills the tmux session itself
    4. Sends SIGKILL to any processes that survived
    5. Kills any orphaned activity monitors for this session

    Every ``subprocess.run`` is bounded by ``_TMUX_CLEANUP_SUBPROCESS_TIMEOUT_SECONDS``;
    a hung ``tmux`` step can't block the rest of the cleanup.
    """
    # Collect all pane PIDs and their descendants before killing the session.
    # Guard with has-session first: list-panes -s does not honor the = exact-match
    # prefix (cmd-find.c quirk), so without the guard a bare-name list-panes -s
    # would silently misroute when this session is gone.
    has_result = _run_with_timeout("tmux", "has-session", "-t", f"={session_name}")
    all_pids: list[str] = []
    if has_result.returncode == 0:
        # Session exists -- safe to list panes (no risk of prefix-matching a different session).
        # Use -s to list panes across ALL windows in the session, not just the current window.
        result = _run_with_timeout("tmux", "list-panes", "-s", "-t", session_name, "-F", "#{pane_pid}")
        pane_pid_lines = result.stdout.decode().strip() if result.returncode == 0 else ""
        if pane_pid_lines:
            for pane_pid in pane_pid_lines.split("\n"):
                if pane_pid:
                    all_pids.append(pane_pid)
                    all_pids.extend(_get_descendant_pids(pane_pid))

    # SIGTERM all processes
    for pid in all_pids:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, ValueError):
            pass

    # Kill the tmux session (sends SIGHUP to remaining pane processes)
    _run_with_timeout("tmux", "kill-session", "-t", f"={session_name}")

    # SIGKILL any survivors
    for pid in all_pids:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass

    # Kill any orphaned activity monitors for this session (started with nohup, detached).
    # The monitor runs `tmux list-panes -t =<session>:agent ...` (see
    # _build_start_agent_shell_command, which routes the target through
    # TmuxWindowTarget against the default primary window name "agent"). Anchoring
    # the pkill substring on the full `=<session>:agent` form both keeps the match
    # working (the bare `<session>` form is no longer in the command line) and
    # avoids prefix-collision: a sibling session would appear as
    # `=<session>-sibling:agent`, which contains `<session>` but not
    # `<session>:agent`, so its monitor will not be killed by accident.
    _run_with_timeout("pkill", "-9", "-f", f"list-panes -t ={session_name}:agent")


def shadow_program_on_path(
    monkeypatch: pytest.MonkeyPatch,
    shim_dir: Path,
    program: str,
    # Shell run in place of the program; "$REAL" names the real program and "$@" its arguments.
    shim_body: str,
) -> None:
    """Put a shell script ahead of ``program`` on PATH, e.g. to make a loaded host's tmux or ps slow or fail.

    Only processes started after this call (with the patched environment) see the shim, so set
    up whatever the test needs from the real program first.
    """
    real_program = shutil.which(program)
    assert real_program is not None, f"{program} is not installed"
    shim_dir.mkdir(parents=True, exist_ok=True)
    write_executable_script(shim_dir / program, f"#!/bin/sh\nREAL={shlex.quote(real_program)}\n{shim_body}\n")
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")


@contextmanager
def tmux_session_cleanup(session_name: str) -> Generator[None, None, None]:
    """Context manager that cleans up a tmux session and all its processes on exit."""
    try:
        yield
    finally:
        cleanup_tmux_session(session_name)


@contextmanager
def mngr_agent_cleanup(
    agent_name: str,
    *,
    env: dict[str, str] | None = None,
    disable_plugins: Sequence[str] = (),
) -> Generator[None, None, None]:
    """Context manager that destroys a mngr agent on exit (via subprocess)."""
    try:
        yield
    finally:
        args = ["destroy", agent_name, "--force"]
        for plugin in disable_plugins:
            args.extend(["--disable-plugin", plugin])
        run_mngr_subprocess(*args, env=env)


def capture_tmux_pane_contents(target: TmuxWindowTarget) -> str:
    """Capture the contents of a tmux pane via local subprocess.

    This is the local-only variant for test code that doesn't have a host object.
    For the host-based version (works over SSH), use
    imbue.mngr.hosts.tmux.capture_tmux_pane_content.

    The :class:`TmuxWindowTarget` argument mirrors the host-version signature so
    callers that already hold a structured target can pass it through without
    deconstructing.
    """
    result = subprocess.run(
        shlex.split(build_tmux_capture_pane_command(target)),
        capture_output=True,
        text=True,
    )
    return result.stdout


_SEND_KEYS_TIMEOUT_SECONDS: Final[float] = 30.0


def agent_primary_window_target(env: Mapping[str, str], agent_name: str) -> TmuxWindowTarget:
    """The tmux target of the primary window of the agent ``agent_name`` created under ``env``."""
    return TmuxWindowTarget(session_name=f"{env['MNGR_PREFIX']}{agent_name}")


def send_tmux_keys_to_agent(env: Mapping[str, str], agent_name: str, *key_args: str) -> None:
    """Run ``tmux send-keys <key_args>`` on the primary window of the agent ``agent_name`` created under ``env``."""
    target = agent_primary_window_target(env, agent_name)
    subprocess.run(
        ["tmux", "send-keys", "-t", *shlex.split(target.as_shell_arg()), *key_args],
        env=dict(env),
        check=True,
        timeout=_SEND_KEYS_TIMEOUT_SECONDS,
    )


def wait_for_agent_session(session_name: str, timeout: float = 15.0) -> None:
    """Wait for an agent's tmux session to appear.

    Use this after creating an agent with --no-connect in tests that invoke
    the CLI via subprocess (where the session may take a moment to register).
    """
    wait_for(
        lambda: tmux_session_exists(session_name),
        timeout=timeout,
        error_message=f"Expected tmux session {session_name} to exist",
    )


def tmux_session_exists(session_name: str) -> bool:
    """Check if a tmux session exists."""
    result = subprocess.run(
        ["tmux", "has-session", "-t", f"={session_name}"],
        capture_output=True,
    )
    return result.returncode == 0


def read_tmux_pane_pid(session_name: str) -> str:
    """The pid of the process running in the session's pane, which changes when the session is restarted."""
    return subprocess.run(
        ["tmux", "list-panes", "-t", f"={session_name}:", "-F", "#{pane_pid}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@contextmanager
def renamed_tmux_session() -> Generator[tuple[str, str, str], None, None]:
    """Create a tmux session, rename it, and yield ``(old_name, new_name, pane_id)``.

    ``pane_id`` is the session's pane (``%N``), i.e. what ``$TMUX_PANE`` holds for a
    process launched in it. The session is killed on exit. As with a real rename, the
    new name does not extend the old one: tmux would otherwise prefix-match an
    unanchored old-name target onto the renamed session and hide a stale-name failure.
    """
    old_name = f"mngr-renamed-from-{get_short_random_string()}"
    new_name = f"mngr-renamed-to-{get_short_random_string()}"
    subprocess.run(["tmux", "new-session", "-d", "-s", old_name, "sleep", "48217"], check=True)
    try:
        subprocess.run(["tmux", "rename-session", "-t", f"={old_name}", new_name], check=True)
        pane_id = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"={new_name}:", "#{pane_id}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        yield (old_name, new_name, pane_id)
    finally:
        subprocess.run(["tmux", "kill-session", "-t", f"={new_name}"], check=False)


@contextmanager
def terminal_tmux_server(command: Sequence[str], width: int, height: int) -> Generator[str, None, None]:
    """Run ``command`` in a ``width`` x ``height`` session named ``terminal`` on a tmux server of its own.

    The session stands in for the user's terminal (e.g. one running ``tmux attach`` or the
    ``mngr connect`` SSH wrapper). A single-element ``command`` is run through the shell, as
    tmux does for ``new-session``. Yields the server's socket name (for ``tmux -L``); the
    session is killed on exit.
    """
    terminal_socket = f"terminal-{uuid4().hex}"
    subprocess.run(
        ["tmux", "-L", terminal_socket, "new-session", "-d", "-s", "terminal", "-x", str(width), "-y", str(height)]
        + list(command),
        check=True,
    )
    try:
        yield terminal_socket
    finally:
        subprocess.run(["tmux", "-L", terminal_socket, "kill-session", "-t", "=terminal"], check=False)


def create_background_tasks_state_dir(state_dir: Path) -> Path:
    """Lay out the minimal ``MNGR_AGENT_STATE_DIR`` a plugin's background-tasks supervisor needs.

    The supervisors source ``commands/mngr_log.sh`` and write under ``activity/``,
    ``events/`` and ``logs/``; no child scripts are installed, so the supervisor runs
    only its own poll loop.
    """
    (state_dir / "commands").mkdir(parents=True)
    (state_dir / "activity").mkdir()
    (state_dir / "events").mkdir()
    (state_dir / "logs").mkdir()
    log_lib = importlib.resources.files(_mngr_resources) / "mngr_log.sh"
    with importlib.resources.as_file(log_lib) as src:
        shutil.copy(src, state_dir / "commands" / "mngr_log.sh")
    return state_dir


def install_background_task_library(state_dir: Path) -> None:
    """Install the shared background task record library into the agent's ``commands/``."""
    library = importlib.resources.files(_mngr_resources) / "mngr_background_task_lib.sh"
    (state_dir / "commands" / "mngr_background_task_lib.sh").write_text(library.read_text())


_STALE_AGENT_ACTIVITY_AGE_SECONDS: Final[int] = 3600


def write_stale_agent_activity(state_dir: Path) -> Path:
    """Write the agent's ``activity/agent`` with an mtime an hour in the past, and return its path."""
    activity_path = state_dir / "activity" / "agent"
    activity_path.write_text('{"time": 0, "source": "activity_updater"}')
    stale_time = time.time() - _STALE_AGENT_ACTIVITY_AGE_SECONDS
    os.utime(activity_path, (stale_time, stale_time))
    return activity_path


def build_background_tasks_supervisor_env(state_dir: Path, pane_id: str | None) -> dict[str, str]:
    """Build the minimal environment a background-tasks supervisor runs with, under a fresh agent id.

    ``pane_id`` becomes ``TMUX_PANE`` (as tmux sets it inside the agent's pane); ``None``
    models a launch from outside the pane. ``TMUX_TMPDIR`` routes tmux to the test's
    isolated server.
    """
    env = {
        "PATH": os.environ["PATH"],
        "TMUX_TMPDIR": os.environ["TMUX_TMPDIR"],
        "MNGR_AGENT_STATE_DIR": str(state_dir),
        "MNGR_AGENT_ID": f"agent-{uuid4().hex}",
    }
    if pane_id is not None:
        env["TMUX_PANE"] = pane_id
    return env


def _list_sleep_children(pid: int) -> list[int]:
    result = subprocess.run(["pgrep", "-P", str(pid), "-x", "sleep"], capture_output=True, text=True)
    return [int(line) for line in result.stdout.split()]


def is_background_tasks_supervisor_polling(process: subprocess.Popen[str], timeout: float = 10.0) -> bool:
    """Return whether a background-tasks supervisor reaches its poll loop before exiting.

    Every supervisor ends each poll-loop iteration in ``sleep``, so a ``sleep`` child
    is proof the loop's session-liveness check passed; a supervisor that decided the
    session is gone exits instead.
    """
    poll_until(
        lambda: process.poll() is not None or len(_list_sleep_children(process.pid)) > 0,
        timeout=timeout,
    )
    return process.poll() is None and len(_list_sleep_children(process.pid)) > 0


@contextmanager
def running_background_tasks_supervisor(
    script_path: Path, args: Sequence[str], env: dict[str, str]
) -> Generator[subprocess.Popen[str], None, None]:
    """Run a background-tasks supervisor script, stopping it (and its poll ``sleep``) on exit.

    SIGTERM ends the supervisor (running its EXIT trap, which removes its pidfile) but
    orphans the ``sleep`` it was waiting on, so that ``sleep`` is killed separately.
    """
    process = subprocess.Popen(
        ["bash", str(script_path), *args],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            sleep_pids = _list_sleep_children(process.pid)
            process.terminate()
            process.wait(timeout=10)
            for sleep_pid in sleep_pids:
                try:
                    os.kill(sleep_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


# A process group being stopped normally empties at once; this only caps the wait if
# something is badly wrong.
_PROCESS_GROUP_EXIT_TIMEOUT_SECONDS: Final[float] = 15.0
_PROCESS_GROUP_REKILL_INTERVAL_SECONDS: Final[float] = 0.1


@contextmanager
def running_in_own_process_group(
    command: Sequence[str], env: Mapping[str, str], stdout: int
) -> Generator[subprocess.Popen[bytes], None, None]:
    """Run ``command`` as the leader of a new process group; on exit, nothing in the group is left running.

    Every process in the group inherits the write end of a liveness pipe that nothing
    writes to, so the read end reaches EOF exactly when the last of them has exited.
    """
    liveness_read_fd, liveness_write_fd = os.pipe()
    process = subprocess.Popen(command, stdout=stdout, env=env, start_new_session=True, pass_fds=(liveness_write_fd,))
    os.close(liveness_write_fd)
    try:
        yield process
    finally:
        _kill_process_group_until_empty(process=process, liveness_read_fd=liveness_read_fd)
        os.close(liveness_read_fd)


def _kill_process_group_until_empty(process: subprocess.Popen[bytes], liveness_read_fd: int) -> None:
    """SIGKILL the leader's process group until the liveness pipe reaches EOF, then reap the leader.

    One kill is not enough: gVisor admits a child forked during ``killpg`` into the group
    after the signal went out, so that child never receives it. Reaping the leader waits
    until the group is empty because the leader's pid is the group id, and once reaped it
    can be reused by an unrelated group that the next kill would hit.
    """
    deadline = time.monotonic() + _PROCESS_GROUP_EXIT_TIMEOUT_SECONDS
    while not _is_group_empty_after_sigkill(process_group_id=process.pid, liveness_read_fd=liveness_read_fd):
        assert time.monotonic() < deadline, (
            f"process group {process.pid} still has live members after repeated SIGKILLs"
        )
    process.wait(timeout=_PROCESS_GROUP_EXIT_TIMEOUT_SECONDS)


def _is_group_empty_after_sigkill(process_group_id: int, liveness_read_fd: int) -> bool:
    """SIGKILL the group, then report whether its liveness pipe reaches EOF within one re-kill interval."""
    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except PermissionError:
        # macOS refuses to signal a group whose only member is the unreaped leader.
        pass
    readable, _, _ = select.select([liveness_read_fd], [], [], _PROCESS_GROUP_REKILL_INTERVAL_SECONDS)
    return bool(readable)


def create_test_agent_via_cli(
    cli_runner: CliRunner,
    temp_work_dir: Path,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
    agent_name: str,
    command: str,
) -> str:
    """Create a test agent via the CLI and return the session name.

    Uses the ``command`` agent type and passes ``command`` after ``--``
    (typically ``"sleep <N>"`` with a pinned per-test value so leaked
    processes grep back to the test). Used by integration tests that just
    need an existing agent to operate on (e.g., clone, migrate, destroy).

    The caller should wrap this call inside a tmux_session_cleanup context
    manager to ensure the session is cleaned up even if assertions fail.
    """
    return create_test_agent_of_type_via_cli(
        cli_runner, temp_work_dir, mngr_test_prefix, plugin_manager, agent_name, "command", command
    )


def create_test_agent_of_type_via_cli(
    cli_runner: CliRunner,
    temp_work_dir: Path,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
    agent_name: str,
    # A registered agent type whose class launches the command given after ``--``.
    agent_type: str,
    command: str,
) -> str:
    """Create a test agent of ``agent_type`` via the CLI, running ``command``, and return its tmux session name."""
    session_name = f"{mngr_test_prefix}{agent_name}"

    create_result = cli_runner.invoke(
        create_command,
        [
            "--name",
            agent_name,
            "--type",
            agent_type,
            "--source",
            str(temp_work_dir),
            "--transfer=none",
            "--no-connect",
            "--no-ensure-clean",
            "--",
            *shlex.split(command),
        ],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert create_result.exit_code == 0, f"Create source failed with: {create_result.output}"

    # Wait for the tmux session to appear
    wait_for(
        lambda: tmux_session_exists(session_name),
        timeout=15.0,
        error_message=f"Expected source session {session_name} to exist",
    )

    return session_name


HostSubclassT = TypeVar("HostSubclassT", bound=Host)


def make_local_host_of_class(
    local_provider: LocalProviderInstance,
    host_class: type[HostSubclassT],
    **extra_fields: Any,
) -> HostSubclassT:
    """Build a ``Host`` subclass instance standing in for the local provider's real host.

    The instance shares the real host's id, name, and local connector, so anything the
    subclass does not override (file reads and writes, agent discovery) still hits the
    real temp host dir. ``extra_fields`` are the subclass's own pydantic fields.
    """
    real_host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(real_host, Host)
    return host_class(
        id=real_host.id,
        host_name=real_host.host_name,
        connector=real_host.connector,
        provider_instance=local_provider,
        mngr_ctx=local_provider.mngr_ctx,
        **extra_fields,
    )


def record_host_name(host: Host, name: str) -> None:
    """Stamp the host record's name the way the provider that built a host dir does."""
    recorded = host.get_certified_data()
    host.set_certified_data(recorded.model_copy_update(to_update(recorded.field_ref().host_name, name)))


def make_local_provider(
    host_dir: Path,
    config: MngrConfig,
    name: str = "local",
    profile_dir: Path | None = None,
) -> LocalProviderInstance:
    """Create a LocalProviderInstance with the given host_dir and config.

    If profile_dir is not provided, a new one is created. To share state between
    multiple provider instances, pass the same profile_dir to each call.

    The host_dir is used directly as the host directory (e.g. ~/.mngr/).
    """
    pm = pluggy.PluginManager("mngr")
    # Create a profile directory in the host_dir if not provided
    if profile_dir is None:
        profile_dir = host_dir / PROFILES_DIRNAME / uuid4().hex
    profile_dir.mkdir(parents=True, exist_ok=True)
    mngr_ctx = MngrContext(config=config, pm=pm, profile_dir=profile_dir)

    return LocalProviderInstance(
        name=ProviderInstanceName(name),
        host_dir=host_dir,
        mngr_ctx=mngr_ctx,
    )


def make_mngr_ctx(
    config: MngrConfig,
    pm: pluggy.PluginManager,
    profile_dir: Path,
    *,
    is_interactive: bool = False,
    is_auto_approve: bool = False,
    concurrency_group: ConcurrencyGroup,
) -> MngrContext:
    """Create a MngrContext with the given parameters.

    Use this directly in tests that need non-default settings (e.g., interactive mode).
    Most tests should use the temp_mngr_ctx fixture instead.
    """
    return MngrContext(
        config=config,
        pm=pm,
        profile_dir=profile_dir,
        is_interactive=is_interactive,
        is_auto_approve=is_auto_approve,
        concurrency_group=concurrency_group,
    )


def make_ctx_with_plugins(
    mngr_ctx: MngrContext,
    plugins: Sequence[object],
    *,
    load_backends: bool = False,
) -> MngrContext:
    """Create a MngrContext with a fresh plugin manager and the given plugins registered.

    Use this when a test needs to inject custom hookimpl plugins (e.g., to test
    hook error paths or modify hook behavior) without affecting the shared
    plugin_manager fixture.

    If load_backends is True, also loads the local provider backend into the PM.
    """
    pm = pluggy.PluginManager("mngr")
    pm.add_hookspecs(hookspecs)
    if load_backends:
        load_local_backend_only(pm)
    for plugin in plugins:
        pm.register(plugin)
    return mngr_ctx.model_copy_update(to_update(mngr_ctx.field_ref().pm, pm))


def get_cleanup_failures(operation: Callable[[], None]) -> list[CleanupFailure]:
    """Run a best-effort cleanup operation and return its real failures as a list.

    Cleanup operations (``Host.destroy_agent``, ``Host.stop_agents``,
    ``ProviderInstance.destroy_host``) raise ``CleanupFailedGroup`` when they leave real
    resources behind and return normally when they don't. This helper lets a test assert on
    the aggregated failures uniformly: an empty list means the operation completed cleanly,
    a non-empty list holds the failures the operation would otherwise have surfaced.
    """
    try:
        operation()
    except CleanupFailedGroup as group:
        return list(group.failures)
    return []


def make_test_agent_details(
    name: str = "test-agent",
    state: AgentLifecycleState = AgentLifecycleState.RUNNING,
    create_time: datetime | None = None,
    initial_branch: str | None = None,
    snapshots: list[SnapshotInfo] | None = None,
    host_plugin: dict | None = None,
    host_tags: dict[str, str] | None = None,
    labels: dict[str, str] | None = None,
    plugin: dict | None = None,
    host_id: HostId | None = None,
    provider_name: ProviderInstanceName | None = None,
    ssh: SSHInfo | None = None,
    host_state: HostState = HostState.RUNNING,
    pid: int | None = None,
    user_activity_time: datetime | None = None,
    idle_seconds: float | None = None,
    resource: HostResources | None = None,
    published_endpoints: Sequence[PublishedEndpoint] = (),
    background_tasks: Sequence[BackgroundTask] = (),
    turn_end: TurnEnd | None = None,
) -> AgentDetails:
    """Create a real AgentDetails for testing.

    Shared helper used across test files to avoid duplicating AgentDetails
    construction logic. Accepts optional overrides for commonly varied fields.
    """
    host_details = HostDetails(
        id=host_id or HostId.generate(),
        name="test-host",
        provider_name=provider_name or ProviderInstanceName("local"),
        snapshots=snapshots or [],
        state=host_state,
        plugin=host_plugin or {},
        tags=host_tags or {},
        ssh=ssh,
        published_endpoints=list(published_endpoints),
        resource=resource,
    )
    return AgentDetails(
        id=AgentId.generate(),
        name=AgentName(name),
        type="generic",
        command=CommandString("sleep 100"),
        work_dir=Path("/tmp/test"),
        initial_branch=initial_branch,
        create_time=create_time or datetime.now(timezone.utc),
        start_on_boot=False,
        state=state,
        pid=pid,
        background_tasks=tuple(background_tasks),
        turn_end=turn_end,
        user_activity_time=user_activity_time,
        idle_seconds=idle_seconds,
        labels=labels or {},
        plugin=plugin or {},
        host=host_details,
    )


def make_agent_row_with_retired_leases_key(agent: AgentDetails, leases: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """The agent's JSON row with a `leases` key in place of `background_tasks`."""
    row = agent.model_dump(mode="json")
    del row["background_tasks"]
    return {**row, "leases": list(leases)}


def get_short_random_string() -> str:
    return uuid4().hex[:8]


# Writes the caller's message to stderr and exits 255 for its first N invocations, then
# succeeds, counting every invocation in a file. Lets a test drive a retrying runner with
# a real subprocess and a real non-zero exit rather than a stand-in for one.
_COUNTING_COMMAND_SCRIPT: Final[str] = """\
attempt_file="$1"
failure_count="$2"
message="$3"
attempt=$(cat "$attempt_file")
echo "$((attempt + 1))" > "$attempt_file"
if [ "$attempt" -lt "$failure_count" ]; then
  printf '%s\\n' "$message" >&2
  exit 255
fi
exit 0
"""


def make_command_failing_n_times(
    tmp_path: Path,
    failure_count: int,
    stderr_message: str,
) -> tuple[list[str], Path]:
    """A shell command failing with ``stderr_message`` that many times, and the file counting its runs."""
    script_path = tmp_path / f"counting-{uuid4().hex}.sh"
    script_path.write_text(_COUNTING_COMMAND_SCRIPT)
    attempt_file = tmp_path / f"attempts-{uuid4().hex}.txt"
    attempt_file.write_text("0")
    command = ["sh", str(script_path), str(attempt_file), str(failure_count), stderr_message]
    return command, attempt_file


# Stack of opt-out frames for the autouse "no unexpected loguru warnings"
# check. Each frame is either None (allow any warning) or a compiled regex
# (allow only warnings whose message matches it; non-matching ones still fail
# the test). The top frame governs. capture_loguru and allow_warnings push
# frames; the autouse fixture in conftest.py pushes a frame when the test
# carries ``@pytest.mark.allow_warnings``. This name is public because the
# project conftest reads/mutates it as well as this module.
WARNINGS_ALLOWED_STACK: list[re.Pattern[str] | None] = []


@contextmanager
def allow_warnings(match: str | None = None) -> Generator[None, None, None]:
    """Suppress the autouse "no unexpected loguru warnings" check inside this scope.

    The autouse fixture in libs/mngr/conftest.py fails any test that emits a
    loguru WARNING-level (or higher) record. Wrap code that intentionally emits
    such records in this context manager. For whole-test opt-out use
    ``@pytest.mark.allow_warnings`` (optionally ``@pytest.mark.allow_warnings(match=...)``).

    If ``match`` is given, only warning messages whose text matches the regex
    (via ``re.search``) are allowed; non-matching warnings still fail the test.
    """
    pattern = re.compile(match) if match is not None else None
    WARNINGS_ALLOWED_STACK.append(pattern)
    try:
        yield
    finally:
        WARNINGS_ALLOWED_STACK.pop()


@contextmanager
def capture_loguru(level: str = "WARNING") -> Generator[StringIO, None, None]:
    """Capture loguru output at the given level into a StringIO buffer.

    Loguru's handlers don't follow CliRunner's sys.stderr replacement, so
    tests that need to verify logged messages should use this context manager
    instead of checking result.output.

    Implicitly opts out of the autouse "no unexpected loguru warnings" check
    while the context is active, since tests using ``capture_loguru`` are
    inspecting warnings on purpose.
    """
    log_output = StringIO()
    sink_id = logger.add(log_output, level=level, format="{message}")
    try:
        with allow_warnings():
            yield log_output
    finally:
        logger.remove(sink_id)


def run_git_command(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a git command in the given directory with system config isolation.

    Uses _git_isolation_env() to set GIT_CONFIG_NOSYSTEM and
    GIT_TERMINAL_PROMPT, preventing reads of /etc/gitconfig and interactive
    prompts that can cause flakes under parallel execution.

    Raises an exception if the command fails.
    """
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=_git_isolation_env(),
    )
    if result.returncode != 0:
        raise MngrError(f"git {' '.join(args)} failed: {result.stderr}")
    return result


def git_output(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its stripped stdout."""
    return run_git_command(repo, *args).stdout.strip()


def commit_file(repo: Path, path: str, content: str, message: str) -> str:
    """Write ``content`` to ``path`` and commit it with ``message``; returns the new commit."""
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(content)
    run_git_command(repo, "add", "-A")
    run_git_command(repo, "commit", "-q", "-m", message)
    return git_output(repo, "rev-parse", "HEAD")


def init_git_repo(path: Path, initial_commit: bool = True) -> None:
    """Initialize a git repository with local git config.

    Creates the directory if it doesn't exist, initializes git with branch
    "main", and sets local user.email and user.name config.

    If initial_commit is True (the default), also creates a README.md and
    commits it.

    Self-contained: does not require any global gitconfig or the
    setup_git_config fixture. Subprocess calls use _git_isolation_env()
    to set GIT_CONFIG_NOSYSTEM and GIT_TERMINAL_PROMPT.
    """
    path.mkdir(parents=True, exist_ok=True)
    run_git_command(path, "init", "-b", "main")
    run_git_command(path, "config", "user.email", "test@example.com")
    run_git_command(path, "config", "user.name", "Test User")
    if initial_commit:
        (path / "README.md").write_text("Initial content")
        run_git_command(path, "add", "README.md")
        run_git_command(path, "commit", "-m", "Initial commit")


def get_stash_count(path: Path) -> int:
    """Get the number of stash entries in a git repository."""
    result = subprocess.run(
        ["git", "stash", "list"],
        cwd=path,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return 0
    lines = result.stdout.strip().split("\n")
    return len([line for line in lines if line])


def is_claude_installed() -> bool:
    """Check if the Claude Code CLI is installed and available on PATH."""
    return CLAUDE.is_available()


def write_executable_script(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` and mark the file executable (mode 0o755).

    Used by tests that need to drop a bash mock onto PATH (e.g. mocking
    ``uv`` / ``brew`` / ``sudo`` so we can exercise subprocess plumbing
    without invoking the real tool).
    """
    path.write_text(content)
    path.chmod(0o755)


def link_executables_on_path_except(bin_dir: Path, excluded_name: str) -> None:
    """Create ``bin_dir`` with a link to the first executable of each name on PATH, except ``excluded_name``."""
    bin_dir.mkdir()
    for path_dir in (Path(entry) for entry in os.environ["PATH"].split(os.pathsep) if entry):
        if not path_dir.is_dir():
            continue
        for executable in path_dir.iterdir():
            link = bin_dir / executable.name
            is_linked = (
                executable.name != excluded_name and os.path.isfile(executable) and os.access(executable, os.X_OK)
            )
            if is_linked and not os.path.lexists(link):
                link.symlink_to(executable)


def setup_claude_trust_config_for_subprocess(
    trusted_paths: list[Path],
    root_name: str = "mngr-acceptance-test",
) -> dict[str, str]:
    """Create a Claude trust config file and return env vars for subprocess tests.

    This creates ~/.claude.json (in the temp HOME set by setup_test_mngr_env autouse
    fixture) that marks the specified paths as trusted.

    Uses get_subprocess_test_env() as the base to ensure MNGR_ROOT_NAME is set,
    which prevents loading the project's .mngr/settings.toml. The env dict includes
    HOME from os.environ, which was set by the setup_test_mngr_env autouse fixture.

    Raises AssertionError if called before the autouse fixture has set HOME to a
    temp directory.
    """
    # Safety check: ensure we're writing to a temp directory, not the real home
    assert_home_is_temp_directory()

    claude_config: dict[str, object] = {
        "projects": {str(path): {"allowedTools": ["bash"], "hasTrustDialogAccepted": True} for path in trusted_paths},
        # Skip first-run prompts that block the TUI:
        # - hasCompletedOnboarding: skips theme picker
        # - numStartups: signals this isn't a first run
        # - bypassPermissionsModeAccepted: skips permissions mode prompt
        # - effortCalloutDismissed: skips effort callout that could intercept keystrokes
        "hasCompletedOnboarding": True,
        "numStartups": 1,
        "bypassPermissionsModeAccepted": True,
        "effortCalloutDismissed": True,
    }

    # Pre-approve any ANTHROPIC_API_KEY so Claude doesn't prompt for confirmation.
    # Claude uses the last 20 characters of the key as its identifier.
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if len(api_key) >= 20:
        key_id = api_key[-20:]
        claude_config["customApiKeyResponses"] = {"approved": [key_id]}

    config_file = Path.home() / ".claude.json"
    config_file.write_text(json.dumps(claude_config))

    # get_subprocess_test_env() copies os.environ which includes HOME from the autouse fixture
    return get_subprocess_test_env(root_name=root_name)


# Config loader test utilities


def isolate_load_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the autouse ``setup_test_mngr_env`` fixture's MNGR_* settings for a ``load_config`` test.

    With them gone, ``load_config`` resolves ``~/.mngr`` under the fixture's temp
    HOME (the user/profile config base) instead of the fixture-supplied host dir /
    prefix / root, and ``root_name`` collapses to ``"mngr"`` so the project config
    dir is ``<git-root>/.mngr/``. Pair it with the ``temp_git_repo_cwd`` fixture so
    the loader's git-worktree-root walk lands in an isolated repo rather than the
    developer's real checkout; project and local config then go under
    ``<git-root>/.mngr/`` (or wherever ``MNGR_PROJECT_CONFIG_DIR`` points).
    """
    monkeypatch.delenv("MNGR_PREFIX", raising=False)
    monkeypatch.delenv("MNGR_HOST_DIR", raising=False)
    monkeypatch.delenv("MNGR_ROOT_NAME", raising=False)


def setup_layered_config_test_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[pluggy.PluginManager, Path]:
    """A fresh plugin manager with every registry loaded, and the project-config dir for layered TOML.

    Builds on ``isolate_load_config_env`` and re-clamps the project-config dir to
    ``tmp_path`` so ``load_config`` reads only the settings files a test writes there.
    """
    pm = pluggy.PluginManager("mngr")
    pm.add_hookspecs(hookspecs)
    load_all_registries(pm)
    isolate_load_config_env(monkeypatch)
    monkeypatch.setenv("MNGR_PROJECT_CONFIG_DIR", str(tmp_path))
    return pm, tmp_path


# SSH test utilities


def find_free_port() -> int:
    """Find a free port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def is_port_open(port: int) -> bool:
    """Check if a port is open and accepting connections."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            s.connect(("127.0.0.1", port))
            return True
    except (OSError, socket.timeout):
        return False


def generate_ssh_keypair(base_path: Path) -> tuple[Path, Path]:
    """Generate an SSH keypair for testing.

    Returns (private_key_path, public_key_path) tuple.
    """
    key_dir = base_path / "ssh_keys"
    key_dir.mkdir()
    key_path = key_dir / "id_ed25519"
    subprocess.run(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-f",
            str(key_path),
            "-N",
            "",
            "-q",
        ],
        check=True,
    )
    return key_path, Path(f"{key_path}.pub")


def generate_ssh_keypair_with_paramiko(base_path: Path) -> tuple[Path, Path]:
    """Like ``generate_ssh_keypair`` but needing no ssh-keygen binary: an ECDSA key written by paramiko.

    Returns (private_key_path, public_key_path) tuple.
    """
    key_dir = base_path / "ssh_keys"
    key_dir.mkdir()
    key_path = key_dir / "id_ecdsa"
    key = paramiko.ECDSAKey.generate()
    key.write_private_key_file(str(key_path))
    public_key_path = Path(f"{key_path}.pub")
    public_key_path.write_text(f"{key.get_name()} {key.get_base64()}\n")
    return key_path, public_key_path


def make_client_and_host_ssh_keys(tmp_path: Path) -> tuple[Path, Path]:
    """A client private key and an sshd host private key, each in its own directory under ``tmp_path``.

    Returns (client_private_key_path, host_key_path), the two keys ``in_process_paramiko_sshd`` takes.
    """
    (tmp_path / "client").mkdir()
    (tmp_path / "server").mkdir()
    client_private_key_path, _client_public_key_path = generate_ssh_keypair_with_paramiko(tmp_path / "client")
    host_key_path, _host_public_key_path = generate_ssh_keypair_with_paramiko(tmp_path / "server")
    return client_private_key_path, host_key_path


def _sftp_server_path() -> str:
    """Return the platform-appropriate path to the SFTP server binary."""
    if sys.platform == "darwin":
        return "/usr/libexec/sftp-server"
    return "/usr/lib/openssh/sftp-server"


@contextmanager
def local_sshd(
    authorized_keys_content: str,
    base_path: Path,
) -> Generator[tuple[int, Path], None, None]:
    """Start a local sshd instance for testing.

    Yields (port, host_key_path) tuple.
    """
    # Check if sshd is available
    sshd_path = shutil.which("sshd")
    if sshd_path is None:
        pytest.skip("sshd not found - install openssh-server")
    # Assert needed for type narrowing since pytest.skip is typed as NoReturn
    assert sshd_path is not None

    # Ensure ~/.ssh directory exists for pyinfra's known_hosts handling
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(exist_ok=True)

    port = find_free_port()

    sshd_dir = base_path / "sshd"
    sshd_dir.mkdir()

    # Create directories
    etc_dir = sshd_dir / "etc"
    run_dir = sshd_dir / "run"
    etc_dir.mkdir()
    run_dir.mkdir()

    # Generate host key
    host_key_path = etc_dir / "ssh_host_ed25519_key"
    subprocess.run(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-f",
            str(host_key_path),
            "-N",
            "",
            "-q",
        ],
        check=True,
    )

    # Create authorized_keys
    authorized_keys_path = sshd_dir / "authorized_keys"
    authorized_keys_path.write_text(authorized_keys_content)

    # Isolate git's global/system config for sessions on this sshd. mngr runs
    # `git config --global ...` over SSH when preparing a remote target (e.g.
    # `git config --global --add safe.directory <target>` in
    # Host._transfer_git_repo and add_safe_directory_on_remote). That command
    # runs inside the SSH login, which sees the real user's $HOME -- the
    # HOME-redirection done by isolate_home()/setup_git_config cannot reach
    # across the SSH hop, so without this those writes would land in the
    # developer's real ~/.gitconfig. Point GIT_CONFIG_GLOBAL at a throwaway file
    # inside the sshd sandbox and GIT_CONFIG_SYSTEM at /dev/null so the session
    # git is fully isolated from the host's real config.
    git_global_config_path = sshd_dir / "git_global_config"
    git_global_config_path.touch()

    # Create sshd_config
    sshd_config_path = etc_dir / "sshd_config"
    current_user = os.environ.get("USER", "root")
    sshd_config = f"""
Port {port}
ListenAddress 127.0.0.1
HostKey {host_key_path}
AuthorizedKeysFile {authorized_keys_path}
PasswordAuthentication no
ChallengeResponseAuthentication no
UsePAM no
PermitRootLogin yes
PidFile {run_dir}/sshd.pid
StrictModes no
Subsystem sftp {_sftp_server_path()}
AllowUsers {current_user}
SetEnv GIT_CONFIG_GLOBAL={git_global_config_path} GIT_CONFIG_SYSTEM=/dev/null
"""
    sshd_config_path.write_text(sshd_config)

    # Start sshd
    process = subprocess.Popen(
        [sshd_path, "-D", "-f", str(sshd_config_path), "-e"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        # Wait for sshd to start
        wait_for(
            lambda: is_port_open(port),
            timeout=10.0,
            error_message="sshd failed to start within timeout",
        )

        yield port, host_key_path

    finally:
        # Stop sshd
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def build_test_known_hosts_file(host_key_path: Path, port: int, output_path: Path) -> Path:
    """Build a known_hosts file for a local sshd instance.

    Reads the public key from host_key_path.with_suffix(".pub") and writes a
    known_hosts entry in the format expected by SSH for a localhost host on
    the given port.

    Returns the output_path for convenience.
    """
    host_pub_key = host_key_path.with_suffix(".pub").read_text().strip()
    output_path.write_text(f"[127.0.0.1]:{port} {host_pub_key}\n")
    return output_path


def make_local_ssh_host_factory(
    port: int,
    host_key_path: Path,
    private_key_path: Path,
    host_dir: Path,
    mngr_ctx: MngrContext,
    tmp_path: Path,
) -> Callable[[str], Host]:
    """Build a factory of SSH hosts that all reach the SSH server on ``port`` as the current user with ``private_key_path``."""
    known_hosts_path = build_test_known_hosts_file(host_key_path, port, tmp_path / "known_hosts")
    current_user = os.environ.get("USER", "root")
    ssh_config = SSHHostConfig(
        address="127.0.0.1",
        port=port,
        user=current_user,
        key_file=private_key_path,
        known_hosts_file=known_hosts_path,
    )

    def create_ssh_host(name: str) -> Host:
        provider = SSHProviderInstance(
            name=ProviderInstanceName(f"ssh-{name}"),
            host_dir=host_dir,
            mngr_ctx=mngr_ctx,
            hosts={name: ssh_config},
        )
        return provider.get_host(HostName(name))

    return create_ssh_host


# In-process SSH server, for driving the SSH code paths without an sshd binary.


class ExecOnlyParamikoServer(paramiko.ServerInterface):
    """A paramiko server that accepts one public key and runs each ``exec`` request through the local shell.

    Stands in for an sshd on machines without one: the SSH protocol is real
    (paramiko on both ends), only the commands run in this process rather than
    in a login session. Every command it is asked to run, and every connection it
    accepts, is recorded. Like the ``authorized_keys`` of ``local_sshd``, only
    ``authorized_key`` may log in: the port is open to every local process for
    as long as the server runs. With ``is_auth_held`` it answers no public-key
    auth request until ``auth_released`` is set, standing in for an sshd that
    never answers authentication before the client gives up.
    """

    def __init__(self, authorized_key: paramiko.PKey, is_auth_held: bool) -> None:
        super().__init__()
        self.authorized_key = authorized_key
        self.auth_released = threading.Event()
        if not is_auth_held:
            self.auth_released.set()
        self.exec_commands: list[str] = []
        self.accepted_connection_count = 0

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        self.auth_released.wait()
        if key == self.authorized_key:
            return AUTH_SUCCESSFUL
        return AUTH_FAILED

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_channel_request(self, kind: str, chanid: int) -> int:
        if kind == "session":
            return OPEN_SUCCEEDED
        return OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel: paramiko.Channel, command: bytes) -> bool:
        decoded_command = command.decode("utf-8")
        self.exec_commands.append(decoded_command)
        threading.Thread(
            target=_run_exec_request_through_local_shell, args=(channel, decoded_command), daemon=True
        ).start()
        return True


def _run_exec_request_through_local_shell(channel: paramiko.Channel, command: str) -> None:
    """Feed the channel's stdin to ``sh -c command`` and report its output and exit status on the channel."""
    stdin_bytes = channel.makefile("rb").read()
    finished = subprocess.run(["sh", "-c", command], input=stdin_bytes, capture_output=True)
    if finished.stdout:
        channel.sendall(finished.stdout)
    if finished.stderr:
        channel.sendall_stderr(finished.stderr)
    channel.send_exit_status(finished.returncode)
    channel.close()


def _accept_ssh_connections_until_stopped(
    listener: socket.socket,
    host_key: paramiko.PKey,
    server: ExecOnlyParamikoServer,
    is_stopping: threading.Event,
    transports: list[paramiko.Transport],
    dropped_connection_count: int,
) -> None:
    """Turn every connection that arrives on ``listener`` into a server transport, until told to stop.

    The first ``dropped_connection_count`` connections are closed before the SSH handshake instead.
    """
    while not is_stopping.is_set():
        try:
            client_socket, _address = listener.accept()
        except TimeoutError:
            continue
        server.accepted_connection_count += 1
        if server.accepted_connection_count <= dropped_connection_count:
            client_socket.close()
            continue
        transport = paramiko.Transport(client_socket)
        transport.add_server_key(host_key)
        transport.start_server(event=threading.Event(), server=server)
        transports.append(transport)


@contextmanager
def in_process_paramiko_sshd(
    host_key_path: Path, authorized_key_path: Path, is_auth_held: bool, dropped_connection_count: int
) -> Generator[tuple[int, ExecOnlyParamikoServer], None, None]:
    """Serve SSH on a free localhost port from this process, running exec requests through the local shell.

    Yields (port, server). Unlike ``local_sshd`` this needs no sshd binary, and
    the server records every command it was asked to run. Only the key at
    ``authorized_key_path`` (a private key file; its public half is what is
    compared) can log in. With ``is_auth_held`` the server answers no auth
    request until the context exits (see ``ExecOnlyParamikoServer``). The first
    ``dropped_connection_count`` connections are closed unanswered, like an sshd
    that is still starting.
    """
    host_key = paramiko.PKey.from_path(host_key_path)
    server = ExecOnlyParamikoServer(paramiko.PKey.from_path(authorized_key_path), is_auth_held=is_auth_held)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    is_stopping = threading.Event()
    transports: list[paramiko.Transport] = []
    accept_thread = threading.Thread(
        target=_accept_ssh_connections_until_stopped,
        args=(listener, host_key, server, is_stopping, transports, dropped_connection_count),
        daemon=True,
    )
    accept_thread.start()
    try:
        yield port, server
    finally:
        is_stopping.set()
        server.auth_released.set()
        accept_thread.join(timeout=5.0)
        for transport in transports:
            transport.close()
        listener.close()


# Relays stdin to 127.0.0.1:argv[1] and that connection back to stdout, like ``nc 127.0.0.1 <port>``.
# Single-threaded: Linux reports a killed process as a zombie once its main thread exits, while its
# other threads may still hold its descriptors open.
_LOCAL_TCP_RELAY_SCRIPT: Final[str] = (
    "import os, select, socket, sys\n"
    "connection = socket.create_connection(('127.0.0.1', int(sys.argv[1])))\n"
    "sources = [0, connection]\n"
    "while connection in sources:\n"
    "    for source in select.select(sources, [], [])[0]:\n"
    "        if source is connection:\n"
    "            if data := connection.recv(65536):\n"
    "                os.write(1, data)\n"
    "            else:\n"
    "                sources.remove(connection)\n"
    "        elif data := os.read(0, 65536):\n"
    "            connection.sendall(data)\n"
    "        else:\n"
    "            connection.shutdown(socket.SHUT_WR)\n"
    "            sources.remove(0)\n"
)


def write_ssh_config_reaching_port_through_proxy_command(
    config_dir: Path, host_alias: str, port: int, identity_file: Path
) -> Path:
    """Write an ssh_config in which ``host_alias`` reaches 127.0.0.1:``port`` as the current user through a ProxyCommand.

    The ProxyCommand is a relay running in a child process, like the ``nc`` and
    ``tailscale nc`` proxies users configure. Returns the config's path.
    """
    relay_script_path = config_dir / "local_tcp_relay.py"
    relay_script_path.write_text(_LOCAL_TCP_RELAY_SCRIPT)
    proxy_command = shlex.join([sys.executable, str(relay_script_path), str(port)])
    ssh_config_path = config_dir / "ssh_config"
    ssh_config_path.write_text(
        f"Host {host_alias}\n"
        f"  ProxyCommand {proxy_command}\n"
        f"  User {os.environ.get('USER', 'root')}\n"
        f"  IdentityFile {identity_file}\n"
    )
    return ssh_config_path


_DESCRIPTOR_RELEASE_SETTLE_TIMEOUT_SECONDS: Final[float] = 10.0


def _count_open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def assert_runs_leave_no_descriptors_or_child_processes_behind(run_once: Callable[[], None], run_count: int) -> None:
    """Run ``run_once`` ``run_count`` times and assert every descriptor and child process it opened is gone afterwards.

    Garbage collection is off for the runs: a paramiko transport is only freed by
    a full collection, which a long-running process may not run before it has
    exhausted its descriptors, so only explicit cleanup can count here. Every
    descriptor kind is counted, not just pipes. A first run happens before the
    baseline is taken, since the first connection in a process opens a few
    descriptors it keeps for good (e.g. macOS's network-policy handles).
    """
    this_process = psutil.Process()
    gc.disable()
    try:
        run_once()
        fd_count_before = _count_open_fds()
        child_pids_before = {child.pid for child in this_process.children()}

        for _ in range(run_count):
            run_once()

        # A server on the other end may close its socket from its own thread, so give it a moment.
        is_back_to_baseline = poll_until(
            lambda: _count_open_fds() <= fd_count_before, timeout=_DESCRIPTOR_RELEASE_SETTLE_TIMEOUT_SECONDS
        )
        fd_count_after = _count_open_fds()
        leftover_child_pids = {child.pid for child in this_process.children()} - child_pids_before
    finally:
        gc.enable()

    assert is_back_to_baseline, f"{fd_count_after - fd_count_before} descriptor(s) still open after the runs"
    assert leftover_child_pids == set()


# Discovery event test factories


def make_test_discovered_agent() -> DiscoveredAgent:
    """Create a DiscoveredAgent with random IDs and realistic certified_data for testing."""
    agent_id = AgentId.generate()
    agent_name = AgentName(f"test-agent-{uuid4().hex}")
    return DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=agent_id,
        agent_name=agent_name,
        provider_name=ProviderInstanceName("local"),
        certified_data={
            "id": str(agent_id),
            "name": str(agent_name),
            "type": "claude",
            "command": "claude --model sonnet",
            "work_dir": "/tmp/test",
            "start_on_boot": False,
            "labels": {},
        },
    )


def make_test_discovered_host() -> DiscoveredHost:
    """Create a DiscoveredHost with random IDs for testing."""
    return DiscoveredHost(
        host_id=HostId.generate(),
        host_name=HostName(f"test-host-{uuid4().hex}"),
        provider_name=ProviderInstanceName("local"),
    )


def write_discovery_snapshot_to_path(
    events_path: Path,
    agent_names: Sequence[str],
    host_names: Sequence[str] | None = None,
) -> None:
    """Write a DISCOVERY_FULL event to a JSONL file for testing completion and event replay."""
    events_path.parent.mkdir(parents=True, exist_ok=True)
    agents = [
        {"agent_id": f"agent-{i}", "agent_name": name, "host_id": "host-1", "provider_name": "local"}
        for i, name in enumerate(agent_names)
    ]
    if host_names is not None:
        hosts = [
            {"host_id": f"host-{i}", "host_name": name, "provider_name": "local"} for i, name in enumerate(host_names)
        ]
    else:
        hosts = [{"host_id": "host-1", "host_name": LOCAL_HOST_NAME, "provider_name": "local"}]
    event = {
        "timestamp": "2025-01-01T00:00:00Z",
        "type": "DISCOVERY_FULL",
        "event_id": "evt-snapshot",
        "source": "mngr/discovery",
        "agents": agents,
        "hosts": hosts,
    }
    events_path.write_text(json.dumps(event) + "\n")


class FakeTtyStream(StringIO):
    """A StringIO that reports itself as a TTY, for exercising color logic.

    Used by tests that need ``should_use_color`` (and the code paths gated on it,
    e.g. ``MngrError.show``) to take the colored branch even though the test's
    real streams are not terminals.
    """

    def isatty(self) -> bool:
        return True


def walk_concrete_subclasses(cls: type) -> list[type]:
    """Return every concrete (non-abstract) subclass of ``cls`` reachable via ``__subclasses__``.

    Used by parametrized invariant tests that need to enumerate the full subclass
    tree. Only subclasses whose defining module has already been imported are
    visible -- callers that rely on full coverage must import those modules first
    (typically by importing the relevant subclasses at the top of the test file).
    """
    found: list[type] = []
    for sub in cls.__subclasses__():
        if not inspect.isabstract(sub):
            found.append(sub)
        found.extend(walk_concrete_subclasses(sub))
    return found


def assert_init_first_param_is_provider_name(subclass: type) -> None:
    """Assert ``subclass.__init__`` takes ``provider_name: ProviderInstanceName`` as the first parameter after ``self``.

    Shared by parametrized invariant tests across provider packages that enforce
    the ``ProviderError`` contract: every subclass must accept ``provider_name``
    first so handlers catching the base class can read ``e.provider_name`` without
    isinstance narrowing.
    """
    params = list(inspect.signature(subclass.__init__).parameters.values())
    assert len(params) >= 2, f"{subclass.__name__}.__init__ has no parameters beyond self"
    assert params[1].name == "provider_name", (
        f"{subclass.__name__}.__init__ first parameter is {params[1].name!r}, expected 'provider_name'"
    )
    # Use get_type_hints so string forward references (e.g. from `from __future__
    # import annotations`) are resolved before comparison.
    hints = typing.get_type_hints(subclass.__init__)
    provider_name_hint = hints.get("provider_name")
    assert provider_name_hint is ProviderInstanceName, (
        f"{subclass.__name__}.__init__ provider_name annotation is {provider_name_hint!r}, "
        f"expected ProviderInstanceName"
    )


def poll_until_file_contains(path: Path, text: str, timeout: float = 5.0) -> bool:
    """Poll until ``path`` exists and contains ``text``, returning False on timeout.

    For files written behind a shell process substitution (``2> >(tee ...)``): the shell
    does not wait for the substitution, so the file can trail the command's exit.
    """
    return poll_until(lambda: path.exists() and text in path.read_text(), timeout=timeout)


def make_command_agent(local_provider: LocalProviderInstance, work_dir: Path) -> tuple[CommandAgent, Host]:
    """A command agent on a real local host, for tests that need an agent of a type other than their own.

    Built without validation, like the agent-type plugins' own test factories, so no
    process is started and nothing is written to the host.
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    work_dir.mkdir(parents=True, exist_ok=True)
    agent = CommandAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-command-agent"),
        agent_type=AgentTypeName("command"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=AgentTypeConfig(),
        host=host,
    )
    return agent, host


# Takes an exclusive flock on argv[1], signals that it holds it by creating argv[2], then waits to be killed.
_FLOCK_HOLDER_SCRIPT: Final[str] = (
    "import fcntl, signal, sys\n"
    "lock_file = open(sys.argv[1], 'w')\n"
    "fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)\n"
    "open(sys.argv[2], 'w').close()\n"
    "signal.pause()\n"
)


@contextmanager
def file_lock_held_by_another_process(
    lock_path: Path, concurrency_group: ConcurrencyGroup
) -> Generator[None, None, None]:
    """Hold an exclusive flock on ``lock_path`` from a separate process for the duration of the block."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    held_marker_path = lock_path.with_name(f"{lock_path.name}.held-{uuid4().hex}")
    process = concurrency_group.run_process_in_background(
        [sys.executable, "-c", _FLOCK_HOLDER_SCRIPT, str(lock_path), str(held_marker_path)],
        is_checked_by_group=False,
        shutdown_timeout_sec=1.0,
    )
    try:
        wait_for(held_marker_path.exists, timeout=10.0, error_message=f"No process took the lock on {lock_path}")
        yield
    finally:
        process.terminate(force_kill_seconds=1.0)


# Text a record value must carry exactly. None holds a NUL: a shell argument cannot.
HOSTILE_NATIVE_TYPES: Final[tuple[str, ...]] = (
    "cloud session",
    " space at each end ",
    "tab\there",
    "line\nbreak",
    "carriage\rreturn",
    "ends with a newline\n",
    'it\'s "quoted"',
    "back\\slash \\n \\t \\x41",
    "100% %41 %zz %",
    "key:value",
    "x seen:9999999999 y",
    "caf\u00e9 \u2615 \U0001f600",
    "line\u2028and paragraph\u2029separators",
    "~!*'()",
    "/+#,=?@[]^{}",
    "-n",
    "*",
    "$HOME `id` $(id) ; | & > <",
    "\x01\x1b\x7f\x85",
    "\u00e9" * 2000,
    "jamo-\ua960",
)

# Every character other than the newline that str.splitlines breaks a line on, by name.
RAW_LINE_SEPARATOR_BY_NAME: Final[Mapping[str, str]] = {
    "carriage_return": "\r",
    "vertical_tab": "\x0b",
    "form_feed": "\x0c",
    "file_separator": "\x1c",
    "group_separator": "\x1d",
    "record_separator": "\x1e",
    "next_line": "\x85",
    "line_separator": "\u2028",
    "paragraph_separator": "\u2029",
}

# A credential that origin remote URLs below carry and no packaged repository may.
ORIGIN_URL_CREDENTIAL: Final[str] = "origin-url-credential-for-tests"

# GitHub origin remote URLs, each with the credential-free URL make_tar_of_repo.sh packages it as.
PACKAGED_URL_BY_GITHUB_ORIGIN_URL: Final[Mapping[str, str]] = {
    "git@github.com:someone/proj.git": "https://github.com/someone/proj.git",
    "ssh://git@github.com/someone/proj.git": "https://github.com/someone/proj.git",
    "ssh://git@github.com:22/someone/proj.git": "https://github.com/someone/proj.git",
    "https://github.com/someone/proj": "https://github.com/someone/proj",
    f"https://x-access-token:{ORIGIN_URL_CREDENTIAL}@github.com/someone/proj.git": "https://github.com/someone/proj.git",
}

# Origin remote URLs off GitHub, which make_tar_of_repo.sh drops.
NON_GITHUB_ORIGIN_URLS: Final[tuple[str, ...]] = (
    "git@gitlab.com:someone/proj.git",
    f"https://oauth2:{ORIGIN_URL_CREDENTIAL}@gitlab.com/someone/proj.git",
    f"https://github.com:{ORIGIN_URL_CREDENTIAL}@gitlab.com/someone/proj.git",
    "https://notgithub.com/someone/proj.git",
    "https://gitlab.com/github.com/proj.git",
    "/srv/git/proj.git",
)

# A turn_end file's line and the turn end mngr reads from it.
FAILED_TURN_END_LINE: Final[str] = "ended:1767355200 kind:FAILED native_type:model_not_found"
FAILED_TURN_END: Final[TurnEnd] = TurnEnd(
    kind=TurnEndKind.FAILED,
    native_type="model_not_found",
    ended_at=datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
)


def read_background_task_records_in(record_dir: Path) -> tuple[BackgroundTask, ...]:
    """Every record under ``record_dir``, in name order, parsed from each file's first line."""
    if not record_dir.is_dir():
        return ()
    first_line_by_name = {
        path.name: path.read_bytes().decode().split("\n", 1)[0]
        for path in record_dir.iterdir()
        if path.is_file() and not path.name.startswith(".")
    }
    return parse_background_tasks("\n".join(f"{name}\t{line}" for name, line in sorted(first_line_by_name.items())))


def read_turn_end_in(state_dir: Path) -> TurnEnd | None:
    """The turn end recorded under ``state_dir``, parsed from the first line of its turn_end file."""
    turn_end_path = state_dir / TURN_END_FILE_NAME
    if not turn_end_path.is_file():
        return None
    return parse_turn_end(turn_end_path.read_bytes().decode().split("\n", 1)[0])


def read_session_title_in(state_dir: Path) -> str | None:
    """The session_title file under ``state_dir`` exactly as written, decoded as UTF-8; None when there is none."""
    session_title_path = state_dir / SESSION_TITLE_RELATIVE_PATH
    return session_title_path.read_bytes().decode("utf-8") if session_title_path.is_file() else None


# The external commands mngr's per-agent poll loops can run in a cycle.
POLL_LOOP_EXTERNAL_COMMANDS: Final[tuple[str, ...]] = (
    "cat",
    "date",
    "find",
    "grep",
    "head",
    "jq",
    "mkdir",
    "mktemp",
    "python3",
    "rm",
    "rmdir",
    "sed",
    "sleep",
    "stat",
    "tail",
    "tmux",
    "wc",
    "xxd",
)


def write_spawn_logging_path(wrapper_dir: Path, spawn_log: Path) -> str:
    """A PATH whose first entry wraps each poll-loop command, so every start of one appends its name to ``spawn_log``.

    A command that is not installed gets no wrapper, so a script that needs it fails as it would without one.
    """
    wrapper_dir.mkdir(parents=True)
    for name in POLL_LOOP_EXTERNAL_COMMANDS:
        real_path = shutil.which(name)
        if real_path is None:
            continue
        wrapper = wrapper_dir / name
        wrapper.write_text(
            f'#!/bin/sh\necho {shlex.quote(name)} >> {shlex.quote(str(spawn_log))}\nexec {shlex.quote(real_path)} "$@"\n'
        )
        wrapper.chmod(0o755)
    return f"{wrapper_dir}{os.pathsep}{os.environ['PATH']}"


def read_spawned_commands(spawn_log: Path) -> list[str]:
    return spawn_log.read_text().split() if spawn_log.exists() else []


def wait_for_a_pass_after_the_first(stamp_file: Path, timeout: float) -> bool:
    """Whether a poll loop marks ``stamp_file`` for a pass and then marks it again for a later pass, within ``timeout``."""
    # A mark creates the file before writing it, so the first mark's mtime is read only once the write has landed.
    if not poll_until(lambda: stamp_file.exists() and stamp_file.stat().st_size > 0, timeout=timeout):
        return False
    first_mark_ns = stamp_file.stat().st_mtime_ns
    return poll_until(lambda: stamp_file.stat().st_mtime_ns != first_mark_ns, timeout=timeout)


def assert_poll_loop_stays_idle(process: subprocess.Popen[Any], spawn_log: Path, seconds: float) -> None:
    """Fail if ``process`` starts a wrapped command, or spends a tenth of ``seconds`` on the CPU, within ``seconds``.

    There is no event to wait for -- the loop is meant to do nothing -- so the check spans several poll cycles.
    """
    spawned_before = read_spawned_commands(spawn_log)
    cpu_before = psutil.Process(process.pid).cpu_times()
    has_spawned = poll_until(lambda: read_spawned_commands(spawn_log) != spawned_before, timeout=seconds)
    cpu_after = psutil.Process(process.pid).cpu_times()
    assert process.poll() is None, f"the poll loop exited with code {process.returncode}"
    assert not has_spawned, f"an idle cycle started {read_spawned_commands(spawn_log)[len(spawned_before) :]}"
    cpu_seconds = (cpu_after.user + cpu_after.system) - (cpu_before.user + cpu_before.system)
    assert cpu_seconds < seconds / 10, f"an idle loop used {cpu_seconds:.2f}s of CPU in {seconds}s"
