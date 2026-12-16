import importlib.metadata
import importlib.resources
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final
from typing import Generator
from uuid import uuid4

import pluggy
import psutil
import pytest
from urwid.widget.listbox import SimpleFocusListWalker

import imbue.mngr.main
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.agents.agent_registry import load_agents_from_plugins
from imbue.mngr.agents.agent_registry import reset_agent_registry
from imbue.mngr.api.providers import reset_provider_instances
from imbue.mngr.api.testing import register_upgradable_command_agent_types
from imbue.mngr.main import load_plugin_hookspecs
from imbue.mngr.plugin_catalog import get_independent_entry_point_names
from imbue.mngr.plugins import hookspecs
from imbue.mngr.providers.registry import load_local_backend_only
from imbue.mngr.providers.registry import reset_backend_registry
from imbue.mngr.utils.deps import CORE_DEPS
from imbue.mngr.utils.plugin_testing import register_plugin_test_fixtures
from imbue.mngr.utils.plugin_testing import register_test_placeholder_agent_type
from imbue.mngr.utils.testing import capture_log_warnings
from imbue.mngr.utils.testing import cleanup_tmux_session
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import worker_test_ids
from imbue.mngr.utils.testing import write_executable_script

# Resource guards (tmux, rsync, unison, modal, and the ones provider plugins
# declare) are registered automatically via the resource_guards entry point group.

# The urwid import above triggers creation of deprecated module aliases.
# These are the deprecated module aliases that urwid 3.x creates for backwards
# compatibility. They point to the new locations but emit DeprecationWarning
# when any attribute (including __file__) is accessed. By removing them from
# sys.modules, we prevent warnings during pytest/inspect module iteration.
_URWID_DEPRECATED_ALIASES = (
    "urwid.web_display",
    "urwid.lcd_display",
    "urwid.html_fragment",
    "urwid.monitored_list",
    "urwid.listbox",
    "urwid.treetools",
)


def _remove_deprecated_urwid_module_aliases() -> None:
    """Remove deprecated urwid module aliases from sys.modules.

    urwid 3.x maintains backwards compatibility by creating deprecated module
    aliases (e.g., urwid.listbox -> urwid.widget.listbox). These aliases emit
    DeprecationWarning when any attribute is accessed, including __file__.

    When pytest/Python's inspect module iterates over sys.modules during test
    collection, it accesses __file__ on these deprecated aliases, triggering
    many spurious warnings. By removing the aliases from sys.modules after
    urwid is imported, we prevent these warnings without suppressing them.

    This is not suppression - we're removing the problematic module objects
    rather than ignoring warnings they emit.
    """
    for mod in _URWID_DEPRECATED_ALIASES:
        if mod in sys.modules:
            del sys.modules[mod]


# Clean up deprecated urwid aliases immediately after import.
# This needs to happen at module load time, before pytest starts collecting tests.
# We use SimpleFocusListWalker to ensure urwid is fully loaded first.
_ = SimpleFocusListWalker
_remove_deprecated_urwid_module_aliases()


# Shared plugin fixtures (single-sourced from plugin_testing.py)
#
# Most of mngr's test fixtures (HOME isolation, temp host/profile/config dirs,
# git-repo helpers, the autouse setup_test_mngr_env, the shell-stub fixtures,
# etc.) are defined once in imbue.mngr.utils.plugin_testing and registered here
# via register_plugin_test_fixtures -- the exact same entry point every mngr
# plugin uses. Single-sourcing them this way keeps mngr-core and its plugins
# from drifting apart.
#
# Two fixtures below override the plugin_testing versions. Only one is a genuine
# design difference:
#   - plugin_manager: deliberately diverges -- mngr-core blocks every external
#                     entry-point plugin except those in enabled_plugins, whereas
#                     the plugin-facing version loads all entry points so a
#                     plugin's own hooks are present.
#   - mngr_test_id:   identical to the shared version except it also appends to
#                     worker_test_ids. That list is read only by mngr-core's
#                     session_cleanup leak scan, which isn't shared with plugins,
#                     so the bookkeeping would simply be inert there. This override
#                     is incidental, not principled -- it could go away if that
#                     scan were ever shared with plugins.
# register_plugin_test_fixtures runs first; because these defs come after it,
# they win for the mngr-core test session.

register_plugin_test_fixtures(globals())


