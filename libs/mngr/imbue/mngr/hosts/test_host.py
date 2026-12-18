"""Integration tests for Host implementation.

Note: Unit tests for env file parsing are in utils/env_utils_test.py
"""

import datetime as dt
import fcntl
import json
import os
import shlex
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final

import pluggy
import psutil
import pytest
from loguru import logger
from pyinfra.api.command import StringCommand

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.mngr import resources as mngr_resources
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import EnvVar
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import InvalidActivityTypeError
from imbue.mngr.errors import LockNotHeldError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.common import is_macos
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.host import _AGENT_LAUNCH_SCRIPT_NAME
from imbue.mngr.hosts.host import _DETACHED_HEAD_REF
from imbue.mngr.hosts.host import _SIGWINCH_PANES_SCRIPT_NAME
from imbue.mngr.hosts.host import install_packaged_script_on_host
from imbue.mngr.hosts.tmux import TmuxSessionTarget
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.hosts.tmux import capture_tmux_pane_content
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import ActivityConfig
from imbue.mngr.interfaces.host import AgentDataOptions
from imbue.mngr.interfaces.host import AgentEnvironmentOptions
from imbue.mngr.interfaces.host import AgentGitOptions
from imbue.mngr.interfaces.host import AgentProvisioningOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import NamedCommand
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TransferMode
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.read_deadline import reads_bounded_for
from imbue.mngr.utils.testing import ExecOnlyParamikoServer
from imbue.mngr.utils.testing import capture_tmux_pane_contents
from imbue.mngr.utils.testing import generate_ssh_keypair
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import local_sshd
from imbue.mngr.utils.testing import make_local_ssh_host_factory
from imbue.mngr.utils.testing import tmux_session_cleanup
from imbue.mngr.utils.thread_cleanup import mngr_executor


@pytest.fixture
def host_with_temp_dir(local_provider: LocalProviderInstance) -> tuple[Host, Path]:
    """Create a Host using the local provider and its per-host directory."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    return host, host.host_dir


@pytest.fixture
def ssh_host_factory(
    host_with_temp_dir: tuple[Host, Path],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> Generator[Callable[[str], Host], None, None]:
    """Create SSH host instances backed by a local sshd.

    Yields a factory function that creates SSH hosts by name.
    All hosts connect to the same local sshd process.
    """
    _local_host, temp_dir = host_with_temp_dir
    private_key, public_key = generate_ssh_keypair(tmp_path)
    public_key_content = public_key.read_text()

    with local_sshd(public_key_content, tmp_path) as (port, host_key_path):
        yield make_local_ssh_host_factory(port, host_key_path, private_key, temp_dir, temp_mngr_ctx, tmp_path)


# Remote File Write Tests


# Past paramiko's default 2 MiB channel window, so the write has to ride flow control.
_LARGE_WRITE_PAYLOAD = bytes(range(256)) * (12 * 1024)


@pytest.mark.timeout(60)
def test_write_file_over_a_real_transport_lands_a_large_file_with_its_mode_through_one_exec_channel(
    paramiko_ssh_host_factory: tuple[Callable[[str], Host], ExecOnlyParamikoServer],
    tmp_path: Path,
) -> None:
    """Drives the remote write through a real paramiko transport, with the server side in-process.

    This is the guard for the private ``Transport._send_user_message`` call the
    write relies on (see the paramiko version pin in ``outer_host_test.py``): the
    exec request leaves without a reply being awaited, the bytes follow on the
    same channel, and the command lands them under the requested mode.
    """
    create_ssh_host, server = paramiko_ssh_host_factory
    host = create_ssh_host("writer")
    assert not host.is_local
    destination = tmp_path / "landing dir" / "con'fig.bin"

    host.write_file(destination, _LARGE_WRITE_PAYLOAD, mode="0600", is_atomic=True)

    assert destination.read_bytes() == _LARGE_WRITE_PAYLOAD
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert [entry.name for entry in destination.parent.iterdir()] == [destination.name]
    (command,) = server.exec_commands
    shell, flag, chain = shlex.split(command)
    assert (shell, flag) == ("sh", "-c")
    assert chain.startswith(f"mkdir -p {shlex.quote(str(destination.parent))} && (umask 077 && cat > ")
    assert chain.endswith(shlex.quote(str(destination)))


@pytest.mark.timeout(60)
def test_write_file_over_a_real_transport_reports_the_remote_command_failure(
    paramiko_ssh_host_factory: tuple[Callable[[str], Host], ExecOnlyParamikoServer],
    tmp_path: Path,
) -> None:
    """A command that fails on the far side surfaces its stderr and exit status, read back over the same channel."""
    create_ssh_host, _server = paramiko_ssh_host_factory
    host = create_ssh_host("writer")
    destination = tmp_path / "config.json"
    destination.mkdir()

    with pytest.raises(MngrError, match=r"\(exit 1\): .*config\.json: Is a directory$"):
        host.write_file(destination, b"fresh")

    assert destination.is_dir()
    assert list(tmp_path.glob(".config.json.*")) == []


@pytest.mark.acceptance
@pytest.mark.timeout(60)
def test_write_file_over_a_real_sshd_lands_a_large_file_with_its_mode(
    ssh_host_factory: Callable[[str], Host],
    tmp_path: Path,
) -> None:
    """The same write against OpenSSH, which has to accept stdin bytes sent behind an exec request it has not answered."""
    host = ssh_host_factory("writer")
    destination = tmp_path / "landing dir" / "con'fig.bin"

    host.write_file(destination, _LARGE_WRITE_PAYLOAD, mode="0600")

    assert destination.read_bytes() == _LARGE_WRITE_PAYLOAD
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert [entry.name for entry in destination.parent.iterdir()] == [destination.name]


# Run Shell Command Tests


def test_run_simple_command(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test executing a simple command."""
    host, _ = host_with_temp_dir
    success, output = host._run_shell_command(StringCommand("echo hello"))
    assert success is True
    assert output.stdout == "hello"
    assert output.stderr == ""


def test_run_command_with_failure(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test command with non-zero exit code returns success=False."""
    host, _ = host_with_temp_dir
    success, output = host._run_shell_command(StringCommand("exit 42"))
    assert success is False


def test_run_command_with_stderr(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test command that writes to stderr."""
    host, _ = host_with_temp_dir
    success, output = host._run_shell_command(StringCommand("echo error >&2"))
    assert success is True
    assert output.stderr == "error"


def test_run_command_with_chdir(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test command with working directory using _chdir."""
    host, temp_dir = host_with_temp_dir
    success, output = host._run_shell_command(StringCommand("pwd"), _chdir=str(temp_dir))
    assert success is True
    assert output.stdout == str(temp_dir)


def test_run_command_with_env(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test command with environment variables using _env."""
    host, _ = host_with_temp_dir
    success, output = host._run_shell_command(
        StringCommand("echo $MY_TEST_VAR"),
        _env={"MY_TEST_VAR": "test_value"},
    )
    assert success is True
    assert output.stdout == "test_value"


def test_run_command_captures_multiline_output(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that multiline output is captured correctly."""
    host, _ = host_with_temp_dir
    success, output = host._run_shell_command(StringCommand("printf 'line1\\nline2\\nline3'"))
    assert success is True
    assert "line1" in output.stdout
    assert "line2" in output.stdout
    assert "line3" in output.stdout


def test_run_command_local_from_worker_thread(
    host_with_temp_dir: tuple[Host, Path],
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Local-host shell commands must work when issued from mngr_executor worker threads.

    Regression test for: pyinfra's LocalConnector uses gevent.subprocess.Popen,
    which attaches a libev SIGCHLD child watcher to the thread-local Hub. On
    Linux these watchers can only attach to the *default* event loop, so
    running a local command from a worker thread previously raised
    "child watchers are only available on the default loop". Host now bypasses
    pyinfra for local hosts and runs commands via the ConcurrencyGroup process
    runner instead.
    """
    host, _ = host_with_temp_dir
    with mngr_executor(parent_cg=active_concurrency_group, name="local-cmd-thread", max_workers=2) as executor:
        future = executor.submit(host._run_shell_command, StringCommand("echo from_worker"))
        success, output = future.result(timeout=30.0)
    assert success is True
    assert output.stdout == "from_worker"


# Read File Tests (Bytes)


def test_read_file_returns_bytes(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that read_file returns bytes."""
    host, temp_dir = host_with_temp_dir
    test_file = temp_dir / "test.bin"
    test_file.write_bytes(b"binary content")
    content = host.read_file(test_file)
    assert content == b"binary content"
    assert isinstance(content, bytes)


def test_read_nonexistent_file_raises(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that reading a nonexistent file raises FileNotFoundError."""
    host, _ = host_with_temp_dir
    with pytest.raises(FileNotFoundError):
        host.read_file(Path("/nonexistent/file/path/12345.txt"))


# Write File Tests (Bytes)


def test_write_file_accepts_bytes(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that write_file accepts bytes."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "new_test.bin"
    host.write_file(file_path, b"binary content")
    assert file_path.read_bytes() == b"binary content"


def test_write_file_creates_directories(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that write_file creates parent directories."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "subdir" / "nested" / "test.bin"
    host.write_file(file_path, b"content")
    assert file_path.read_bytes() == b"content"


def test_write_file_with_mode(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test writing a file with specific permissions."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "test.sh"
    host.write_file(file_path, b"#!/bin/bash\necho hello", mode="755")
    file_stat = file_path.stat()
    assert file_stat.st_mode & stat.S_IXUSR


# Read Text File Tests


def test_read_text_file_returns_string(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that read_text_file returns a string."""
    host, temp_dir = host_with_temp_dir
    test_file = temp_dir / "test.txt"
    test_file.write_text("test content")
    content = host.read_text_file(test_file)
    assert content == "test content"
    assert isinstance(content, str)


def test_read_text_file_with_unicode(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test reading a file with unicode content."""
    host, temp_dir = host_with_temp_dir
    test_file = temp_dir / "unicode.txt"
    test_file.write_text("Hello World! Special chars: plus plus")
    content = host.read_text_file(test_file)
    assert "Hello World" in content


# Write Text File Tests


def test_write_text_file_accepts_string(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that write_text_file accepts a string."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "new_test.txt"
    host.write_text_file(file_path, "test content")
    assert file_path.read_text() == "test content"


def test_write_text_file_overwrites_existing(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that write_text_file overwrites existing content."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "existing.txt"
    file_path.write_text("old content")
    host.write_text_file(file_path, "new content")
    assert file_path.read_text() == "new content"


def test_write_text_file_with_mode(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test writing a text file with specific permissions."""
    host, temp_dir = host_with_temp_dir
    file_path = temp_dir / "text_test.sh"
    host.write_text_file(file_path, "#!/bin/bash\necho hello", mode="755")
    file_stat = file_path.stat()
    assert file_stat.st_mode & stat.S_IXUSR


# Activity Configuration Tests


def test_get_default_activity_config(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting default activity config when no file exists."""
    host, _ = host_with_temp_dir
    config = host.get_activity_config()
    assert config.idle_mode == IdleMode.IO
    assert config.idle_timeout_seconds == 3600
    assert len(config.activity_sources) > 0


def test_set_and_get_activity_config(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test setting and getting activity config."""
    host, _ = host_with_temp_dir
    config = ActivityConfig(
        idle_timeout_seconds=7200,
        activity_sources=(
            ActivitySource.USER,
            ActivitySource.SSH,
            ActivitySource.CREATE,
            ActivitySource.START,
            ActivitySource.BOOT,
        ),
    )
    host.set_activity_config(config)

    retrieved = host.get_activity_config()
    assert retrieved.idle_mode == IdleMode.USER
    assert retrieved.idle_timeout_seconds == 7200


# Activity Time Tests


def test_record_boot_activity(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test recording boot activity."""
    host, _ = host_with_temp_dir
    host.record_activity(ActivitySource.BOOT)
    activity_time = host.get_reported_activity_time(ActivitySource.BOOT)
    assert activity_time is not None


def test_record_create_activity_on_host_raises(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that recording CREATE activity on host raises error.

    CREATE activity should only be recorded on agents, not hosts.
    """
    host, _ = host_with_temp_dir
    with pytest.raises(InvalidActivityTypeError):
        host.record_activity(ActivitySource.CREATE)


def test_invalid_activity_type_raises(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that recording invalid activity types on host raises error.

    Only BOOT activity is valid for host-level recording.
    """
    host, _ = host_with_temp_dir
    # USER activity is invalid
    with pytest.raises(InvalidActivityTypeError):
        host.record_activity(ActivitySource.USER)
    # CREATE activity is also invalid for hosts
    with pytest.raises(InvalidActivityTypeError):
        host.record_activity(ActivitySource.CREATE)
    # START activity is also invalid for hosts
    with pytest.raises(InvalidActivityTypeError):
        host.record_activity(ActivitySource.START)


# Cooperative Locking Tests


def test_acquire_and_release_lock(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test acquiring and releasing a lock."""
    host, _ = host_with_temp_dir
    with host.lock_cooperatively(timeout_seconds=5.0):
        lock_time = host.get_reported_lock_time()
        assert lock_time is not None


def test_is_lock_held_returns_false_when_no_lock_file(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that is_lock_held returns False when the lock file does not exist."""
    host, temp_dir = host_with_temp_dir
    lock_path = temp_dir / "host_lock"
    assert not lock_path.exists()
    assert host.is_lock_held() is False


def test_is_lock_held_returns_false_after_lock_released(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that is_lock_held returns False after a lock has been acquired and released.

    On local hosts the lock file persists after flock release, so this verifies
    that is_lock_held correctly distinguishes 'file exists' from 'lock held'.
    """
    host, temp_dir = host_with_temp_dir
    with host.lock_cooperatively(timeout_seconds=5.0):
        pass
    # Lock file still exists after release
    assert (temp_dir / "host_lock").exists()
    # But is_lock_held correctly reports it is not held
    assert host.is_lock_held() is False


def test_is_lock_held_returns_true_while_lock_held(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that is_lock_held returns True while another process holds the lock."""
    host, temp_dir = host_with_temp_dir
    lock_path = temp_dir / "host_lock"
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock():
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            lock_held.set()
            release_lock.wait()
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    thread = threading.Thread(target=hold_lock)
    thread.start()
    lock_held.wait()

    try:
        assert host.is_lock_held() is True
    finally:
        release_lock.set()
        thread.join()


def test_lock_timeout(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that lock times out when held by another process."""
    host, temp_dir = host_with_temp_dir
    lock_path = temp_dir / "host_lock"
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock():
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            lock_held.set()
            release_lock.wait()
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    thread = threading.Thread(target=hold_lock)
    thread.start()
    lock_held.wait()

    try:
        with pytest.raises(LockNotHeldError):
            with host.lock_cooperatively(timeout_seconds=0.1):
                pass
    finally:
        release_lock.set()
        thread.join()


@pytest.mark.acceptance
def test_remote_lock_cooperatively_releases_lock_on_error(
    ssh_host_factory: Callable[[str], Host],
) -> None:
    """On error, the remote flock releases (so the host can idle-shut-down)."""
    host = ssh_host_factory("lock-err-cleanup")
    assert not host.is_local

    with pytest.raises(RuntimeError):
        with host.lock_cooperatively(timeout_seconds=5.0):
            # The lock is held while inside the block.
            assert host.is_lock_held() is True
            raise RuntimeError("simulated failure")

    # After the error (without the debug flag), the lock is no longer held.
    assert host.is_lock_held() is False


# SIGKILLed processes are gone at once; this only caps the wait if something is badly wrong.
_LOCK_HOLDER_EXIT_TIMEOUT_SECONDS: Final[float] = 15.0


def _is_holding_file_open(process: psutil.Process, resolved_path: Path) -> bool:
    try:
        return any(Path(open_file.path) == resolved_path for open_file in process.open_files())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def _kill_other_processes_using_lock_file(lock_path: Path) -> int:
    """SIGKILL every other process that has the lock file open or names it in its command line, and return how many."""
    own_pid = os.getpid()
    resolved_lock_path = lock_path.resolve()
    processes = [
        process
        for process in psutil.process_iter(["cmdline"])
        if process.pid != own_pid
        and (
            any(str(lock_path) in argument for argument in process.info["cmdline"] or ())
            or _is_holding_file_open(process, resolved_lock_path)
        )
    ]
    for process in processes:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(processes, timeout=_LOCK_HOLDER_EXIT_TIMEOUT_SECONDS)
    return len(processes)


@contextmanager
def _detached_lock_holders_killed_on_exit(lock_path: Path) -> Generator[None, None, None]:
    """When the block exits, kill the detached lock holders, which outlive their SSH session and so the test's sshd."""
    try:
        yield
    finally:
        # One kill can miss a holder: the shell launching it names the lock file in its
        # command line, but may already have forked the holder when it is killed, and once
        # the holder has exec'd, only the lock file it has open identifies it.
        deadline = time.monotonic() + _LOCK_HOLDER_EXIT_TIMEOUT_SECONDS
        while _kill_other_processes_using_lock_file(lock_path) > 0:
            assert time.monotonic() < deadline, f"processes using {lock_path} keep appearing after repeated SIGKILLs"


@pytest.mark.acceptance
def test_remote_lock_cooperatively_retains_lock_on_error_when_env_var_set(
    ssh_host_factory: Callable[[str], Host],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the debug flag, a detached holder keeps the flock held after an error."""
    monkeypatch.setenv("MNGR_DEBUG_RETAIN_LOCK_FOR_FAILED_HOSTS_DURING_CREATE", "1")
    host = ssh_host_factory("lock-err-retain")
    assert not host.is_local

    with _detached_lock_holders_killed_on_exit(host.host_dir / "host_lock"):
        with pytest.raises(RuntimeError):
            with host.lock_cooperatively(timeout_seconds=5.0):
                raise RuntimeError("simulated failure")

        # The detached holder re-acquires the flock after our channel releases it, so
        # the lock remains held (the failed host will not idle-shut-down).
        wait_for(
            host.is_lock_held,
            timeout=10.0,
            poll_interval=0.2,
            error_message="detached debug holder never re-acquired the lock",
        )

    # Nothing holds the lock any more, so no holder is left running.
    assert host.is_lock_held() is False


@pytest.mark.acceptance
def test_an_agent_left_by_a_failed_create_reads_stopped_while_the_retained_lock_holder_lives(
    ssh_host_factory: Callable[[str], Host],
    temp_work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MNGR_DEBUG_RETAIN_LOCK_FOR_FAILED_HOSTS_DURING_CREATE", "1")
    host = ssh_host_factory("lock-err-left-agent")
    left_agents: list[AgentInterface] = []

    with _detached_lock_holders_killed_on_exit(host.host_dir / "host_lock"):
        with pytest.raises(RuntimeError):
            with host.lock_cooperatively(timeout_seconds=5.0):
                left_agents.append(
                    host.create_agent_state(
                        work_dir_path=temp_work_dir,
                        options=CreateAgentOptions(
                            name=AgentName("left-by-failed-create"),
                            agent_type=AgentTypeName("generic"),
                            command=CommandString("sleep 461903"),
                        ),
                    )
                )
                raise RuntimeError("simulated failed create")
        (left_agent,) = left_agents
        wait_for(
            host.is_lock_held,
            timeout=10.0,
            poll_interval=0.2,
            error_message="detached debug holder never re-acquired the lock",
        )
        wait_for(
            lambda: left_agent.get_lifecycle_state() == AgentLifecycleState.STOPPED,
            timeout=10.0,
            poll_interval=0.2,
            error_message="the agent left by the failed create kept reading STARTING under the retained holder",
        )
        is_lock_held_once_read_stopped = host.is_lock_held()

    assert is_lock_held_once_read_stopped


@pytest.mark.acceptance
def test_remote_lock_cooperatively_releases_lock_on_success(
    ssh_host_factory: Callable[[str], Host],
) -> None:
    """On success, the remote flock releases when the block exits."""
    host = ssh_host_factory("lock-success")
    assert not host.is_local

    with host.lock_cooperatively(timeout_seconds=5.0):
        # The lock is held while inside the block.
        assert host.is_lock_held() is True

    # After a clean exit, the lock is no longer held.
    assert host.is_lock_held() is False


# Certified Data Tests


def test_get_empty_certified_data(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting certified data when no file exists."""
    host, _ = host_with_temp_dir
    data = host.get_certified_data()
    assert data.idle_mode == IdleMode.IO
    assert data.idle_timeout_seconds == 3600
    assert data.plugin == {}


def test_set_and_get_plugin_data(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test setting and getting plugin data."""
    host, _ = host_with_temp_dir
    host.set_plugin_data("test_plugin", {"key": "value"})
    data = host.get_plugin_data("test_plugin")
    assert data == {"key": "value"}


def test_get_nonexistent_plugin_data(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting data for a plugin that doesn't exist."""
    host, _ = host_with_temp_dir
    data = host.get_plugin_data("nonexistent")
    assert data == {}


# Environment Variable Tests


def test_get_empty_env_vars(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting env vars when no file exists."""
    host, _ = host_with_temp_dir
    env = host.get_env_vars()
    assert env == {}


def test_set_and_get_env_vars(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test setting and getting environment variables."""
    host, _ = host_with_temp_dir
    host.set_env_vars({"FOO": "bar", "BAZ": "qux"})
    env = host.get_env_vars()
    assert env["FOO"] == "bar"
    assert env["BAZ"] == "qux"


def test_set_single_env_var(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test setting a single environment variable."""
    host, _ = host_with_temp_dir
    host.set_env_vars({"EXISTING": "value"})
    host.set_env_var("NEW", "new_value")
    env = host.get_env_vars()
    assert env["EXISTING"] == "value"
    assert env["NEW"] == "new_value"


def test_get_single_env_var(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting a single environment variable."""
    host, _ = host_with_temp_dir
    host.set_env_vars({"MY_VAR": "my_value"})
    value = host.get_env_var("MY_VAR")
    assert value == "my_value"


def test_get_nonexistent_env_var(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test getting a nonexistent environment variable."""
    host, _ = host_with_temp_dir
    value = host.get_env_var("NONEXISTENT")
    assert value is None


# Plugin State Files Tests


def test_set_and_get_plugin_state_file(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test setting and getting plugin state files."""
    host, _ = host_with_temp_dir
    host.set_reported_plugin_state_file_data("test_plugin", "state.txt", "plugin state")
    content = host.get_reported_plugin_state_file_data("test_plugin", "state.txt")
    assert content == "plugin state"


def test_list_plugin_state_files(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test listing plugin state files."""
    host, _ = host_with_temp_dir
    host.set_reported_plugin_state_file_data("test_plugin", "file1.txt", "content1")
    host.set_reported_plugin_state_file_data("test_plugin", "file2.txt", "content2")
    files = host.get_reported_plugin_state_files("test_plugin")
    assert "file1.txt" in files
    assert "file2.txt" in files


def test_list_nonexistent_plugin_files(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test listing files for a plugin that doesn't exist."""
    host, _ = host_with_temp_dir
    files = host.get_reported_plugin_state_files("nonexistent")
    assert files == []


# Host State Tests


def test_local_host_always_running(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that local host is always in RUNNING state."""
    host, _ = host_with_temp_dir
    state = host.get_state()
    assert state == HostState.RUNNING


def test_read_boot_info(host_with_temp_dir: tuple[Host, Path]) -> None:
    """read_boot_info returns a plausible past boot time and a positive uptime."""
    host, _ = host_with_temp_dir
    boot_info = host.read_boot_info()

    assert boot_info.boot_time is not None
    now = datetime.now(timezone.utc)
    assert boot_info.boot_time < now
    # Boot time should be within a reasonable range (not more than 1 year ago)
    one_year_ago = now - dt.timedelta(days=365)
    assert boot_info.boot_time > one_year_ago
    assert boot_info.uptime_seconds is not None
    assert boot_info.uptime_seconds > 0


def test_read_boot_info_boot_time_and_uptime_are_consistent(host_with_temp_dir: tuple[Host, Path]) -> None:
    """The boot time and uptime from one read_boot_info probe agree with each other."""
    host, _ = host_with_temp_dir
    boot_info = host.read_boot_info()

    assert boot_info.boot_time is not None
    assert boot_info.uptime_seconds is not None

    now = datetime.now(timezone.utc)
    expected_boot_time = now - dt.timedelta(seconds=boot_info.uptime_seconds)

    # Within a couple of seconds: macOS truncates the host-side uptime to integer
    # seconds, and a little time elapses between the host measurement and now() here.
    diff = abs((boot_info.boot_time - expected_boot_time).total_seconds())
    assert diff < 2.0, f"boot_time and uptime differ by {diff} seconds"


def test_reads_bounded_for_clamps_a_slow_command(host_with_temp_dir: tuple[Host, Path]) -> None:
    """An active read budget clamps a command's timeout so it self-terminates within the budget."""
    host, _ = host_with_temp_dir

    start = time.monotonic()
    with reads_bounded_for(2.0):
        result = host.execute_idempotent_command("sleep 36284")
    elapsed = time.monotonic() - start

    # The command was clamped and killed within the budget, not left to run for its full duration.
    assert elapsed < 20.0, f"command was not clamped: took {elapsed}s"
    assert not result.success


# Agent Creation and Start Tests


@pytest.mark.tmux
def test_unset_vars_applied_during_agent_start(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that unset_vars config is applied when starting agents."""
    config_with_unset = MngrConfig(
        default_host_dir=temp_host_dir,
        prefix=mngr_test_prefix,
        unset_vars=["HISTFILE", "PROFILE"],
    )

    mngr_ctx_with_unset = MngrContext(
        config=config_with_unset,
        pm=plugin_manager,
        profile_dir=temp_profile_dir,
        concurrency_group=active_concurrency_group,
    )
    provider_with_unset = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx_with_unset,
    )

    host = provider_with_unset.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("test-agent"),
            agent_type=AgentTypeName("generic"),
            # Background the sleep so the shell remains interactive for our echo commands
            command=CommandString("sleep 736249 &"),
        ),
    )

    host.start_agents([agent.id])

    session_name = f"{mngr_test_prefix}{agent.name}"
    quoted_session_target = TmuxSessionTarget(session_name=session_name).as_shell_arg()
    window_target = TmuxWindowTarget(session_name=session_name, window=0)
    quoted_window_target = window_target.as_shell_arg()

    # Wait for the tmux session to exist and the agent's command to have actually run. The
    # command is sourced from its launch script rather than typed, so the pane never shows the
    # command text; waiting on the backgrounded sleep instead proves the command really
    # executed, which a pane-text match would not (the script's path shows up in the pane even
    # in a "no such file or directory" failure line).
    def session_ready() -> bool:
        result = host.execute_idempotent_command(f"tmux has-session -t {quoted_session_target}")
        if not result.success:
            return False
        return host.execute_idempotent_command("pgrep -f 'sleep 736249'").success

    wait_for(session_ready, timeout=30.0, poll_interval=0.5, error_message="tmux session not ready")

    # Send Ctrl-C to kill the foreground sleep, returning control to the shell.
    # This lets us send echo commands to check environment variables.
    host.execute_stateful_command(f"tmux send-keys -t {quoted_window_target} C-c")

    # This was enabled in modal, but caused things to fail locally. I don't think we need or want this (and I did do a better job of waiting above by ensuring that the sleep text shows up)
    # # Wait for the shell prompt to return after Ctrl-C
    # def shell_ready() -> bool:
    #     capture_result = host.execute_command(f"tmux capture-pane -t '{session_name}' -p")
    #     return capture_result.success and ("$" in capture_result.stdout or "#" in capture_result.stdout)
    #
    # wait_for(shell_ready, error_message="Shell prompt not ready after Ctrl-C")

    host.execute_stateful_command(
        f"tmux send-keys -t {quoted_window_target} 'echo HISTFILE_VALUE=${{HISTFILE:-UNSET}}' Enter"
    )
    host.execute_stateful_command(
        f"tmux send-keys -t {quoted_window_target} 'echo PROFILE_VALUE=${{PROFILE:-UNSET}}' Enter"
    )

    def check_output() -> bool:
        output = capture_tmux_pane_content(host, window_target)
        if output is None:
            return False
        has_histfile = "HISTFILE_VALUE=UNSET" in output or "HISTFILE_VALUE=" in output
        has_profile = "PROFILE_VALUE=UNSET" in output or "PROFILE_VALUE=" in output
        return has_histfile and has_profile

    wait_for(
        check_output,
        timeout=30.0,
        poll_interval=0.5,
        error_message="Expected environment variables not found in tmux output",
    )

    host.stop_agents([agent.id])


@pytest.mark.tmux
def test_start_agent_runs_command_too_long_to_type_into_the_pane(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
    tmp_path: Path,
) -> None:
    """An agent command far longer than the pane's pty input buffer must still run in full.

    send-keys writes into the pane's pty, and a pty in canonical mode -- where a just-started
    shell sits until its line editor takes over -- silently discards input past its buffer (1KB
    on macOS) while still reporting success. A command of this length used to arrive truncated
    mid-token, leaving the pane shell blocked forever on an unterminated construct. The marker
    is written by the last statement of the command, so it appears only if every byte survived.
    """
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(name=ProviderInstanceName("local"), host_dir=per_host_dir, mngr_ctx=mngr_ctx)
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    marker_file = tmp_path / "long_command_marker"
    padding = "".join(f'export PAD_{idx}="padding value {idx}" && ' for idx in range(40))
    agent_command = f"{padding}printf survived > {marker_file}"
    assert len(agent_command) > 1024, "command must exceed the pty input buffer to exercise the regression"

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("long-command-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString(agent_command),
        ),
    )
    session_name = f"{mngr_test_prefix}{agent.name}"

    with tmux_session_cleanup(session_name):
        host.start_agents([agent.id])

        wait_for(
            lambda: marker_file.exists() and marker_file.read_text() == "survived",
            timeout=15.0,
            error_message="Long agent command did not run to completion (truncated on the way to the pane?)",
        )

        # The launch script the pane sourced must hold the command byte-for-byte.
        script_path = get_agent_state_dir_path(host.host_dir, agent.id) / _AGENT_LAUNCH_SCRIPT_NAME
        assert host.read_text_file(script_path) == agent_command + "\n"


def _create_fit_mode_agent(host: Host, temp_work_dir: Path, agent_name_prefix: str) -> AgentInterface:
    """Create an agent that starts in the default (fit) sizing mode, with the SIGWINCH hooks installed."""
    return host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName(f"{agent_name_prefix}-{get_short_random_string()}"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 583016"),
        ),
    )


def _agent_window_target(host: Host, session_name: str) -> str:
    return TmuxWindowTarget(
        session_name=session_name, window=host.mngr_ctx.config.tmux.primary_window_name
    ).as_shell_arg()


def _fire_client_resized_hook(host: Host, session_name: str) -> None:
    """Run the session's client-resized hook.

    ``set-hook -R`` runs it from a command client that has no geometry, so the hook passes an
    empty client width and height to the script.
    """
    result = host.execute_stateful_command(
        f"tmux set-hook -R -t {_agent_window_target(host, session_name)} client-resized"
    )
    assert result.success, result.stderr


@pytest.mark.tmux
def test_sigwinch_resize_hook_fits_the_pinned_agent_window(
    host_with_temp_dir: tuple[Host, Path],
    temp_work_dir: Path,
) -> None:
    """The client-resized hook runs the installed script, which fits the pinned agent window.

    The hook passes no client width, so the script floors the width to its minimum.
    """
    host, host_dir = host_with_temp_dir
    install_packaged_script_on_host(
        host,
        module=mngr_resources,
        filename=_SIGWINCH_PANES_SCRIPT_NAME,
        dest=host_dir / "commands" / _SIGWINCH_PANES_SCRIPT_NAME,
    )
    agent = _create_fit_mode_agent(host, temp_work_dir, "sigwinch-fit")
    window_target = _agent_window_target(host, agent.session_name)

    def is_window_fitted() -> bool:
        result = host.execute_idempotent_command(f"tmux display-message -p -t {window_target} '#{{window_width}}'")
        return result.success and result.stdout.strip() == "80"

    with tmux_session_cleanup(agent.session_name):
        host.start_agents([agent.id])
        _fire_client_resized_hook(host, agent.session_name)

        wait_for(is_window_fitted, timeout=15.0, error_message="client-resized hook did not fit the agent window")


def _processes_running_path(path: Path) -> list[psutil.Process]:
    """Live processes with ``path`` in their command line (the hook's shell wrapper included)."""
    return [
        process
        for process in psutil.process_iter(["cmdline"])
        if any(str(path) in arg for arg in process.info["cmdline"] or ())
    ]


@pytest.mark.tmux
def test_sigwinch_hook_failure_leaves_every_pane_out_of_view_mode(
    host_with_temp_dir: tuple[Host, Path],
    temp_work_dir: Path,
) -> None:
    """A failing hook script must not put any pane into tmux view mode, which covers it until dismissed."""
    host, host_dir = host_with_temp_dir
    script_path = host_dir / "commands" / _SIGWINCH_PANES_SCRIPT_NAME
    started_marker = host_dir / "sigwinch_hook_started"
    release_marker = host_dir / "sigwinch_hook_release"
    failing_script = (
        "#!/usr/bin/env bash\n"
        "echo output-that-must-stay-hidden\n"
        f"touch {shlex.quote(str(started_marker))}\n"
        f"while [ ! -e {shlex.quote(str(release_marker))} ]; do sleep 0.1; done\n"
        "exit 1\n"
    )
    host.write_file(script_path, failing_script.encode(), mode="0755")
    agent = _create_fit_mode_agent(host, temp_work_dir, "sigwinch-fail")

    with tmux_session_cleanup(agent.session_name):
        host.start_agents([agent.id])
        try:
            _fire_client_resized_hook(host, agent.session_name)
            wait_for(started_marker.exists, timeout=15.0, error_message="client-resized hook did not run the script")
            hook_processes = _processes_running_path(script_path)
            assert hook_processes
        finally:
            release_marker.touch()
        # Returns only once tmux has reaped the hook job, so tmux has seen it exit before the panes are read.
        _, still_running = psutil.wait_procs(hook_processes, timeout=15.0)
        assert not still_running

        pane_modes = host.execute_idempotent_command("tmux list-panes -a -F '#{pane_in_mode}'")
        assert pane_modes.success, pane_modes.stderr
        assert set(pane_modes.stdout.split()) == {"0"}


# Agent Start/Stop Process Tests


def _collect_pane_pids(host: Host, session_name: str) -> list[str]:
    """Collect all pane PIDs and their descendant PIDs for a tmux session (across all windows)."""
    return host._collect_session_pids(session_name, [], None)


@pytest.mark.flaky
def test_procps_ps_command_available() -> None:
    """Verify that the `ps` command from procps is available.

    The procps package provides essential process utilities (ps, pgrep, pkill).
    Without it, process management in stop_agents() and process verification in tests fail.
    This test exists to validate that the container environment includes procps.
    """
    result = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    if result.returncode != 0:
        logger.warning("PROCPS TEST FAILED: 'ps aux' returned {}", result.returncode)
        logger.warning("stderr: {}", result.stderr)
        logger.warning("The procps package is likely not installed. Install with: apt-get install procps")
        raise AssertionError(f"ps aux failed: {result.stderr}")

    # Verify we get reasonable output (should include at least our own process)
    if "PID" not in result.stdout and len(result.stdout.strip().split("\n")) <= 1:
        logger.warning("PROCPS TEST FAILED: 'ps aux' output looks wrong, stdout: {}", result.stdout)
        raise AssertionError("ps aux output invalid")


@pytest.mark.flaky
@pytest.mark.tmux
def test_stop_agent_kills_single_pane_processes(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that stop_agents kills all processes in a single-pane session."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("stop-test-single"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 1001 & sleep 1001 & sleep 1001 & wait"),
        ),
    )

    host.start_agents([agent.id])
    session_name = f"{mngr_test_prefix}{agent.name}"

    success, output = host._run_shell_command(StringCommand("tmux list-sessions -F '#{session_name}' 2>/dev/null"))
    assert success
    assert session_name in output.stdout

    # Capture specific PIDs before stopping so we can verify they are killed
    pids_to_check = _collect_pane_pids(host, session_name)
    assert len(pids_to_check) > 0

    host.stop_agents([agent.id], timeout_seconds=3.0)

    def check_cleanup() -> bool:
        success, output = host._run_shell_command(StringCommand("tmux list-sessions -F '#{session_name}' 2>/dev/null"))
        session_killed = session_name not in output.stdout
        # Check that the specific PIDs from this test are dead
        for pid in pids_to_check:
            success_kill, _ = host._run_shell_command(StringCommand(f"kill -0 {pid} 2>/dev/null"))
            if success_kill:
                return False
        return session_killed

    wait_for(check_cleanup, timeout=10, error_message="Agent session and processes not cleaned up after stop")


@pytest.mark.tmux
def test_stop_agent_does_not_kill_prefix_matched_session(
    temp_host_dir: Path,
    per_host_dir: Path,
    tmp_path: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that stopping agent 'foo' does not kill agent 'foo-bar'.

    tmux's -t flag does prefix matching when no exact match is found.
    Without the = prefix for exact matching, killing session 'mngr_foo'
    after it has already exited would prefix-match to 'mngr_foo-bar' and
    kill the wrong agent.
    """
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    work_dir_short = tmp_path / "work_short"
    work_dir_short.mkdir()
    work_dir_long = tmp_path / "work_long"
    work_dir_long.mkdir()

    # Create two agents where one name is a prefix of the other
    agent_short = host.create_agent_state(
        work_dir_path=work_dir_short,
        options=CreateAgentOptions(
            name=AgentName("pfx"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 1000"),
        ),
    )
    agent_long = host.create_agent_state(
        work_dir_path=work_dir_long,
        options=CreateAgentOptions(
            name=AgentName("pfx-bar"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 1000"),
        ),
    )

    host.start_agents([agent_short.id])
    host.start_agents([agent_long.id])

    session_short = f"{mngr_test_prefix}{agent_short.name}"
    session_long = f"{mngr_test_prefix}{agent_long.name}"

    with tmux_session_cleanup(session_short), tmux_session_cleanup(session_long):
        # Verify both sessions exist
        success, output = host._run_shell_command(StringCommand("tmux list-sessions -F '#{session_name}' 2>/dev/null"))
        assert success
        assert session_short in output.stdout
        assert session_long in output.stdout

        # Kill the short-named session directly (simulating it being cleaned up
        # before stop_agents runs, which is the exact race condition in the bug)
        host._run_shell_command(StringCommand(f"tmux kill-session -t '={session_short}' 2>/dev/null"))

        # Now stop the short agent -- it should NOT kill the long agent's session
        host.stop_agents([agent_short.id], timeout_seconds=3.0)

        # The long-named session must still be alive
        success, _ = host._run_shell_command(StringCommand(f"tmux has-session -t '={session_long}' 2>/dev/null"))
        assert success, (
            f"Session '{session_long}' was killed by stop_agents targeting '{session_short}' -- "
            f"tmux prefix matching is not being prevented"
        )


@pytest.mark.flaky
@pytest.mark.tmux
def test_stop_agent_kills_multi_pane_processes(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that stop_agents kills all processes in a multi-pane session."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("stop-test-multi"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 1000"),
        ),
    )

    host.start_agents([agent.id])
    session_name = f"{mngr_test_prefix}{agent.name}"

    quoted_window_target = TmuxWindowTarget(session_name=session_name, window=0).as_shell_arg()
    host._run_shell_command(StringCommand(f"tmux split-window -t {quoted_window_target} 'sleep 2000'"))
    host._run_shell_command(StringCommand(f"tmux split-window -t {quoted_window_target} 'sleep 3000'"))

    success, output = host._run_shell_command(
        StringCommand(f"tmux list-panes -t {quoted_window_target} 2>/dev/null | wc -l")
    )
    assert success
    pane_count = int(output.stdout.strip())
    assert pane_count == 3

    # Capture specific PIDs before stopping so we can verify they are killed
    pids_to_check = _collect_pane_pids(host, session_name)
    assert len(pids_to_check) > 0

    host.stop_agents([agent.id], timeout_seconds=3.0)

    def check_cleanup() -> bool:
        success, output = host._run_shell_command(StringCommand("tmux list-sessions -F '#{session_name}' 2>/dev/null"))
        session_killed = session_name not in output.stdout
        # Check that the specific PIDs from this test are dead
        for pid in pids_to_check:
            success_kill, _ = host._run_shell_command(StringCommand(f"kill -0 {pid} 2>/dev/null"))
            if success_kill:
                return False
        return session_killed

    wait_for(
        check_cleanup, timeout=10, error_message="Multi-pane agent session and processes not cleaned up after stop"
    )


@pytest.mark.tmux
@pytest.mark.skipif(
    is_macos(),
    reason="the MNGR_AGENT_ID env sweep is Linux-only; macOS matches only orphaned helpers, by their arguments",
)
def test_stop_agent_kills_orphaned_processes_by_env_marker(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
    tmp_path: Path,
) -> None:
    """stop_agents must kill processes whose ancestor died and reparented them to PID 1.

    Reproduces the bug where children of an OOM-killed/SIGKILLed pane process (e.g.
    playwright-mcp left over after a claude crash) were missed by the pane-descendant
    walk in _collect_session_pids and so survived `mngr stop`. The fix scans by
    MNGR_AGENT_ID env var, which the agent's env file exports into every spawned
    process and which is preserved across reparenting.

    The orphan is spawned from inside the agent's tmux pane (via the agent's own
    command) so MNGR_AGENT_ID is inherited via the real production path -- the
    env file sourced with `set -a`. This validates the load-bearing assumption
    of the fix end-to-end: if `set -a` is removed or env propagation breaks, the
    orphan won't carry MNGR_AGENT_ID and the env-scan kill silently no-ops.
    """
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    # Spawn the orphan as part of the agent's command so it inherits MNGR_AGENT_ID
    # via the agent's env file (sourced with `set -a` when the pane shell starts).
    # The (...) subshell backgrounds a sleep, records its pid, and exits --
    # leaving the sleep reparented to PID 1. The trailing `sleep 1000` keeps the
    # agent process alive so stop_agents has something to stop.
    #
    # Note: do NOT use `setsid` here. `setsid` is a pgleader so it forks
    # internally and exits the intermediate process; bash's `$!` would then
    # report the dead intermediate's PID rather than the actual sleep, and the
    # PID would be reused or zombied by the time the test reads environ. The
    # production bug scenario (claude crash leaves npm/playwright children) does
    # not involve setsid -- regular forked children also reparent to PID 1 when
    # their parent dies, which is what `&` from a subshell models here.
    marker_file = tmp_path / "orphan_pid"
    agent_command = (
        f"(sleep 8472 </dev/null >/dev/null 2>&1 & echo $! > {marker_file}) </dev/null >/dev/null 2>&1; sleep 1000"
    )

    options = CreateAgentOptions(
        name=AgentName("orphan-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString(agent_command),
    )
    agent = host.create_agent_state(work_dir_path=temp_work_dir, options=options)
    # provision_agent is what writes the agent env file (MNGR_AGENT_ID etc.).
    # Without it the pane shell's `set -a; . agent_env` sources nothing and the
    # orphan inherits no marker -- exactly the failure mode the assertion below
    # is guarding against.
    host.provision_agent(agent, options, mngr_ctx)
    session_name = f"{mngr_test_prefix}{agent.name}"

    # Wrap in tmux_session_cleanup so the foreground `sleep 1000` and tmux
    # session are always torn down. The reparented `sleep 8472` is by design
    # NOT a pane descendant, so tmux_session_cleanup alone won't kill it -- the
    # inner try/finally below handles that case explicitly.
    with tmux_session_cleanup(session_name):
        host.start_agents([agent.id])

        wait_for(
            lambda: marker_file.exists() and marker_file.read_text().strip() != "",
            timeout=15.0,
            error_message="Orphan PID marker file was not written",
        )
        orphan_pid = marker_file.read_text().strip()
        assert orphan_pid.isdigit(), f"Expected numeric pid, got {orphan_pid!r}"

        try:
            success, _ = host._run_shell_command(StringCommand(f"kill -0 {orphan_pid} 2>/dev/null"))
            assert success, f"Orphan process {orphan_pid} should be alive before stop"

            # Validate the load-bearing assumption: MNGR_AGENT_ID was inherited by the
            # orphan through the agent's env file. If this fails, the env-scan fix would
            # silently no-op in production even though its own logic is correct -- the
            # env propagation chain (set -a in build_source_env_shell_commands) is what
            # matters.
            success, _ = host._run_shell_command(
                StringCommand(f"grep -qza '^MNGR_AGENT_ID={agent.id}' /proc/{orphan_pid}/environ")
            )
            assert success, (
                f"Orphan {orphan_pid} does not have MNGR_AGENT_ID={agent.id} in its environ. "
                f"The agent env file `set -a` chain that this fix depends on is broken."
            )

            # Sanity-check: orphan is NOT a descendant of any pane PID. This is what makes
            # it invisible to the old pane-descendant walk and is precisely the case the
            # env-scan fix addresses.
            pane_descendant_pids = host._collect_session_pids(session_name, [], None)
            assert orphan_pid not in pane_descendant_pids, (
                f"Test setup invalid: orphan {orphan_pid} is in pane descendants "
                f"{pane_descendant_pids}; reparenting did not occur"
            )

            host.stop_agents([agent.id], timeout_seconds=3.0)

            def orphan_is_dead() -> bool:
                success, _ = host._run_shell_command(StringCommand(f"kill -0 {orphan_pid} 2>/dev/null"))
                return not success

            wait_for(
                orphan_is_dead,
                timeout=10,
                error_message=f"Orphan process {orphan_pid} (MNGR_AGENT_ID={agent.id}) "
                f"survived stop_agents -- env-scan fallback failed",
            )
        finally:
            # Belt-and-braces: SIGKILL the orphan unconditionally. On the success
            # path it's already dead (ESRCH is harmless); on a failure path this
            # is what prevents the reparented sleep from outliving the test,
            # since it has no parent to reap it and is invisible to the
            # pane-descendant walk that tmux_session_cleanup performs.
            host._run_shell_command(StringCommand(f"kill -KILL {orphan_pid} 2>/dev/null || true"))


@contextmanager
def _agent_leaving_orphan(
    host: Host, work_dir: Path, pid_file: Path, orphan_command: str
) -> Generator[tuple[AgentInterface, psutil.Process], None, None]:
    """Start an agent whose command leaves ``orphan_command`` running outside its panes; kill the orphan on exit."""
    options = CreateAgentOptions(
        name=AgentName("orphan-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString(
            f"({orphan_command} </dev/null >/dev/null 2>&1 & echo $! > {pid_file}) </dev/null >/dev/null 2>&1; "
            "sleep 1000"
        ),
    )
    agent = host.create_agent_state(work_dir_path=work_dir, options=options)
    host.provision_agent(agent, options, host.mngr_ctx)
    host.start_agents([agent.id])
    wait_for(
        lambda: pid_file.exists() and pid_file.read_text().strip() != "",
        timeout=15.0,
        error_message="Orphan pid file was not written",
    )
    orphan = psutil.Process(int(pid_file.read_text()))
    try:
        assert str(orphan.pid) not in host._collect_session_pids(agent.session_name, [], None), (
            f"Test setup invalid: orphan {orphan.pid} is still a pane descendant"
        )
        yield agent, orphan
    finally:
        host._run_shell_command(StringCommand(f"kill -KILL {orphan.pid} 2>/dev/null || true"))


@pytest.mark.tmux
def test_stop_agents_kills_orphaned_helper_in_agent_commands_dir(
    local_host: Host, temp_work_dir: Path, tmp_path: Path
) -> None:
    """stop_agents kills an orphaned shell whose arguments name the agent's commands dir, like its supervisor."""
    helper = "bash -c 'while :; do sleep 1; done' \"$MNGR_AGENT_STATE_DIR/commands/helper.sh\""
    with _agent_leaving_orphan(local_host, temp_work_dir, tmp_path / "orphan_pid", helper) as (agent, orphan):
        local_host.stop_agents([agent.id], timeout_seconds=3.0)
        wait_for(
            lambda: not psutil.pid_exists(orphan.pid),
            timeout=10.0,
            error_message=f"Orphaned helper {orphan.pid} survived stop_agents",
        )


@pytest.mark.tmux
@pytest.mark.skipif(not is_macos(), reason="Linux reaps every process carrying MNGR_AGENT_ID by design")
def test_stop_agents_on_macos_spares_non_helper_orphan_naming_agent_commands_dir(
    local_host: Host, temp_work_dir: Path, tmp_path: Path
) -> None:
    """On macOS stop_agents spares an orphan that is not a helper binary, like an editor on a file in commands/."""
    pause = f"{shlex.quote(sys.executable)} -c 'import signal; signal.pause()'"
    editor = f'{pause} "$MNGR_AGENT_STATE_DIR/commands/notes.txt"'
    with _agent_leaving_orphan(local_host, temp_work_dir, tmp_path / "orphan_pid", editor) as (agent, orphan):
        assert orphan.environ().get("MNGR_AGENT_ID") == str(agent.id), (
            f"Test setup invalid: orphan {orphan.pid} does not carry MNGR_AGENT_ID={agent.id}"
        )
        local_host.stop_agents([agent.id], timeout_seconds=3.0)
        assert orphan.is_running() and orphan.status() != psutil.STATUS_ZOMBIE, (
            f"stop_agents killed orphan {orphan.pid}, which is not one of the agent's helpers"
        )


def _make_local_host_for_tmux_isolation(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Host:
    """Build a local Host whose tmux commands hit a private, empty server socket.

    ``TMUX_TMPDIR`` moves the default tmux socket directory, and host commands
    inherit this process's environment, so every tmux invocation in the test (the
    host's and the test's own) shares one fresh server that no other test touches.
    ``TMUX`` is cleared so a test runner started inside a tmux client cannot
    redirect commands to that outer server.
    """
    tmux_tmpdir = tmp_path / "tmux-isolated"
    tmux_tmpdir.mkdir()
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmpdir))
    monkeypatch.delenv("TMUX", raising=False)
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    return host


def _isolated_tmux_server_pid(host: Host) -> str:
    """Return the pid of the (isolated) tmux server the host's commands talk to."""
    success, output = host._run_shell_command(StringCommand('tmux display-message -p "#{pid}"'))
    assert success, "Could not query the isolated tmux server for its pid"
    server_pid = output.stdout.strip()
    assert server_pid.isdigit(), f"Expected numeric tmux server pid, got {server_pid!r}"
    return server_pid


@pytest.mark.tmux
@pytest.mark.skipif(
    is_macos(),
    reason="a server branded with MNGR_AGENT_ID is at risk only from the Linux env sweep, which reads /proc",
)
def test_stop_agents_spares_shared_tmux_server_branded_with_agent_env(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """stop_agents must not kill a shared tmux server whose environ carries the agent's marker.

    The tmux server inherits the environment of whichever process forks it. When that
    was an agent-context ``mngr start`` (the workspace template's boot units source the
    system-services agent's env before relaunching it), the server's environ carries
    that agent's MNGR_AGENT_ID -- and the env sweep in stop_agents then swept up the
    server, killing every agent session on the host at once (observed fleet-wide on
    production imbue_cloud workspaces, 2026-08). The sweep must exempt the server while
    still reaping ordinary marked processes.
    """
    host = _make_local_host_for_tmux_isolation(
        temp_host_dir,
        per_host_dir,
        temp_profile_dir,
        plugin_manager,
        mngr_test_prefix,
        active_concurrency_group,
        monkeypatch,
        tmp_path,
    )

    options = CreateAgentOptions(
        name=AgentName("branded-server-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1000"),
    )
    agent = host.create_agent_state(work_dir_path=temp_work_dir, options=options)
    host.provision_agent(agent, options, host.mngr_ctx)
    session_name = f"{mngr_test_prefix}{agent.name}"
    anchor_session = f"{mngr_test_prefix}server-anchor"

    try:
        # Fork the isolated server from a shell that carries the agent's marker --
        # the exact shape the boot units produce. The anchor session stands in for
        # another agent's session that must survive this agent's stop; its pane
        # command strips the marker because a pane forked by the branded server
        # inherits the server's environ, whereas a real sibling agent's pane
        # re-execs through its own env file and so carries its *own* id, not the
        # stopped agent's.
        success, _ = host._run_shell_command(
            StringCommand(
                f"MNGR_AGENT_ID={agent.id} tmux new-session -d -s {shlex.quote(anchor_session)} "
                f"'env -u MNGR_AGENT_ID sleep 1000'"
            )
        )
        assert success, "Could not fork the branded tmux server"
        server_pid = _isolated_tmux_server_pid(host)

        # Validate the load-bearing setup: the server really is branded, and really
        # is the shared server by process name (the exemption keys on comm).
        success, _ = host._run_shell_command(
            StringCommand(f"grep -qza '^MNGR_AGENT_ID={agent.id}' /proc/{server_pid}/environ")
        )
        assert success, f"Server {server_pid} is not branded with MNGR_AGENT_ID; test setup is broken"
        success, output = host._run_shell_command(StringCommand(f"cat /proc/{server_pid}/comm"))
        assert success and output.stdout.strip() == "tmux: server", (
            f"Expected comm 'tmux: server' for pid {server_pid}, got {output.stdout.strip()!r}; "
            f"the comm-based exemption cannot work on this tmux build"
        )

        host.start_agents([agent.id])
        wait_for(
            lambda: host._run_shell_command(
                StringCommand(f"tmux has-session -t {TmuxSessionTarget(session_name=session_name).as_shell_arg()}")
            )[0],
            timeout=15.0,
            error_message="Agent session did not appear on the shared server",
        )

        host.stop_agents([agent.id], timeout_seconds=3.0)

        # The agent's own session must be gone...
        success, _ = host._run_shell_command(
            StringCommand(
                f"tmux has-session -t {TmuxSessionTarget(session_name=session_name).as_shell_arg()} 2>/dev/null"
            )
        )
        assert not success, "Stopped agent's tmux session should be gone"
        # ...while the branded server, and every other session on it, survives.
        success, _ = host._run_shell_command(StringCommand(f"kill -0 {server_pid} 2>/dev/null"))
        assert success, (
            f"Shared tmux server {server_pid} was killed by stop_agents -- the env sweep "
            f"swept up the server and took every agent session with it"
        )
        success, _ = host._run_shell_command(
            StringCommand(
                f"tmux has-session -t {TmuxSessionTarget(session_name=anchor_session).as_shell_arg()} 2>/dev/null"
            )
        )
        assert success, "Bystander session on the shared server did not survive the stop"
    finally:
        # The whole server is private to this test (TMUX_TMPDIR), so kill-server is
        # both safe and the only teardown that also reaps the anchor session's sleep.
        host._run_shell_command(StringCommand("tmux kill-server 2>/dev/null || true"))


@pytest.mark.tmux
def test_stop_agents_spares_tmux_server_forked_by_the_agents_own_start(
    local_host: Host, tmp_path: Path, mngr_test_prefix: str
) -> None:
    """stop_agents spares the shared tmux server the agent's start forked, though its arguments name the commands dir."""
    agent_id = AgentId.generate()
    agent_commands_dir_marker = f"/agents/{agent_id}/commands/"
    work_dir = tmp_path / f"project{agent_commands_dir_marker}work"
    work_dir.mkdir(parents=True)
    options = CreateAgentOptions(
        agent_id=agent_id,
        name=AgentName("server-forking-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1000"),
    )
    agent = local_host.create_agent_state(work_dir_path=work_dir, options=options)
    local_host.provision_agent(agent, options, local_host.mngr_ctx)
    local_host.start_agents([agent.id])
    server = psutil.Process(int(_isolated_tmux_server_pid(local_host)))
    assert agent_commands_dir_marker in " ".join(server.cmdline()), (
        f"Test setup invalid: tmux server {server.pid} arguments do not name {agent_commands_dir_marker}"
    )
    bystander_session = f"{mngr_test_prefix}bystander"
    success, _ = local_host._run_shell_command(
        StringCommand(f"tmux new-session -d -s {shlex.quote(bystander_session)} 'sleep 1000'")
    )
    assert success, "Could not start the bystander session"

    local_host.stop_agents([agent.id], timeout_seconds=3.0)

    assert server.is_running() and server.status() != psutil.STATUS_ZOMBIE, (
        f"stop_agents killed the shared tmux server {server.pid}, and every session on it"
    )
    success, _ = local_host._run_shell_command(
        StringCommand(f"tmux has-session -t {TmuxSessionTarget(session_name=bystander_session).as_shell_arg()}")
    )
    assert success, "Bystander session on the shared server did not survive the stop"


@pytest.mark.tmux
@pytest.mark.skipif(
    is_macos(),
    reason="asserting on the server's environ requires /proc; the sweep this guards is Linux-only by design",
)
def test_start_agent_does_not_brand_forked_tmux_server_with_agent_env(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A tmux server forked by start_agents must not inherit MNGR_AGENT_ID from mngr's env.

    Simulates the boot-unit path: mngr itself runs with the agent's env exported
    (``set -a; . <agent env>; mngr start ...``). The launch command unsets the marker
    before ``tmux new-session``, so a server it forks is never branded as one agent's
    process -- the prevention half of the exemption tested above.
    """
    host = _make_local_host_for_tmux_isolation(
        temp_host_dir,
        per_host_dir,
        temp_profile_dir,
        plugin_manager,
        mngr_test_prefix,
        active_concurrency_group,
        monkeypatch,
        tmp_path,
    )

    options = CreateAgentOptions(
        name=AgentName("unbranded-server-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1000"),
    )
    agent = host.create_agent_state(work_dir_path=temp_work_dir, options=options)
    host.provision_agent(agent, options, host.mngr_ctx)
    session_name = f"{mngr_test_prefix}{agent.name}"

    # From here on, mngr's own process env carries the marker, exactly as under the
    # boot units. The host's shell commands inherit it.
    monkeypatch.setenv("MNGR_AGENT_ID", str(agent.id))

    with tmux_session_cleanup(session_name):
        host.start_agents([agent.id])
        wait_for(
            lambda: host._run_shell_command(
                StringCommand(f"tmux has-session -t {TmuxSessionTarget(session_name=session_name).as_shell_arg()}")
            )[0],
            timeout=15.0,
            error_message="Agent session did not appear",
        )
        try:
            server_pid = _isolated_tmux_server_pid(host)
            success, _ = host._run_shell_command(
                StringCommand(f"grep -qza '^MNGR_AGENT_ID=' /proc/{server_pid}/environ")
            )
            assert not success, (
                f"Freshly-forked tmux server {server_pid} inherited MNGR_AGENT_ID from "
                f"mngr's environment; a later stop of this agent would kill the server"
            )
        finally:
            host._run_shell_command(StringCommand("tmux kill-server 2>/dev/null || true"))


@pytest.mark.tmux
def test_start_agent_creates_process_group(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that start_agents creates tmux sessions in their own process group."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("pgid-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847263"),
        ),
    )

    host.start_agents([agent.id])
    session_name = f"{mngr_test_prefix}{agent.name}"

    try:
        success, output = host._run_shell_command(
            StringCommand(
                f"tmux list-panes -t {TmuxWindowTarget(session_name=session_name, window=0).as_shell_arg()}"
                " -F '#{pane_pid}' 2>/dev/null"
            )
        )
        assert success
        pane_pid = output.stdout.strip()
        assert pane_pid

        # Get process group ID using platform-specific method
        if is_macos():
            # macOS: use ps command
            success, output = host._run_shell_command(StringCommand(f"ps -o pgid= -p {pane_pid}"))
            assert success, f"Failed to get pgid for pid {pane_pid}"
        else:
            # Linux: use /proc filesystem (5th field in /proc/<pid>/stat is pgid)
            success, output = host._run_shell_command(
                StringCommand(f"cat /proc/{pane_pid}/stat 2>/dev/null | cut -d' ' -f5")
            )
            assert success, f"Failed to read pgid from /proc/{pane_pid}/stat"
        pgid = output.stdout.strip()
        assert pgid, "Process group ID should not be empty"
        assert pgid.isdigit(), f"Process group ID should be numeric, got: {pgid}"
    finally:
        host.stop_agents([agent.id])


@pytest.mark.tmux
def test_start_agent_starts_process_activity_monitor(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that start_agents launches a process activity monitor that writes PROCESS activity."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("activity-monitor-test"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 847291"),
        ),
    )

    host.start_agents([agent.id])

    try:
        # The process activity monitor should write process activity within ~5-6 seconds
        activity_path = host.host_dir / "agents" / str(agent.id) / "activity" / "process"

        # Wait until the file exists AND has valid JSON content. The writer
        # creates the file then writes to it, so there is a brief window where
        # the file exists but is empty.
        data: dict = {}

        def activity_file_has_content() -> bool:
            nonlocal data
            if not activity_path.exists():
                return False
            content = activity_path.read_text()
            if not content.strip():
                return False
            try:
                data = json.loads(content)
                return True
            except json.JSONDecodeError:
                return False

        wait_for(activity_file_has_content, timeout=10.0, error_message="process activity file not created or empty")
        assert "time" in data
        # Time should be an integer (milliseconds since epoch)
        assert isinstance(data["time"], int)
        # Should be a reasonable timestamp (after year 2020, which is 1577836800000 ms)
        assert data["time"] > 1577836800000
        # Should also have debugging fields
        assert "pane_pid" in data
        assert "agent_id" in data
    finally:
        host.stop_agents([agent.id])


# Additional Commands Tests


def test_additional_commands_stored_in_agent_data(
    host_with_temp_dir: tuple[Host, Path],
    temp_work_dir: Path,
) -> None:
    """Test that additional_commands are stored in the agent's data.json."""
    host, _temp_dir = host_with_temp_dir

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("additional-cmds-stored"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 892741"),
            additional_commands=(
                NamedCommand(command=CommandString("echo additional-cmd-1"), window_name=None),
                NamedCommand(command=CommandString("echo additional-cmd-2"), window_name="custom-window"),
            ),
        ),
    )

    # Read the data.json file and verify additional_commands are stored
    data_path = host.host_dir / "agents" / str(agent.id) / "data.json"
    data = json.loads(data_path.read_text())

    assert "additional_commands" in data
    assert data["additional_commands"] == [
        {"command": "echo additional-cmd-1", "window_name": None},
        {"command": "echo additional-cmd-2", "window_name": "custom-window"},
    ]


@pytest.mark.tmux
def test_start_agent_creates_additional_tmux_windows(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that start_agents creates additional tmux windows for additional_commands."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("additional-windows"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 764821"),
            additional_commands=(
                NamedCommand(command=CommandString("sleep 764822"), window_name=None),
                NamedCommand(command=CommandString("sleep 764823"), window_name=None),
            ),
        ),
    )

    host.start_agents([agent.id])
    session_name = f"{mngr_test_prefix}{agent.name}"

    try:
        # Verify the session was created
        success, output = host._run_shell_command(StringCommand("tmux list-sessions -F '#{session_name}' 2>/dev/null"))
        assert success
        assert session_name in output.stdout

        # Verify we have 3 windows (main + 2 additional)
        success, output = host._run_shell_command(
            StringCommand(f"tmux list-windows -t '={session_name}' -F '#{{window_name}}' 2>/dev/null")
        )
        assert success
        windows = output.stdout.strip().split("\n")
        assert len(windows) == 3, f"Expected 3 windows, got {len(windows)}: {windows}"

        # Verify window names
        assert "cmd-1" in windows
        assert "cmd-2" in windows

    finally:
        host.stop_agents([agent.id])


@pytest.mark.tmux
def test_start_agent_additional_windows_run_commands(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that additional tmux windows actually run the specified commands."""
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=CreateAgentOptions(
            name=AgentName("additional-commands-run"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 938472"),
            additional_commands=(
                NamedCommand(command=CommandString("echo UNIQUE_MARKER_938473 && sleep 938474"), window_name=None),
            ),
        ),
    )

    host.start_agents([agent.id])
    session_name = f"{mngr_test_prefix}{agent.name}"

    try:
        # Wait for the additional command to produce output
        def check_output() -> bool:
            capture_result = host._run_shell_command(
                StringCommand(
                    f"tmux capture-pane -t {TmuxWindowTarget(session_name=session_name, window='cmd-1').as_shell_arg()}"
                    " -p 2>/dev/null"
                )
            )
            if not capture_result[0]:
                return False
            return "UNIQUE_MARKER_938473" in capture_result[1].stdout

        wait_for(check_output, error_message="Expected output from additional command not found")

    finally:
        host.stop_agents([agent.id])


# Provision Agent Tests


def test_provision_agent_create_directories(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that provision_agent creates directories."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    dir1 = temp_dir / "provision_test" / "dir1"
    dir2 = temp_dir / "provision_test" / "nested" / "dir2"

    options = CreateAgentOptions(
        name=AgentName("prov-dirs"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(dir1, dir2),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert dir1.exists()
    assert dir1.is_dir()
    assert dir2.exists()
    assert dir2.is_dir()


def test_provision_agent_upload_files(host_with_temp_dir: tuple[Host, Path], tmp_path: Path) -> None:
    """Test that provision_agent uploads files from local to remote."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Create a local file to upload
    local_file = tmp_path / "source" / "config.txt"
    local_file.parent.mkdir(parents=True)
    local_file.write_text("uploaded content")

    remote_path = temp_dir / "provision_test" / "config.txt"

    options = CreateAgentOptions(
        name=AgentName("prov-upload"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            upload_files=(UploadFileSpec(local_path=local_file, remote_path=remote_path),),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert remote_path.exists()
    assert remote_path.read_text() == "uploaded content"


def test_provision_agent_writes_an_upload_that_names_a_mode_with_that_mode(
    host_with_temp_dir: tuple[Host, Path], tmp_path: Path
) -> None:
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)
    local_file = tmp_path / "source" / "token.json"
    local_file.parent.mkdir(parents=True)
    local_file.write_text("a credential")
    # The source is readable by everyone, so the mode on the host is the one the upload names.
    local_file.chmod(0o644)
    remote_path = temp_dir / "provision_test" / "token.json"

    options = CreateAgentOptions(
        name=AgentName("prov-upload-mode"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            upload_files=(UploadFileSpec.from_string(f"{local_file}:{remote_path}:0600"),),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert remote_path.read_text() == "a credential"
    assert stat.S_IMODE(remote_path.stat().st_mode) == 0o600


def test_provision_agent_extra_provision_commands(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that provision_agent runs extra provision commands."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    marker_file = temp_dir / "provision_test" / "marker.txt"

    options = CreateAgentOptions(
        name=AgentName("prov-extra-cmd"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(marker_file.parent,),
            extra_provision_commands=(f"echo 'extra command executed' > {marker_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert marker_file.exists()
    assert "extra command executed" in marker_file.read_text()


def test_provision_agent_extra_provision_commands_in_work_dir(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that extra provision commands run in the agent's work_dir."""
    host, temp_dir = host_with_temp_dir

    # Create agent with a specific work_dir
    work_dir = temp_dir / "agent_work_dir"
    work_dir.mkdir(parents=True)
    agent = _create_minimal_agent(host, temp_dir, work_dir=work_dir)

    marker_file = work_dir / "pwd_output.txt"

    options = CreateAgentOptions(
        name=AgentName("prov-cwd"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            extra_provision_commands=(f"pwd > {marker_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert marker_file.exists()
    assert str(work_dir) in marker_file.read_text()


def test_provision_agent_multiple_extra_provision_commands(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that provision_agent runs multiple extra provision commands in order."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    output_file = temp_dir / "provision_test" / "sequence.txt"

    options = CreateAgentOptions(
        name=AgentName("prov-multi-cmd"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(output_file.parent,),
            extra_provision_commands=(
                f"echo 'first' > {output_file}",
                f"echo 'second' >> {output_file}",
                f"echo 'third' >> {output_file}",
            ),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert output_file.exists()
    content = output_file.read_text()
    lines = content.strip().split("\n")
    assert lines[0] == "first"
    assert lines[1] == "second"
    assert lines[2] == "third"


def test_provision_agent_extra_provision_command_failure_raises(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that provision_agent raises on extra provision command failure."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    options = CreateAgentOptions(
        name=AgentName("prov-fail"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            extra_provision_commands=("exit 1",),
        ),
    )

    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        host.provision_agent(agent, options, host.mngr_ctx)

    assert exc_info.value.main_exception is not None
    assert isinstance(exc_info.value.main_exception, MngrError)
    assert "Extra provision command failed" in str(exc_info.value.main_exception)


def test_provision_agent_combined_options(host_with_temp_dir: tuple[Host, Path], tmp_path: Path) -> None:
    """Test provision_agent with multiple option types combined."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Create local file to upload
    local_file = tmp_path / "source" / "upload.txt"
    local_file.parent.mkdir(parents=True)
    local_file.write_text("uploaded")

    provision_dir = temp_dir / "provision_combined"
    remote_upload = provision_dir / "uploaded.txt"
    marker_file = provision_dir / "marker.txt"

    options = CreateAgentOptions(
        name=AgentName("prov-combined"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(provision_dir,),
            upload_files=(UploadFileSpec(local_path=local_file, remote_path=remote_upload),),
            extra_provision_commands=(f"echo 'marker' > {marker_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    # Verify all operations completed
    assert provision_dir.exists()
    assert remote_upload.read_text() == "uploaded"
    assert marker_file.read_text().strip() == "marker"


def test_provision_agent_upload_binary_file(host_with_temp_dir: tuple[Host, Path], tmp_path: Path) -> None:
    """Test that provision_agent uploads binary files correctly."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Create a binary file
    local_file = tmp_path / "source" / "binary.bin"
    local_file.parent.mkdir(parents=True)
    binary_content = bytes(range(256))
    local_file.write_bytes(binary_content)

    remote_path = temp_dir / "provision_test" / "binary.bin"

    options = CreateAgentOptions(
        name=AgentName("prov-binary"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            create_directories=(remote_path.parent,),
            upload_files=(UploadFileSpec(local_path=local_file, remote_path=remote_path),),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert remote_path.exists()
    assert remote_path.read_bytes() == binary_content


def test_provision_agent_order_of_operations(host_with_temp_dir: tuple[Host, Path], tmp_path: Path) -> None:
    """Test that provisioning operations happen in the correct order.

    The order should be:
    1. Create directories
    2. Upload files
    3. Extra provision commands
    """
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    provision_dir = temp_dir / "order_test"
    target_file = provision_dir / "target.txt"
    log_file = provision_dir / "log.txt"

    # Create local file to upload
    local_file = tmp_path / "upload.txt"
    local_file.write_text("uploaded\n")

    options = CreateAgentOptions(
        name=AgentName("prov-order"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        provisioning=AgentProvisioningOptions(
            # 1. Create directories - must happen first so upload works
            create_directories=(provision_dir,),
            # 2. Upload files - puts base content in place
            upload_files=(UploadFileSpec(local_path=local_file, remote_path=target_file),),
            # 3. Extra provision commands - run last, can verify final state
            extra_provision_commands=(f"cat {target_file} > {log_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    # Verify upload happened and extra command could read the file
    assert target_file.read_text() == "uploaded\n"
    assert log_file.read_text() == "uploaded\n"


# Helper Functions for Provision Tests


def _create_minimal_agent(host: Host, temp_dir: Path, work_dir: Path | None = None) -> AgentInterface:
    """Create a minimal agent for provisioning tests."""
    if work_dir is None:
        work_dir = temp_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)

    return host.create_agent_state(
        work_dir_path=work_dir,
        options=CreateAgentOptions(
            name=AgentName("test-agent"),
            agent_type=AgentTypeName("generic"),
            command=CommandString("sleep 1"),
        ),
    )


# Note: Agent provisioning lifecycle tests (on_before_provisioning, get_provision_file_transfers,
# provision, on_after_provisioning) are covered by agent-type specific tests since these are
# methods on the agent class rather than plugin hooks. See the "Provisioning Lifecycle Tests"
# section in claude_agent_test.py.


# File Transfer Tests (create_agent_work_dir and helpers)


def _branch_on_disk(path: Path) -> str:
    """The branch ``path``'s checkout is on, as git reports it (``HEAD`` when detached)."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=path,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_git_repo(path: Path, commit_message: str = "Initial commit") -> None:
    """Helper to initialize a git repo from pre-existing files.

    Expects git user config to be available (provided by the
    setup_git_config fixture). Adds all files in the directory and
    commits them.
    """
    # Inline GIT_CONFIG_NOSYSTEM to prevent reading /etc/gitconfig under
    # parallel execution. This helper commits pre-existing files (unlike
    # init_git_repo which creates a fresh repo), so we keep it local.
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "init"], cwd=path, capture_output=True, check=True, env=env)
    subprocess.run(["git", "add", "."], cwd=path, capture_output=True, check=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", commit_message],
        cwd=path,
        capture_output=True,
        check=True,
        env=env,
    )


def test_get_ssh_connection_info_returns_none_for_local_host(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that get_ssh_connection_info returns None for local hosts."""
    host, _ = host_with_temp_dir
    ssh_info = host.get_ssh_connection_info()
    assert ssh_info is None


def test_create_work_dir_same_path_no_transfer(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that no transfer happens when source and target are the same."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "same_path_test"
    source_path.mkdir()
    (source_path / "test_file.txt").write_text("original content")

    options = CreateAgentOptions(
        name=AgentName("same-path-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=source_path,
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == source_path
    assert (work_dir / "test_file.txt").read_text() == "original content"


@pytest.mark.rsync
def test_create_work_dir_copy_without_git(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test copying a directory without git."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_no_git"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content1")
    (source_path / "subdir").mkdir()
    (source_path / "subdir" / "file2.txt").write_text("content2")

    target_path = temp_dir / "target_no_git"

    options = CreateAgentOptions(
        name=AgentName("copy-no-git"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file1.txt").read_text() == "content1"
    assert (work_dir / "subdir" / "file2.txt").read_text() == "content2"


@pytest.mark.rsync
def test_create_work_dir_copy_with_git(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test copying a directory with git repository."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_with_git"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("tracked content")

    _init_git_repo(source_path)

    target_path = temp_dir / "target_with_git"

    options = CreateAgentOptions(
        name=AgentName("copy-with-git"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file1.txt").read_text() == "tracked content"
    assert (work_dir / ".git").exists()

    # Verify git is functional in target
    result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Initial commit" in result.stdout


@pytest.mark.rsync
def test_create_work_dir_copy_with_git_copies_info_exclude(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test that .git/info/exclude is copied from source to target by default."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_info_exclude"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content")
    _init_git_repo(source_path)

    # Write a custom exclude pattern to .git/info/exclude
    exclude_file = source_path / ".git" / "info" / "exclude"
    exclude_file.write_text("my_custom_pattern\n")

    target_path = temp_dir / "target_info_exclude"

    options = CreateAgentOptions(
        name=AgentName("copy-info-exclude"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(),
    )

    host.create_agent_work_dir(host, source_path, options)

    target_exclude = target_path / ".git" / "info" / "exclude"
    assert target_exclude.exists()
    assert target_exclude.read_text() == "my_custom_pattern\n"


@pytest.mark.rsync
def test_create_work_dir_copy_excludes_git_when_disabled(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that .git is excluded when not syncing git data."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_exclude_git"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content")

    # Initialize git repo
    subprocess.run(["git", "init"], cwd=source_path, capture_output=True, check=True)

    target_path = temp_dir / "target_exclude_git"

    options = CreateAgentOptions(
        name=AgentName("exclude-git"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
        git=AgentGitOptions(),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file1.txt").read_text() == "content"
    assert not (work_dir / ".git").exists()


@pytest.mark.rsync
def test_create_work_dir_copy_with_untracked_files(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test copying includes untracked files when is_include_unclean is True."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_untracked"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")

    # Initialize git repo and commit tracked file
    subprocess.run(["git", "init"], cwd=source_path, capture_output=True, check=True)
    subprocess.run(["git", "add", "tracked.txt"], cwd=source_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=source_path,
        capture_output=True,
        check=True,
    )

    # Add untracked file after commit
    (source_path / "untracked.txt").write_text("untracked")

    target_path = temp_dir / "target_untracked"

    options = CreateAgentOptions(
        name=AgentName("include-untracked"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(is_include_unclean=True),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    assert (work_dir / "untracked.txt").read_text() == "untracked"


@pytest.mark.rsync
@pytest.mark.timeout(60)
def test_create_work_dir_copy_with_gitignored_files(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test copying includes gitignored files when is_include_gitignored is True."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_gitignored"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")
    (source_path / ".gitignore").write_text("*.log\n")

    _init_git_repo(source_path)

    # Add gitignored file
    (source_path / "debug.log").write_text("log content")

    target_path = temp_dir / "target_gitignored"

    options = CreateAgentOptions(
        name=AgentName("include-gitignored"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(is_include_gitignored=True),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    assert (work_dir / "debug.log").read_text() == "log content"


@pytest.mark.rsync
def test_create_work_dir_copy_with_renamed_file(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test copying handles renamed files in git status output."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_renamed"
    source_path.mkdir()
    (source_path / "old_name.txt").write_text("content")

    _init_git_repo(source_path)

    # Rename the file (use git mv to ensure status shows rename)
    subprocess.run(["git", "mv", "old_name.txt", "new_name.txt"], cwd=source_path, capture_output=True, check=True)

    target_path = temp_dir / "target_renamed"

    options = CreateAgentOptions(
        name=AgentName("rename-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(is_include_unclean=True),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    # After git transfer and rsync, the renamed file should be present
    assert (work_dir / "new_name.txt").read_text() == "content"


@pytest.mark.rsync
def test_create_work_dir_worktree_with_untracked_files(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Worktree mode copies over untracked files when is_include_unclean is True.

    `git worktree add` only checks out the committed state, so unclean files
    must be rsynced separately for --no-ensure-clean / --include-unclean to
    actually include them.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_wt_untracked"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")
    _init_git_repo(source_path)
    (source_path / "untracked.txt").write_text("untracked")
    (source_path / ".gitignore").write_text("ignored.txt\n")
    (source_path / "ignored.txt").write_text("ignored")

    target_path = temp_dir / "target_wt_untracked"

    options = CreateAgentOptions(
        name=AgentName("wt-untracked"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(
            new_branch_name="mngr/wt-untracked",
            is_include_unclean=True,
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    assert (work_dir / "untracked.txt").read_text() == "untracked"
    assert not (work_dir / "ignored.txt").exists()


def test_create_work_dir_worktree_excludes_unclean_when_disabled(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Worktree mode does not copy untracked files when is_include_unclean is False."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_wt_clean"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")
    _init_git_repo(source_path)
    (source_path / "untracked.txt").write_text("untracked")

    target_path = temp_dir / "target_wt_clean"

    options = CreateAgentOptions(
        name=AgentName("wt-clean"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(
            new_branch_name="mngr/wt-clean",
            is_include_unclean=False,
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    assert not (work_dir / "untracked.txt").exists()


@pytest.mark.rsync
def test_create_work_dir_worktree_with_gitignored_files(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Worktree mode copies gitignored files when is_include_gitignored is True."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_wt_gitignored"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")
    (source_path / ".gitignore").write_text("*.log\n")
    _init_git_repo(source_path)
    (source_path / "debug.log").write_text("log content")

    target_path = temp_dir / "target_wt_gitignored"

    options = CreateAgentOptions(
        name=AgentName("wt-gitignored"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(
            new_branch_name="mngr/wt-gitignored",
            is_include_gitignored=True,
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    assert (work_dir / "debug.log").read_text() == "log content"


@pytest.mark.rsync
def test_create_work_dir_generates_new_branch(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test that git transfer creates a new branch when new_branch_name is set."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_new_branch"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")

    _init_git_repo(source_path)

    target_path = temp_dir / "target_new_branch"

    options = CreateAgentOptions(
        name=AgentName("new-branch-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(new_branch_name="test/new-branch-test"),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file.txt").read_text() == "content"

    # Check the branch name
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "test/new-branch-test"


def test_create_work_dir_reports_the_branch_it_checked_out_without_creating_one(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Attaching to a pre-existing branch reports it, while claiming to have created nothing.

    These two answers must differ. Teardown deletes ``created_branch_name``, so it has
    to stay None for a branch the user already had; but a caller asking where this
    agent's commits land still needs a name, and before ``checked_out_branch_name``
    existed there was none to be had in exactly this case.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_existing_branch"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")
    _init_git_repo(source_path)
    subprocess.run(["git", "branch", "already/mine"], cwd=source_path, check=True, capture_output=True)

    options = CreateAgentOptions(
        name=AgentName("existing-branch-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=temp_dir / "target_existing_branch",
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(base_branch="already/mine"),
    )

    result = host.create_agent_work_dir(host, source_path, options)

    assert result.created_branch_name is None
    assert result.checked_out_branch_name == "already/mine"
    assert _branch_on_disk(result.path) == "already/mine"


def test_create_work_dir_reports_a_created_branch_as_both(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """When mngr cuts the branch, it is both the created and the checked-out one."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_both_branch"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")
    _init_git_repo(source_path)

    options = CreateAgentOptions(
        name=AgentName("both-branch-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=temp_dir / "target_both_branch",
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(new_branch_name="mngr/both-branch-test"),
    )

    result = host.create_agent_work_dir(host, source_path, options)

    assert result.created_branch_name == "mngr/both-branch-test"
    assert result.checked_out_branch_name == "mngr/both-branch-test"


def test_git_transfer_records_the_branch_the_target_is_actually_on(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """A detached source names no branch, so the answer has to come from the target.

    With no explicit base branch the fallback is the source's current branch, read
    from ``git rev-parse --abbrev-ref HEAD`` -- which prints the literal "HEAD" for a
    detached repo, and an empty string for a repo with no commits yet. Neither is a
    branch, so neither may be recorded as one; reading the value back off the target
    after the checkout gets this right by construction, whatever the request was.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_detached"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")
    _init_git_repo(source_path)
    subprocess.run(["git", "checkout", "--detach", "HEAD"], cwd=source_path, check=True, capture_output=True)

    target_path = temp_dir / "target_detached"
    options = CreateAgentOptions(
        name=AgentName("detached-source-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(),
    )

    created_branch_name, checked_out_branch_name = host._transfer_git_repo(host, source_path, target_path, options)

    assert created_branch_name is None
    assert checked_out_branch_name != _DETACHED_HEAD_REF
    assert checked_out_branch_name == _branch_on_disk(target_path)
    # Whatever it is, it is a branch that exists -- which the request itself was not.
    branch_exists = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{checked_out_branch_name}"],
        cwd=target_path,
        capture_output=True,
        text=True,
    )
    assert branch_exists.returncode == 0
    assert (target_path / "file.txt").read_text() == "content"


def test_git_transfer_records_no_branch_when_a_commit_ref_leaves_the_target_detached(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """``--branch`` takes any checkout target, and a commit is not a branch.

    Recording the requested string would put a ref that does not exist in front of a
    caller asking where this agent's work lands. Answering "unknown" makes such a
    caller say so (default-workspace-template's launch-sync raises rather than
    publishing a branch it cannot vouch for) instead of merging from nowhere.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_commit_ref"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")
    _init_git_repo(source_path)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    target_path = temp_dir / "target_commit_ref"
    options = CreateAgentOptions(
        name=AgentName("commit-ref-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(base_branch=head_sha),
    )

    created_branch_name, checked_out_branch_name = host._transfer_git_repo(host, source_path, target_path, options)

    assert created_branch_name is None
    assert checked_out_branch_name is None
    assert _branch_on_disk(target_path) == _DETACHED_HEAD_REF


def test_create_work_dir_records_no_branch_for_a_detached_worktree(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Worktree mode detaches on a commit ref too, and must report that the same way."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_detached_worktree"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")
    _init_git_repo(source_path)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    options = CreateAgentOptions(
        name=AgentName("detached-worktree-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=temp_dir / "target_detached_worktree",
        transfer_mode=TransferMode.GIT_WORKTREE,
        git=AgentGitOptions(base_branch=head_sha),
    )

    result = host.create_agent_work_dir(host, source_path, options)

    assert result.created_branch_name is None
    assert result.checked_out_branch_name is None
    assert _branch_on_disk(result.path) == _DETACHED_HEAD_REF


@pytest.mark.rsync
def test_create_work_dir_preserves_origin_remote(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test that git transfer preserves the origin remote from the source repo."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_origin"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")

    _init_git_repo(source_path)

    # Add an origin remote to the source repo
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=source_path,
        check=True,
        capture_output=True,
    )

    target_path = temp_dir / "target_origin"

    options = CreateAgentOptions(
        name=AgentName("origin-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(new_branch_name="test/origin-test"),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file.txt").read_text() == "content"

    # Check that origin remote was preserved on the target
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "https://github.com/owner/repo.git"


@pytest.mark.rsync
def test_create_work_dir_works_without_origin_remote(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test that git transfer works when the source repo has no origin remote."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_no_origin"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")

    _init_git_repo(source_path)

    target_path = temp_dir / "target_no_origin"

    options = CreateAgentOptions(
        name=AgentName("no-origin-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(new_branch_name="test/no-origin-test"),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file.txt").read_text() == "content"

    # Verify no origin remote exists (since source had none)
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0


@pytest.mark.acceptance
@pytest.mark.rsync
@pytest.mark.timeout(60)
def test_create_work_dir_git_mirror_from_remote_source_to_local_target(
    host_with_temp_dir: tuple[Host, Path],
    ssh_host_factory: Callable[[str], Host],
    setup_git_config: None,
    tmp_path: Path,
) -> None:
    """Git mirror transfer from a remote source to a local target.

    Regression test for the `mngr clone <remote-agent> ... --provider local`
    failure: the target .git bare repo is created by `git init --bare` in
    _transfer_git_repo, but _git_push_to_target then took a `git clone --mirror`
    path that refuses a non-empty destination, so the transfer always failed
    with "destination path ... already exists and is not an empty directory".
    A mirror-style fetch into the existing bare repo fixes this.
    """
    local_host, _temp_dir = host_with_temp_dir

    # Create the source git repo on the local filesystem; the remote host reaches
    # it over a local sshd, so the path is shared but the source host is remote.
    source_path = tmp_path / "source_repo"
    source_path.mkdir()
    (source_path / "file.txt").write_text("tracked content")
    _init_git_repo(source_path)

    ssh_host = ssh_host_factory("source")
    assert not ssh_host.is_local

    target_path = tmp_path / "target_repo"

    options = CreateAgentOptions(
        name=AgentName("remote-to-local-clone"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(new_branch_name="test/remote-to-local"),
    )

    work_dir = local_host.create_agent_work_dir(ssh_host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file.txt").read_text() == "tracked content"
    assert (work_dir / ".git").exists()

    # The new branch from the transfer must be checked out and the source's
    # history must be present, proving the fetch actually mirrored the repo.
    branch_result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert branch_result.stdout.strip() == "test/remote-to-local"
    log_result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert log_result.returncode == 0
    assert log_result.stdout.strip() != ""


# Agent Environment Variable Tests


def test_provision_agent_writes_env_vars_to_file(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that provision_agent writes env_vars to the agent's env file."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    options = CreateAgentOptions(
        name=AgentName("env-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_vars=(
                EnvVar(key="MY_VAR", value="my_value"),
                EnvVar(key="ANOTHER_VAR", value="another_value"),
            ),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    # Check that env file was created
    env_path = temp_dir / "agents" / str(agent.id) / "env"
    assert env_path.exists()

    content = env_path.read_text()
    assert "MY_VAR=my_value" in content
    assert "ANOTHER_VAR=another_value" in content


def test_provision_agent_writes_env_files_to_agent_env(host_with_temp_dir: tuple[Host, Path], tmp_path: Path) -> None:
    """Test that provision_agent loads env vars from env_files."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Create an env file to load
    env_file = tmp_path / "test.env"
    env_file.write_text("FROM_FILE=file_value\nSECOND_VAR=second_value\n")

    options = CreateAgentOptions(
        name=AgentName("env-file-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_files=(env_file,),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    # Check that env file was created with vars from the env file
    env_path = temp_dir / "agents" / str(agent.id) / "env"
    assert env_path.exists()

    content = env_path.read_text()
    assert "FROM_FILE=file_value" in content
    assert "SECOND_VAR=second_value" in content


def test_provision_agent_extra_provision_commands_have_access_to_env_vars(
    host_with_temp_dir: tuple[Host, Path],
) -> None:
    """Test that extra provision commands can access the environment variables."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    output_file = temp_dir / "provision_test" / "env_output.txt"

    options = CreateAgentOptions(
        name=AgentName("env-cmd-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="PROVISION_TEST_VAR", value="test_value_12345"),),
        ),
        provisioning=AgentProvisioningOptions(
            create_directories=(output_file.parent,),
            extra_provision_commands=(f"echo $PROVISION_TEST_VAR > {output_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert output_file.exists()
    assert "test_value_12345" in output_file.read_text()


def test_provision_agent_env_vars_precedence(
    host_with_temp_dir: tuple[Host, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that env_vars override env_files, and pass_env_vars override both."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Create an env file with a value
    env_file = tmp_path / "test.env"
    env_file.write_text("OVERRIDE_VAR=from_file\n")

    # Set env_var to override the file
    # (Note: pass_env_vars is processed after env_vars, so it would override both)

    options = CreateAgentOptions(
        name=AgentName("env-precedence-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_files=(env_file,),
            env_vars=(EnvVar(key="OVERRIDE_VAR", value="from_env_var"),),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    # Check that env_vars overrode env_files
    env_path = temp_dir / "agents" / str(agent.id) / "env"
    content = env_path.read_text()
    assert "OVERRIDE_VAR=from_env_var" in content
    assert "from_file" not in content


@pytest.mark.tmux
def test_start_agent_has_access_to_env_vars(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that started agents have access to environment variables.

    This test verifies that when an agent command runs, it has access to the
    environment variables defined in the agent's env file. We use a command
    that prints an env var to a file to verify this.
    """
    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    # Create a marker file path where the agent will write the env var value
    marker_file = temp_work_dir / "env_marker.txt"

    # The command will print the env var to a file, then sleep
    options = CreateAgentOptions(
        name=AgentName("env-start-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString(f"echo AGENT_START_VAR=$AGENT_START_VAR > {marker_file} && sleep 847291"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="AGENT_START_VAR", value="agent_env_value_847291"),),
        ),
    )

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=options,
    )

    # Provision the agent to write the env file
    host.provision_agent(agent, options, mngr_ctx)

    # Start the agent
    host.start_agents([agent.id])

    try:
        # Wait for the marker file to be written
        def check_marker_file() -> bool:
            if not marker_file.exists():
                return False
            content = marker_file.read_text()
            return "AGENT_START_VAR=agent_env_value_847291" in content

        wait_for(check_marker_file, error_message="Expected environment variable not found in agent output file")

    finally:
        host.stop_agents([agent.id])


@pytest.mark.tmux
def test_new_tmux_window_inherits_env_vars(
    temp_host_dir: Path,
    per_host_dir: Path,
    temp_work_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: pluggy.PluginManager,
    mngr_test_prefix: str,
    tmp_home_dir: Path,
    active_concurrency_group: ConcurrencyGroup,
) -> None:
    """Test that new tmux windows created by the user also have env vars.

    This verifies that the default-command sources env files so that any new
    window/pane created by the user will have the agent's env vars available.
    """
    # Write shell rc files with a known prompt in the fake HOME so we can
    # reliably detect when the shell is ready. We need .zshenv (empty, to
    # suppress errors from the real user's .zshenv which references paths
    # under $HOME that don't exist in the fake HOME), plus .zshrc and
    # .bashrc to set the prompt for whichever shell the user has.
    prompt_sentinel = "MNGR_TEST_READY>"
    (tmp_home_dir / ".zshenv").write_text("")
    (tmp_home_dir / ".zshrc").write_text(f"PS1='{prompt_sentinel} '\n")
    (tmp_home_dir / ".bashrc").write_text(f"PS1='{prompt_sentinel} '\n")

    config = MngrConfig(default_host_dir=temp_host_dir, prefix=mngr_test_prefix)
    mngr_ctx = MngrContext(
        config=config, pm=plugin_manager, profile_dir=temp_profile_dir, concurrency_group=active_concurrency_group
    )
    provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=per_host_dir,
        mngr_ctx=mngr_ctx,
    )
    host = provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)

    marker_file = temp_work_dir / "new_window_marker.txt"
    session_name = f"{config.prefix}new-window-test"

    options = CreateAgentOptions(
        name=AgentName("new-window-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 999999"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="NEW_WINDOW_VAR", value="new_window_value_123456"),),
        ),
    )

    agent = host.create_agent_state(
        work_dir_path=temp_work_dir,
        options=options,
    )

    host.provision_agent(agent, options, mngr_ctx)
    host.start_agents([agent.id])

    try:
        # Create a new window in the session (simulating what a user would do).
        # This window should inherit env vars via the default-command which
        # sources the agent's env files. Pass -e HOME/ZDOTDIR so the shell
        # reads our controlled rc files (tmux overrides HOME from the passwd
        # database for new window processes, so we must re-override it).
        fake_home = str(tmp_home_dir)
        # Pass the exact-match `=` form directly: in subprocess-argv mode there is
        # no shell to interpret quoting, so the TmuxSessionTarget.as_shell_arg() /
        # TmuxWindowTarget.as_shell_arg() helpers (which shlex-quote for shell
        # embedding) are the wrong tool here.
        subprocess.run(
            [
                "tmux",
                "new-window",
                "-t",
                f"={session_name}",
                "-n",
                "user-window",
                "-e",
                f"HOME={fake_home}",
                "-e",
                f"ZDOTDIR={fake_home}",
            ],
            check=True,
            capture_output=True,
        )

        # Wait for the shell to be ready before sending keys
        window_target = TmuxWindowTarget(session_name=session_name, window="user-window")

        def shell_prompt_visible() -> bool:
            pane = capture_tmux_pane_contents(window_target)
            return prompt_sentinel in pane

        if not poll_until(shell_prompt_visible, timeout=10.0):
            pane_stdout = capture_tmux_pane_contents(window_target)
            raise AssertionError(
                f"Shell prompt did not appear in new tmux window within 10s.\nPane content:\n{pane_stdout}"
            )

        subprocess.run(
            [
                "tmux",
                "send-keys",
                "-t",
                f"={session_name}:user-window",
                f"echo NEW_WINDOW_VAR=$NEW_WINDOW_VAR > {marker_file}",
                "Enter",
            ],
            check=True,
            capture_output=True,
        )

        # Wait for the marker file to be written with the expected value
        def check_marker_file() -> bool:
            if not marker_file.exists():
                return False
            content = marker_file.read_text()
            return "NEW_WINDOW_VAR=new_window_value_123456" in content

        if not poll_until(check_marker_file, timeout=10.0):
            pane_stdout = capture_tmux_pane_contents(window_target)
            marker_content = marker_file.read_text() if marker_file.exists() else "<file does not exist>"
            raise AssertionError(
                f"New tmux window did not inherit environment variables.\n"
                f"Marker file content: {marker_content!r}\n"
                f"Pane content:\n{pane_stdout}"
            )

    finally:
        host.stop_agents([agent.id])


def test_provision_agent_host_env_sourced_before_agent_env(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that host env is sourced before agent env (agent can override host)."""
    host, temp_dir = host_with_temp_dir
    agent = _create_minimal_agent(host, temp_dir)

    # Set a host-level env var
    host.set_env_var("HOST_VAR", "host_value")
    host.set_env_var("SHARED_VAR", "from_host")

    output_file = temp_dir / "provision_test" / "host_env_output.txt"

    options = CreateAgentOptions(
        name=AgentName("host-env-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="SHARED_VAR", value="from_agent"),),
        ),
        provisioning=AgentProvisioningOptions(
            create_directories=(output_file.parent,),
            extra_provision_commands=(f"echo HOST_VAR=$HOST_VAR SHARED_VAR=$SHARED_VAR > {output_file}",),
        ),
    )

    host.provision_agent(agent, options, host.mngr_ctx)

    assert output_file.exists()
    content = output_file.read_text()
    # Host var should be available
    assert "HOST_VAR=host_value" in content
    # Agent env should override host env for SHARED_VAR
    assert "SHARED_VAR=from_agent" in content


@pytest.mark.rsync
def test_rsync_extra_args_parsing(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that rsync extra_args are parsed correctly using shlex."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_rsync_args"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content1")
    (source_path / "file2.txt").write_text("content2")
    (source_path / "exclude_me.txt").write_text("excluded")

    target_path = temp_dir / "target_rsync_args"

    # Use rsync_args to exclude a file (tests that args are parsed and applied)
    options = CreateAgentOptions(
        name=AgentName("rsync-args-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(
            is_rsync_enabled=True,
            rsync_args="--exclude exclude_me.txt",
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "file1.txt").read_text() == "content1"
    assert (work_dir / "file2.txt").read_text() == "content2"
    # The excluded file should not be copied
    assert not (work_dir / "exclude_me.txt").exists()


@pytest.mark.rsync
def test_rsync_extra_args_with_spaces(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that rsync extra_args with quoted spaces are parsed correctly."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_rsync_spaces"
    source_path.mkdir()
    (source_path / "file with spaces.txt").write_text("content with spaces")
    (source_path / "normal.txt").write_text("normal content")

    target_path = temp_dir / "target_rsync_spaces"

    # Use rsync_args with a filter pattern that has spaces
    # Note: rsync filter rules can be complex, so we use a simple exclude test
    options = CreateAgentOptions(
        name=AgentName("rsync-spaces-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(
            is_rsync_enabled=True,
            rsync_args='--exclude "file with spaces.txt"',
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "normal.txt").read_text() == "normal content"
    # The file with spaces should be excluded
    assert not (work_dir / "file with spaces.txt").exists()


@pytest.mark.rsync
def test_transfer_extra_files_with_many_files(
    host_with_temp_dir: tuple[Host, Path],
    setup_git_config: None,
) -> None:
    """Test that transferring many extra files works (uses temp file for --files-from)."""
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_many_files"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked")

    _init_git_repo(source_path)

    # Create many untracked files to exercise the files-from approach
    for i in range(50):
        (source_path / f"untracked_{i}.txt").write_text(f"untracked content {i}")

    target_path = temp_dir / "target_many_files"

    options = CreateAgentOptions(
        name=AgentName("many-files-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(is_include_unclean=True),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    assert (work_dir / "tracked.txt").read_text() == "tracked"
    # Verify all untracked files were transferred
    for i in range(50):
        assert (work_dir / f"untracked_{i}.txt").read_text() == f"untracked content {i}"


@pytest.mark.acceptance
@pytest.mark.rsync
@pytest.mark.timeout(60)
def test_rsync_files_remote_files_from_handling(
    host_with_temp_dir: tuple[Host, Path],
    ssh_host_factory: Callable[[str], Host],
    tmp_path: Path,
) -> None:
    """Test that files_from is copied to remote host when rsync runs remotely.

    This tests the code path where rsync runs on a remote host and needs the
    files-from list to be available there. We use a real SSH connection via
    a local sshd to verify the actual behavior.
    """
    local_host, _temp_dir = host_with_temp_dir

    # Create source files on the local filesystem
    source_path = tmp_path / "source_remote"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content1")
    (source_path / "file2.txt").write_text("content2")
    (source_path / "file3.txt").write_text("content3_not_transferred")

    target_path = tmp_path / "target_remote"
    target_path.mkdir()

    # Create a files-from file that only includes file1.txt and file2.txt
    files_from_path = tmp_path / "files_from.txt"
    files_from_path.write_text("file1.txt\nfile2.txt\n")

    ssh_host = ssh_host_factory("localhost")
    assert not ssh_host.is_local

    # Call _rsync_files with the SSH host as source
    # Since source and target are local paths but source_host is remote,
    # this tests the code path where the files_from file is copied to the remote
    local_host._rsync_files(
        source_host=ssh_host,
        source_path=source_path,
        target_path=target_path,
        files_from=files_from_path,
    )

    # Verify only the files listed in files_from were transferred
    assert (target_path / "file1.txt").read_text() == "content1"
    assert (target_path / "file2.txt").read_text() == "content2"
    # file3.txt should NOT have been transferred since it wasn't in files_from
    assert not (target_path / "file3.txt").exists()

    # Verify the temporary files_from file was cleaned up from the remote
    # by checking that no files matching the pattern exist
    result = ssh_host.execute_idempotent_command("ls /tmp/rsync_files_from_*.txt 2>/dev/null || true")
    assert "rsync_files_from_" not in result.stdout


@pytest.mark.acceptance
@pytest.mark.rsync
@pytest.mark.timeout(60)
def test_rsync_files_remote_to_remote(
    ssh_host_factory: Callable[[str], Host],
    tmp_path: Path,
) -> None:
    """Test rsync between two remote hosts via local intermediary.

    Uses a single local sshd to simulate two different remote hosts.
    The source SSH host syncs to a local temp dir, then syncs to the target SSH host.
    """
    # Create source files
    source_path = tmp_path / "source_r2r"
    source_path.mkdir()
    (source_path / "file1.txt").write_text("content1")
    (source_path / "file2.txt").write_text("content2")
    (source_path / "subdir").mkdir()
    (source_path / "subdir" / "nested.txt").write_text("nested content")

    target_path = tmp_path / "target_r2r"
    target_path.mkdir()

    source_host = ssh_host_factory("source-host")
    target_host = ssh_host_factory("target-host")

    assert not source_host.is_local
    assert not target_host.is_local

    target_host._rsync_files(
        source_host=source_host,
        source_path=source_path,
        target_path=target_path,
    )

    assert (target_path / "file1.txt").read_text() == "content1"
    assert (target_path / "file2.txt").read_text() == "content2"
    assert (target_path / "subdir" / "nested.txt").read_text() == "nested content"


@pytest.mark.acceptance
@pytest.mark.rsync
@pytest.mark.timeout(60)
def test_rsync_files_remote_to_remote_with_files_from(
    ssh_host_factory: Callable[[str], Host],
    tmp_path: Path,
) -> None:
    """Test rsync between two remote hosts with files_from filtering."""
    source_path = tmp_path / "source_r2r_ff"
    source_path.mkdir()
    (source_path / "include_me.txt").write_text("included")
    (source_path / "exclude_me.txt").write_text("excluded")

    target_path = tmp_path / "target_r2r_ff"
    target_path.mkdir()

    files_from_path = tmp_path / "files_from_r2r.txt"
    files_from_path.write_text("include_me.txt\n")

    source_host = ssh_host_factory("source-ff")
    target_host = ssh_host_factory("target-ff")

    target_host._rsync_files(
        source_host=source_host,
        source_path=source_path,
        target_path=target_path,
        files_from=files_from_path,
    )

    assert (target_path / "include_me.txt").read_text() == "included"
    assert not (target_path / "exclude_me.txt").exists()


@pytest.mark.acceptance
@pytest.mark.timeout(60)
def test_git_transfer_remote_to_remote(
    ssh_host_factory: Callable[[str], Host],
    tmp_path: Path,
    setup_git_config: None,
) -> None:
    """Git transfer between two distinct remote hosts must relay through a local mirror.

    Regression test: a direct ``git push`` from the remote source host would point
    ``GIT_SSH_COMMAND`` at the target's ssh key and known_hosts, which live on the
    orchestrator machine -- not on the source host where the push runs. That produced
    "Identity file ... not accessible" and "Host key verification failed". The transfer
    must instead pull a bare mirror locally using the source's credentials, then push to
    the target using the target's, both run on the orchestrator where those files exist.

    A single local sshd backs both hosts, but they are created under different provider
    instances so they have distinct host ids and are not treated as the same machine --
    which is exactly the condition that routes through the relay path under test.
    """
    source_path = tmp_path / "source_git_r2r"
    source_path.mkdir()
    (source_path / "tracked.txt").write_text("tracked content")
    _init_git_repo(source_path)

    target_path = tmp_path / "target_git_r2r"

    source_host = ssh_host_factory("git-r2r-source")
    target_host = ssh_host_factory("git-r2r-target")

    assert not source_host.is_local
    assert not target_host.is_local
    # The relay path is only exercised when the hosts are distinct machines.
    assert source_host.id != target_host.id

    options = CreateAgentOptions(
        name=AgentName("git-r2r"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.GIT_MIRROR,
        git=AgentGitOptions(),
    )

    target_host._transfer_git_repo(source_host, source_path, target_path, options)

    # The relay must have materialized the source commit and working tree on the target.
    content_result = target_host.execute_idempotent_command("cat tracked.txt", cwd=target_path)
    assert content_result.success
    assert content_result.stdout.strip() == "tracked content"

    log_result = target_host.execute_idempotent_command("git log --oneline", cwd=target_path)
    assert log_result.success
    assert "Initial commit" in log_result.stdout


@pytest.mark.rsync
def test_copy_local_directory_carries_a_files_permissions_over(host_with_temp_dir: tuple[Host, Path]) -> None:
    """An upload that names a mode is staged with it, and relies on the transfer to carry it over."""
    host, temp_dir = host_with_temp_dir
    source_path = temp_dir / "staged_with_modes"
    source_path.mkdir()
    (source_path / "token.json").write_text("a credential")
    (source_path / "token.json").chmod(0o600)
    target_path = temp_dir / "target_with_modes"
    target_path.mkdir()
    (target_path / "token.json").write_text("an older credential")
    (target_path / "token.json").chmod(0o644)

    host.copy_local_directory(source_path, target_path, None)

    assert (target_path / "token.json").read_text() == "a credential"
    assert stat.S_IMODE((target_path / "token.json").stat().st_mode) == 0o600


@pytest.mark.rsync
def test_copy_local_directory_gives_the_target_directory_the_source_directorys_permissions(
    host_with_temp_dir: tuple[Host, Path],
) -> None:
    """The transfer carries the source directory's own permissions over as well, so the directory a batch
    upload lands in ends with the mode of the directory its files were staged in."""
    host, temp_dir = host_with_temp_dir
    source_path = temp_dir / "staged_in_a_private_directory"
    source_path.mkdir()
    source_path.chmod(0o700)
    (source_path / "document.json").write_text("a document")
    target_path = temp_dir / "target_others_can_enter"
    target_path.mkdir()
    target_path.chmod(0o755)

    host.copy_local_directory(source_path, target_path, None)

    assert stat.S_IMODE(target_path.stat().st_mode) == 0o700


@pytest.mark.rsync
def test_rsync_does_not_delete_existing_files_by_default(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that rsync without --delete preserves existing files in target.

    This is intentional behavior: rsync is designed for adding extra files
    (e.g., data files not in git), not for full directory sync.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_no_delete"
    source_path.mkdir()
    (source_path / "new_file.txt").write_text("new content")

    target_path = temp_dir / "target_no_delete"
    target_path.mkdir()
    # Pre-existing file in target that doesn't exist in source
    (target_path / "existing_file.txt").write_text("existing content")

    options = CreateAgentOptions(
        name=AgentName("no-delete-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(is_rsync_enabled=True),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    # New file should be copied
    assert (work_dir / "new_file.txt").read_text() == "new content"
    # Existing file should NOT be deleted (rsync doesn't use --delete by default)
    assert (work_dir / "existing_file.txt").read_text() == "existing content"


@pytest.mark.rsync
def test_rsync_with_delete_removes_extra_files(host_with_temp_dir: tuple[Host, Path]) -> None:
    """Test that rsync with --delete removes files not in source.

    Users can add --delete to rsync_args to get full sync behavior.
    """
    host, temp_dir = host_with_temp_dir

    source_path = temp_dir / "source_with_delete"
    source_path.mkdir()
    (source_path / "new_file.txt").write_text("new content")

    target_path = temp_dir / "target_with_delete"
    target_path.mkdir()
    # Pre-existing file in target that doesn't exist in source
    (target_path / "existing_file.txt").write_text("existing content")

    options = CreateAgentOptions(
        name=AgentName("with-delete-test"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        target_path=target_path,
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(
            is_rsync_enabled=True,
            rsync_args="--delete",
        ),
    )

    work_dir = host.create_agent_work_dir(host, source_path, options).path

    assert work_dir == target_path
    # New file should be copied
    assert (work_dir / "new_file.txt").read_text() == "new content"
    # Existing file SHOULD be deleted (--delete flag passed)
    assert not (work_dir / "existing_file.txt").exists()


@pytest.mark.rsync
def test_create_work_dir_cross_host_generates_unique_paths(
    host_with_temp_dir: tuple[Host, Path],
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that cross-host work dir creation generates unique paths under host_dir/projects/.

    When no target_path is specified and source and target are on different hosts,
    each call should produce a unique directory so multiple agents on a shared host
    don't collide.
    """
    target_host, _temp_dir = host_with_temp_dir

    # Create a source host with a different default_host_dir so it gets a different host ID
    source_host_dir = tmp_path / "source_host_dir"
    source_host_dir.mkdir()
    source_profile_dir = source_host_dir / "profiles" / "default"
    source_profile_dir.mkdir(parents=True)
    source_config = MngrConfig(
        default_host_dir=source_host_dir,
        prefix=mngr_test_prefix,
        is_error_reporting_enabled=False,
    )
    source_mngr_ctx = MngrContext(
        config=source_config,
        pm=plugin_manager,
        profile_dir=source_profile_dir,
        concurrency_group=temp_mngr_ctx.concurrency_group,
    )
    source_provider = LocalProviderInstance(
        name=ProviderInstanceName("local"),
        host_dir=source_host_dir,
        mngr_ctx=source_mngr_ctx,
    )
    source_host = source_provider.create_host(HostName(LOCAL_HOST_NAME))

    # Verify the two hosts have different IDs (cross-host scenario)
    assert source_host.id != target_host.id

    # Create a source directory with a file
    source_path = tmp_path / "source_project"
    source_path.mkdir()
    (source_path / "file.txt").write_text("content")

    options = CreateAgentOptions(
        name=AgentName("agent-one"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(is_rsync_enabled=True),
    )

    work_dir_1 = target_host.create_agent_work_dir(source_host, source_path, options).path

    # The generated path should be under host_dir/projects/
    assert str(work_dir_1).startswith(str(target_host.host_dir / "projects"))
    assert (work_dir_1 / "file.txt").read_text() == "content"

    # Create a second agent on the same target host - should get a different path
    options_2 = CreateAgentOptions(
        name=AgentName("agent-two"),
        agent_type=AgentTypeName("generic"),
        command=CommandString("sleep 1"),
        transfer_mode=TransferMode.RSYNC,
        data_options=AgentDataOptions(is_rsync_enabled=True),
    )

    work_dir_2 = target_host.create_agent_work_dir(source_host, source_path, options_2).path

    assert str(work_dir_2).startswith(str(target_host.host_dir / "projects"))
    assert work_dir_1 != work_dir_2
    assert (work_dir_2 / "file.txt").read_text() == "content"


# Agent Type Provisioning Integration Tests


def test_provision_agent_applies_agent_type_provisioning_fields(
    host_with_temp_dir: tuple[Host, Path],
) -> None:
    """Agent type provisioning fields should be applied during provision_agent.

    Verifies that extra_provision_command, env, and create_directory fields
    from an agent type config are merged into CreateAgentOptions and executed
    during provisioning.
    """
    host, temp_dir = host_with_temp_dir

    agent_type_name = AgentTypeName("generic")
    marker_file = temp_dir / "agent_type_provision" / "marker.txt"
    env_output_file = temp_dir / "agent_type_provision" / "env_output.txt"

    # Configure the agent type with provisioning fields
    agent_type_config = AgentTypeConfig(
        extra_provision_command=(
            f"echo 'agent_type_ran' > {marker_file}",
            f"echo $CUSTOM_ENV_VAR > {env_output_file}",
        ),
        env=("CUSTOM_ENV_VAR=from_agent_type",),
        create_directory=(str(marker_file.parent),),
    )

    # Create a new mngr_ctx with the agent type configured
    updated_agent_types = {**host.mngr_ctx.config.agent_types, agent_type_name: agent_type_config}
    updated_config = host.mngr_ctx.config.model_copy_update(
        to_update(host.mngr_ctx.config.field_ref().agent_types, updated_agent_types),
    )
    updated_ctx = host.mngr_ctx.model_copy_update(
        to_update(host.mngr_ctx.field_ref().config, updated_config),
    )

    agent = _create_minimal_agent(host, temp_dir)

    options = CreateAgentOptions(
        name=AgentName("prov-agent-type"),
        agent_type=agent_type_name,
        command=CommandString("sleep 1"),
    )

    host.provision_agent(agent, options, updated_ctx)

    # Verify agent type provisioning was applied
    assert marker_file.exists()
    assert "agent_type_ran" in marker_file.read_text()
    assert env_output_file.exists()
    assert "from_agent_type" in env_output_file.read_text()


def test_provision_agent_type_provisioning_stacks_with_cli(
    host_with_temp_dir: tuple[Host, Path],
) -> None:
    """CLI provisioning options should stack on top of agent type provisioning.

    Agent type commands run first (prepended), then CLI commands.
    CLI env vars come after agent type env vars so they can override.
    """
    host, temp_dir = host_with_temp_dir

    agent_type_name = AgentTypeName("generic")
    output_file = temp_dir / "stacking_test" / "order.txt"

    agent_type_config = AgentTypeConfig(
        extra_provision_command=(f"echo 'agent_type_first' > {output_file}",),
        env=("STACKING_VAR=from_type",),
        create_directory=(str(output_file.parent),),
    )

    updated_agent_types = {**host.mngr_ctx.config.agent_types, agent_type_name: agent_type_config}
    updated_config = host.mngr_ctx.config.model_copy_update(
        to_update(host.mngr_ctx.config.field_ref().agent_types, updated_agent_types),
    )
    updated_ctx = host.mngr_ctx.model_copy_update(
        to_update(host.mngr_ctx.field_ref().config, updated_config),
    )

    agent = _create_minimal_agent(host, temp_dir)

    options = CreateAgentOptions(
        name=AgentName("prov-stack"),
        agent_type=agent_type_name,
        command=CommandString("sleep 1"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="STACKING_VAR", value="from_cli"),),
        ),
        provisioning=AgentProvisioningOptions(
            extra_provision_commands=(f"echo 'cli_second' >> {output_file}",),
        ),
    )

    host.provision_agent(agent, options, updated_ctx)

    assert output_file.exists()
    lines = output_file.read_text().strip().split("\n")
    assert lines[0] == "agent_type_first"
    assert lines[1] == "cli_second"

    # CLI env var should override agent type env var (since it comes later in the tuple,
    # and _collect_agent_env_vars iterates env_vars in order with later values winning)
    env_path = host.get_agent_env_path(agent)
    env_content = env_path.read_text()
    assert "STACKING_VAR=from_cli" in env_content


def test_provision_agent_inherits_parent_type_provisioning(
    host_with_temp_dir: tuple[Host, Path],
) -> None:
    """Child agent types should inherit provisioning fields from their parent type.

    When [agent_types.generic] has extra_provision_command, a child type
    with parent_type = "generic" should inherit those commands even if
    the child doesn't define its own provisioning fields.
    """
    host, temp_dir = host_with_temp_dir

    parent_type = AgentTypeName("generic")
    child_type = AgentTypeName("child-of-generic")
    marker_file = temp_dir / "parent_inherit_test" / "marker.txt"

    parent_config = AgentTypeConfig(
        extra_provision_command=(f"echo 'from_parent' > {marker_file}",),
        create_directory=(str(marker_file.parent),),
    )
    child_config = AgentTypeConfig(
        parent_type=parent_type,
        cli_args=("--some-flag",),
    )

    updated_agent_types = {
        **host.mngr_ctx.config.agent_types,
        parent_type: parent_config,
        child_type: child_config,
    }
    updated_config = host.mngr_ctx.config.model_copy_update(
        to_update(host.mngr_ctx.config.field_ref().agent_types, updated_agent_types),
    )
    updated_ctx = host.mngr_ctx.model_copy_update(
        to_update(host.mngr_ctx.field_ref().config, updated_config),
    )

    agent = _create_minimal_agent(host, temp_dir)

    options = CreateAgentOptions(
        name=AgentName("prov-inherit"),
        agent_type=child_type,
        command=CommandString("sleep 1"),
    )

    host.provision_agent(agent, options, updated_ctx)

    # Parent's provisioning commands should have been executed
    assert marker_file.exists()
    assert "from_parent" in marker_file.read_text()