@pytest.fixture
def mngr_test_id() -> str:
    """Generate a unique test ID for isolation.

    This ID is used for both the host directory and prefix to ensure
    test isolation and easy cleanup of test resources (e.g., tmux sessions).
    """
    test_id = uuid4().hex
    worker_test_ids.append(test_id)
    return test_id


@pytest.fixture
def disable_remote_providers_for_subprocesses(
    project_config_dir: Path, monkeypatch: pytest.MonkeyPatch, temp_git_repo: Path
) -> Path:
    """Disable the Modal and Docker providers for subprocesses spawned during a test.

    Writes a settings.local.toml inside a temporary git repo's config directory
    and chdir's into that repo. Spawned subprocesses inherit the CWD, so the
    config loader's upward directory walk finds the settings file.

    Use this when a test spawns a child process that runs ``mngr`` commands
    and would otherwise fail because Modal credentials are not available in
    the test environment, or would create Docker state containers that leak.
    """
    settings_path = project_config_dir / "settings.local.toml"
    settings_path.write_text(
        "is_allowed_in_pytest = true\n\n[providers.modal]\nis_enabled = false\n\n[providers.docker]\nis_enabled = false\n"
    )
    monkeypatch.chdir(temp_git_repo)
    return settings_path


@pytest.fixture
def active_concurrency_group() -> Generator[ConcurrencyGroup, None, None]:
    """Provide an active ConcurrencyGroup for tests that construct MngrContext directly."""
    with ConcurrencyGroup(name="test") as cg:
        yield cg


@pytest.fixture()
def log_warnings() -> Generator[list[str], None, None]:
    """Capture loguru warning messages for assertion in tests.

    Delegates to capture_log_warnings() in testing.py (the single source of
    truth shared with plugin_testing.py's identically-named fixture).
    """
    with capture_log_warnings() as messages:
        yield messages


# Autouse fixtures


_REPO_ROOT = Path(__file__).resolve().parents[4]
_WORKSPACE_PACKAGES = (
    _REPO_ROOT / "libs" / "imbue_common",
    _REPO_ROOT / "libs" / "concurrency_group",
    _REPO_ROOT / "libs" / "overlay",
    _REPO_ROOT / "libs" / "resource_guards",
    _REPO_ROOT / "libs" / "mngr",
)


@pytest.fixture
def isolated_mngr_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a temporary venv with mngr installed for subprocess-based tests.

    Returns the venv directory. Use ``venv / "bin" / "mngr"`` to run mngr
    commands, or ``venv / "bin" / "python"`` for the interpreter.

    Writes a ``uv-receipt.toml`` so that ``require_uv_tool_receipt()``
    recognises this venv as a uv-tool-managed installation.

    This fixture is useful for tests that install/uninstall packages and
    need full isolation from the main workspace venv.

    To avoid network access (and the flakiness that comes with it), we
    export mngr's pinned deps from the lockfile via ``uv export``, then
    install them with ``--no-deps`` (uses uv cache, no resolution or
    network needed).
    """
    venv_dir = tmp_path / "isolated-venv"

    workspace_install_args: list[str] = []
    for pkg in _WORKSPACE_PACKAGES:
        workspace_install_args.extend(["-e", str(pkg)])

    python_path = str(venv_dir / "bin" / "python")

    # Undo the autouse fixture's UV_OFFLINE/UV_FROZEN so uv can fetch
    # packages into the fresh venv from its local cache.
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    monkeypatch.delenv("UV_FROZEN", raising=False)

    cg = ConcurrencyGroup(name="isolated-venv-setup")
    with cg:
        # Export mngr's pinned transitive deps from the lockfile (no editable/comment lines)
        export_result = cg.run_process_to_completion(
            ("uv", "export", "--package", "imbue-mngr", "--no-hashes", "--frozen"),
            cwd=_REPO_ROOT,
        )
        reqs_file = tmp_path / "pinned-deps.txt"
        reqs_file.write_text(
            "\n".join(
                line for line in export_result.stdout.splitlines() if line and not line.startswith(("#", " ", "-e"))
            )
        )

        cg.run_process_to_completion(("uv", "venv", str(venv_dir)))
        # Install pinned deps from cache (no resolution or network needed)
        cg.run_process_to_completion(
            ("uv", "pip", "install", "--python", python_path, "--no-deps", "-r", str(reqs_file)),
        )
        # Install workspace packages as editable (no-deps since deps are already installed)
        cg.run_process_to_completion(
            ("uv", "pip", "install", "--python", python_path, "--no-deps", *workspace_install_args),
        )

    # Write a uv-receipt.toml so plugin add/remove recognise this as a
    # uv-tool-managed venv (the receipt lives at sys.prefix root).
    receipt_content = (
        '[tool]\nrequirements = [{ name = "mngr" }]\n'
        "entrypoints = [\n"
        f'    {{ name = "mngr", install-path = "{venv_dir / "bin" / "mngr"}", from = "mngr" }},\n'
        "]\n"
    )
    (venv_dir / "uv-receipt.toml").write_text(receipt_content)

    return venv_dir


class MinimalInstallEnv(FrozenModel):
    """A fresh mngr install in an isolated venv, with subprocess env and git repo."""

    venv_dir: Path
    env: dict[str, str]
    repo_dir: Path

    def run_mngr(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """Run the venv's mngr binary with the given arguments."""
        mngr_bin = str(self.venv_dir / "bin" / "mngr")
        return subprocess.run(
            [mngr_bin, *args],
            capture_output=True,
            text=True,
            cwd=self.repo_dir,
            env=self.env,
            timeout=30,
        )

    def run_python(self, script: str) -> subprocess.CompletedProcess[str]:
        """Run a Python script in the isolated venv."""
        python_bin = str(self.venv_dir / "bin" / "python")
        return subprocess.run(
            [python_bin, "-c", script],
            capture_output=True,
            text=True,
            cwd=self.repo_dir,
            env=self.env,
            timeout=30,
        )


@pytest.fixture
def minimal_install_env(
    isolated_mngr_venv: Path,
    temp_host_dir: Path,
    mngr_test_root_name: str,
    tmp_path: Path,
) -> MinimalInstallEnv:
    """Provide a fresh mngr install in an isolated venv for install tests.

    The venv is built from the workspace (not the dev venv), so it exercises
    the real install path: entry points, dependency resolution, etc.

    The subprocess environment is intentionally minimal (not inherited from
    the parent process). PATH contains only the venv bin and the directories
    of mngr's declared system dependencies: CORE_DEPS from
    libs/mngr/imbue/mngr/utils/deps.py (git, tmux, jq) plus three
    fixture-specific extras (curl, used by scripts/install.sh to bootstrap
    uv, and rsync + ssh, optional deps included so file-sync and remote
    code paths are exercised). This catches code that depends on tools from
    the developer's environment (e.g. the modal CLI being on PATH).
    """
    # Pull the core binary names from CORE_DEPS so this list cannot drift
    # away from what mngr actually requires. The extras below are
    # fixture-specific (see docstring above).
    system_deps = [dep.binary for dep in CORE_DEPS] + ["curl", "rsync", "ssh"]
    dep_dirs: set[str] = set()
    for dep in system_deps:
        dep_path = shutil.which(dep)
        if dep_path is not None:
            dep_dirs.add(str(Path(dep_path).parent))
    system_path = ":".join(sorted(dep_dirs))

    env = {
        "PATH": f"{isolated_mngr_venv / 'bin'}:{system_path}",
        "HOME": str(temp_host_dir.parent),
        "MNGR_HOST_DIR": str(temp_host_dir),
        "MNGR_ROOT_NAME": mngr_test_root_name,
    }

    repo_dir = tmp_path / "repo"
    init_git_repo(repo_dir)

    # Disable the docker provider at project scope. mngr enables docker by
    # default, so `mngr list` would otherwise try to reach a Docker daemon and
    # exit non-zero when none is running. These install tests are selected with
    # `-m "not docker"`, so they must not depend on an ambient Docker daemon;
    # disabling the provider keeps the empty-state list commands hermetic.
    config_dir = repo_dir / f".{mngr_test_root_name}"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.local.toml").write_text(
        "is_allowed_in_pytest = true\n\n[providers.docker]\nis_enabled = false\n"
    )

    return MinimalInstallEnv(venv_dir=isolated_mngr_venv, env=env, repo_dir=repo_dir)


@pytest.fixture
def enabled_plugins() -> frozenset[str]:
    """Return the set of plugin entry point names to enable for this test.

    Defaults to the BASIC-tier plugins (claude, opencode, pi_coding,
    llm, modal, tutor).  Override in test files or local conftest.py
    for different configurations::

        @pytest.fixture
        def enabled_plugins():
            return frozenset()
    """
    return get_independent_entry_point_names()


@pytest.fixture(autouse=True)
def plugin_manager(
    enabled_plugins: frozenset[str],
) -> Generator[pluggy.PluginManager, None, None]:
    """Create a plugin manager with all external plugins disabled by default.

    Discovers all entry-point plugins and blocks everything except those
    listed in ``enabled_plugins``. Tests that need specific plugins
    override the ``enabled_plugins`` fixture.

    Backend loading uses ``load_local_backend_only`` to avoid docker/modal
    SDK imports that would trigger resource guards.
    """
    # Reset the module-level plugin manager singleton before each test
    imbue.mngr.main.reset_plugin_manager()

    # Clear the registries and caches to ensure clean state
    reset_backend_registry()
    reset_agent_registry()
    reset_provider_instances()

    # Discover all entry-point plugins and block everything except enabled_plugins
    all_eps = {ep.name for ep in importlib.metadata.entry_points(group="mngr")}
    to_block = all_eps - enabled_plugins

    pm = pluggy.PluginManager("mngr")
    pm.add_hookspecs(hookspecs)
    for name in to_block:
        pm.set_blocked(name)
    pm.load_setuptools_entrypoints("mngr")
    load_plugin_hookspecs(pm)

    # Only register the local backend, not modal or docker.
    # This prevents tests from depending on Modal credentials or Docker daemon.
    # This also loads the provider configs since backends and configs are registered together.
    load_local_backend_only(pm)

    # Load other registries (agents)
    load_agents_from_plugins(pm)
    register_test_placeholder_agent_type()

    yield pm

    # Reset after the test as well
    imbue.mngr.main.reset_plugin_manager()
    reset_backend_registry()
    reset_agent_registry()
    reset_provider_instances()


@pytest.fixture
def upgradable_agent_types(plugin_manager: pluggy.PluginManager) -> None:
    """Register the test agent types ``mngr upgrade`` covers in the registry ``plugin_manager`` loaded."""
    register_upgradable_command_agent_types()


# Session Cleanup - Detect and clean up leaked test resources


def _get_tmux_sessions_with_prefix(prefix: str) -> list[str]:
    """Get tmux sessions matching the given prefix."""
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return []
        sessions = [s.strip() for s in result.stdout.splitlines() if s.strip()]
        return [s for s in sessions if s.startswith(prefix)]
    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.SubprocessError):
        return []


def _kill_tmux_sessions(sessions: list[str]) -> None:
    """Kill the specified tmux sessions and all their processes."""
    for session in sessions:
        cleanup_tmux_session(session)


def _is_xdist_worker_process(process: psutil.Process) -> bool:
    """Check if a process is a pytest-xdist worker process."""
    try:
        cmdline = process.cmdline()
        cmdline_str = " ".join(cmdline)
        # xdist workers are python processes running pytest with gw* identifiers
        return "pytest" in cmdline_str.lower() and "gw" in cmdline_str
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def _format_process_info(process: psutil.Process) -> str:
    """Format process information for error messages."""
    try:
        cmdline = process.cmdline()[:5]
        return f"  PID {process.pid}: {process.name()} - {' '.join(cmdline)}"
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return f"  PID {process.pid}: <process info unavailable>"


def _is_alive_non_zombie(process: psutil.Process) -> bool:
    """Check if a process is alive and not a zombie."""
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


@pytest.fixture(scope="session", autouse=True)
def session_cleanup() -> Generator[None, None, None]:
    """Session-scoped fixture to detect and clean up leaked test resources.

    This fixture runs at the end of each pytest session (once per xdist worker)
    and checks for:
    1. Leftover child processes (excluding xdist workers on the leader)
    2. Leftover tmux sessions created by this worker's tests

    If any leaked resources are found:
    - An error is raised to fail the test suite
    - The resources are killed as a last-ditch cleanup measure

    Leaked Docker containers are swept by the docker plugin's session-cleanup
    callback (see ``imbue.mngr_docker.leaked_container_sweep``), which runs from
    the session-finish hook rather than a fixture: a session fixture tears down
    inside the last test's teardown, where the docker_sdk resource guard still
    enforces that test's marks.

    Tests should always clean up after themselves! This is just a safety net.
    """
    # Run all tests first
    yield

    errors: list[str] = []

    # Determine our role in xdist (if using xdist)
    is_xdist_worker = os.environ.get("PYTEST_XDIST_WORKER") is not None
    is_xdist_leader = not is_xdist_worker and os.environ.get("PYTEST_XDIST_TESTRUNUID") is not None

    # 1. Check for leftover child processes
    try:
        current = psutil.Process()
        children = list(current.children(recursive=True))
    except psutil.NoSuchProcess:
        children = []

    # On the xdist leader, filter out xdist worker processes (they're expected)
    if is_xdist_leader:
        children = [c for c in children if not _is_xdist_worker_process(c)]

    # Filter out zombie/dead processes - they're not actually leaked
    leftover_processes = [p for p in children if _is_alive_non_zombie(p)]

    if leftover_processes:
        proc_info = [_format_process_info(p) for p in leftover_processes]
        errors.append(
            "Leftover child processes found!\n"
            "Tests should clean up spawned processes before completing.\n" + "\n".join(proc_info)
        )

    # 2. Check for leftover tmux sessions from this worker's tests.
    # Note: Each test gets its own tmux server via TMUX_TMPDIR, and the
    # per-test fixture kills that server on teardown. This check queries
    # the default tmux server as a fallback safety net -- it would only
    # catch leaks if a test somehow bypassed the per-test TMUX_TMPDIR.
    leftover_sessions: list[str] = []
    for test_id in worker_test_ids:
        prefix = f"mngr_{test_id}-"
        sessions = _get_tmux_sessions_with_prefix(prefix)
        leftover_sessions.extend(sessions)

    if leftover_sessions:
        errors.append(
            "Leftover test tmux sessions found!\n"
            "Tests should destroy their agents/sessions before completing.\n"
            + "\n".join(f"  {s}" for s in leftover_sessions)
        )

    # 3. Clean up leaked resources (last-ditch safety measure)
    for process in leftover_processes:
        try:
            process.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass

    _kill_tmux_sessions(leftover_sessions)

    # 4. Fail the test suite if any issues were found
    if errors:
        raise AssertionError(
            "=" * 70 + "\n"
            "TEST SESSION CLEANUP FOUND LEAKED RESOURCES!\n" + "=" * 70 + "\n\n" + "\n\n".join(errors) + "\n\n"
            "These resources have been cleaned up, but tests should not leak!\n"
            "Please fix the test(s) that failed to clean up properly."
        )


# Binaries that exist in GNU coreutils but not in the BSD userland macOS ships.
_GNU_ONLY_BINARIES: Final[tuple[str, ...]] = ("tac", "timeout")

# macOS ships bash 3.2, which has no associative arrays (`declare -A`).
_BASH_CANDIDATES: Final[tuple[str, ...]] = ("bash", "/opt/homebrew/bin/bash", "/usr/local/bin/bash")
_MINIMUM_BASH_MAJOR_VERSION: Final[int] = 4


@pytest.fixture
def posix_only_path(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """An environment whose PATH shadows ``tac`` and ``timeout`` with shims that exit 127.

    Stock macOS ships a BSD userland with neither, so poisoning them makes a
    reintroduced dependency on either fail on Linux too, rather than passing in CI
    and breaking only on a user's mac. It is a targeted guard for those two names,
    not a general macOS-portability check: a GNU-only *flag* on a binary BSD does
    ship (``du -b``, ``stat -c``) passes straight through it.
    """
    poison_dir = tmp_path_factory.mktemp("posix_only_bin")
    for binary in _GNU_ONLY_BINARIES:
        write_executable_script(poison_dir / binary, f'#!/bin/sh\necho "{binary}: command not found" >&2\nexit 127\n')
    env = dict(os.environ)
    env["PATH"] = f"{poison_dir}{os.pathsep}{env['PATH']}"
    return env


@pytest.fixture
def bash_with_associative_arrays() -> str:
    """Path to a bash new enough for ``declare -A``, which the shared shell libs require."""
    for candidate in _BASH_CANDIDATES:
        resolved = shutil.which(candidate)
        if resolved is None:
            continue
        probe = subprocess.run(
            [resolved, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, timeout=30
        )
        if probe.returncode == 0 and int(probe.stdout.strip()) >= _MINIMUM_BASH_MAJOR_VERSION:
            return resolved
    pytest.skip(f"no bash >= {_MINIMUM_BASH_MAJOR_VERSION} found (macOS ships 3.2; try `brew install bash`)")
