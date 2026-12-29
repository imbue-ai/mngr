"""Integration tests for OuterHost connections over real SSH."""

import os
import resource
import shlex
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from uuid import uuid4

import paramiko
import psutil
import pytest
from pyinfra.api import State as PyinfraState
from pyinfra.api.inventory import Inventory

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import HostConnectAbandonedError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostKeyMismatchError
from imbue.mngr.errors import LocalFileDescriptorsExhaustedError
from imbue.mngr.hosts.outer_host import OuterHost
from imbue.mngr.hosts.outer_host import SshTransportCensus
from imbue.mngr.hosts.outer_host import take_ssh_transport_census
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.primitives import HostId
from imbue.mngr.providers.ssh_utils import add_host_to_known_hosts
from imbue.mngr.providers.ssh_utils import create_pyinfra_host
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.ssh_transport import SSH_CONNECT_HANDSHAKE_RETRY_DEADLINE_SECONDS
from imbue.mngr.utils.testing import assert_runs_leave_no_descriptors_or_child_processes_behind
from imbue.mngr.utils.testing import in_process_paramiko_sshd
from imbue.mngr.utils.testing import make_client_and_host_ssh_keys
from imbue.mngr.utils.testing import write_ssh_config_reaching_port_through_proxy_command

_PROXIED_HOST_ALIAS: Final[str] = "proxied-outer-host"
_PROXIED_SESSION_COUNT: Final[int] = 5
_RELEASE_SETTLE_TIMEOUT_SECONDS: Final[float] = 10.0
# FD_SETSIZE: select() rejects any descriptor numbered at or above it.
_SELECT_DESCRIPTOR_LIMIT: Final[int] = 1024
# Room above the limit for the descriptors a connect attempt opens.
_DESCRIPTOR_HEADROOM: Final[int] = 64
_EMPTY_SSH_TRANSPORT_CENSUS: Final[SshTransportCensus] = SshTransportCensus(
    running_count=0, proxied_count=0, active_proxied_count=0
)


def _make_outer_host_from_ssh_config(
    ssh_config_path: Path, known_hosts_path: Path, mngr_ctx: MngrContext
) -> OuterHost:
    """An outer host built like ``create_ssh_pyinfra_host_using_user_config``, but reading the given ssh_config instead of ``~/.ssh/config``."""
    host_data: dict[str, object] = {
        "ssh_config_file": str(ssh_config_path),
        "ssh_known_hosts_file": str(known_hosts_path),
        "ssh_strict_host_key_checking": "accept-new",
    }
    inventory = Inventory(([(_PROXIED_HOST_ALIAS, host_data)], {}))
    pyinfra_host = inventory.get_host(_PROXIED_HOST_ALIAS)
    pyinfra_host.init(PyinfraState(inventory=inventory))
    return OuterHost(id=HostId.generate(), connector=PyinfraConnector(pyinfra_host), mngr_ctx=mngr_ctx)


@contextmanager
def _ssh_config_reaching_a_paramiko_sshd_through_a_proxy_command(tmp_path: Path) -> Generator[Path, None, None]:
    """Run an in-process sshd and yield an ssh_config whose ``_PROXIED_HOST_ALIAS`` reaches it through a ProxyCommand."""
    client_private_key, host_private_key = make_client_and_host_ssh_keys(tmp_path)
    with in_process_paramiko_sshd(
        host_private_key, client_private_key, is_auth_held=False, dropped_connection_count=0
    ) as (port, _server):
        yield write_ssh_config_reaching_port_through_proxy_command(
            tmp_path, _PROXIED_HOST_ALIAS, port, client_private_key
        )


def _write_ssh_config_with_proxy_command(tmp_path: Path, proxy_command: str) -> Path:
    """Write an ssh_config whose ``_PROXIED_HOST_ALIAS`` goes through ``proxy_command`` and nothing else."""
    ssh_config_path = tmp_path / "ssh_config"
    ssh_config_path.write_text(f"Host {_PROXIED_HOST_ALIAS}\n  ProxyCommand {proxy_command}\n")
    return ssh_config_path


def _run_one_outer_host_session(ssh_config_path: Path, known_hosts_path: Path, mngr_ctx: MngrContext) -> None:
    """Open an outer host through ``ssh_config_path``, run a command on it, and disconnect it."""
    outer = _make_outer_host_from_ssh_config(ssh_config_path, known_hosts_path, mngr_ctx)
    result = outer.execute_idempotent_command("echo proxied-session-58213")
    outer.disconnect()
    assert result.success
    assert result.stdout.strip() == "proxied-session-58213"


@pytest.mark.timeout(60)
def test_outer_host_sessions_through_a_proxy_command_leave_no_descriptors_or_child_processes_behind(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """Each session's ProxyCommand child and its pipes are gone once the outer host disconnects."""
    known_hosts_path = tmp_path / "known_hosts"

    with _ssh_config_reaching_a_paramiko_sshd_through_a_proxy_command(tmp_path) as ssh_config_path:
        assert_runs_leave_no_descriptors_or_child_processes_behind(
            lambda: _run_one_outer_host_session(ssh_config_path, known_hosts_path, temp_mngr_ctx),
            _PROXIED_SESSION_COUNT,
        )


def _run_one_outer_host_session_whose_proxy_dies_between_commands(
    ssh_config_path: Path, known_hosts_path: Path, mngr_ctx: MngrContext
) -> None:
    """Run a command, kill the session's ProxyCommand, then run a second command, which has to reconnect."""
    this_process = psutil.Process()
    outer = _make_outer_host_from_ssh_config(ssh_config_path, known_hosts_path, mngr_ctx)
    child_pids_before_connecting = {child.pid for child in this_process.children()}
    first_result = outer.execute_idempotent_command("echo before-proxy-death-40417")
    proxy_processes = [child for child in this_process.children() if child.pid not in child_pids_before_connecting]
    for proxy_process in proxy_processes:
        proxy_process.kill()
    is_proxy_dead = poll_until(
        lambda: all(proxy_process.status() == psutil.STATUS_ZOMBIE for proxy_process in proxy_processes),
        timeout=_RELEASE_SETTLE_TIMEOUT_SECONDS,
    )
    second_result = outer.execute_idempotent_command("echo after-proxy-death-40417")
    outer.disconnect()

    assert len(proxy_processes) == 1
    assert is_proxy_dead
    assert first_result.stdout.strip() == "before-proxy-death-40417"
    assert second_result.success
    assert second_result.stdout.strip() == "after-proxy-death-40417"


@pytest.mark.flaky
@pytest.mark.timeout(60)
def test_a_connection_dropped_for_a_retry_releases_its_proxy_command_once_the_outer_host_reconnects(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """A session whose ProxyCommand dies mid-session reconnects, and the dead connection's child and pipes go too.

    The retry drops the dead connection without closing it, and the reconnect replaces it.
    paramiko's reader thread never notices that a ProxyCommand hit end of file, so that
    transport stays alive until something closes it.
    """
    known_hosts_path = tmp_path / "known_hosts"

    with _ssh_config_reaching_a_paramiko_sshd_through_a_proxy_command(tmp_path) as ssh_config_path:
        assert_runs_leave_no_descriptors_or_child_processes_behind(
            lambda: _run_one_outer_host_session_whose_proxy_dies_between_commands(
                ssh_config_path, known_hosts_path, temp_mngr_ctx
            ),
            _PROXIED_SESSION_COUNT,
        )


def _census_of_threads_started_since(threads_before: frozenset[threading.Thread]) -> SshTransportCensus:
    return take_ssh_transport_census([thread for thread in threading.enumerate() if thread not in threads_before])


@pytest.mark.timeout(60)
def test_ssh_transport_census_counts_a_proxy_command_transport_until_its_outer_host_disconnects(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """The in-process sshd's own transport is counted as running too, but not as proxied."""
    with _ssh_config_reaching_a_paramiko_sshd_through_a_proxy_command(tmp_path) as ssh_config_path:
        threads_before_connecting = frozenset(threading.enumerate())
        outer = _make_outer_host_from_ssh_config(ssh_config_path, tmp_path / "known_hosts", temp_mngr_ctx)
        outer.connect()
        census_while_connected = _census_of_threads_started_since(threads_before_connecting)
        outer.disconnect()
        is_census_empty_after_disconnect = poll_until(
            lambda: _census_of_threads_started_since(threads_before_connecting) == _EMPTY_SSH_TRANSPORT_CENSUS,
            timeout=_RELEASE_SETTLE_TIMEOUT_SECONDS,
        )

    assert census_while_connected == SshTransportCensus(running_count=2, proxied_count=1, active_proxied_count=1)
    assert is_census_empty_after_disconnect


@contextmanager
def _every_descriptor_select_can_watch_taken() -> Generator[None, None, None]:
    """Hold every descriptor number below ``select()``'s limit, so the next one this process opens is out of its range.

    That is the state a process that leaked about a thousand descriptors is in. The soft
    descriptor limit is raised for the duration if it would stop the process short of it.
    """
    soft_limit, hard_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed_limit = _SELECT_DESCRIPTOR_LIMIT + _DESCRIPTOR_HEADROOM
    if hard_limit != resource.RLIM_INFINITY and hard_limit < needed_limit:
        pytest.skip(f"RLIMIT_NOFILE's hard limit ({hard_limit}) is below {needed_limit}")
    if soft_limit != resource.RLIM_INFINITY and soft_limit < needed_limit:
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed_limit, hard_limit))
    filler_fds: list[int] = []
    try:
        # The lowest free number is always the one handed out, so this stops once every number below the limit is held.
        while not filler_fds or filler_fds[-1] < _SELECT_DESCRIPTOR_LIMIT - 1:
            filler_fds.append(os.open(os.devnull, os.O_RDONLY))
        yield
    finally:
        for filler_fd in filler_fds:
            os.close(filler_fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft_limit, hard_limit))


@pytest.mark.timeout(60)
def test_a_connect_made_after_this_process_ran_out_of_descriptors_fails_at_once_as_descriptor_exhaustion(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """A ProxyCommand whose pipe ``select()`` cannot watch fails the connect without a retry and names the cause.

    paramiko reports it as a banner read failure or "No existing session", either of which
    otherwise means a slow sshd worth retrying until the handshake deadline.
    """
    ssh_config_path = _write_ssh_config_with_proxy_command(tmp_path, shlex.join(["sh", "-c", "exec sleep 52817"]))
    outer = _make_outer_host_from_ssh_config(ssh_config_path, tmp_path / "known_hosts", temp_mngr_ctx)

    with _every_descriptor_select_can_watch_taken():
        started_at = time.monotonic()
        with pytest.raises(LocalFileDescriptorsExhaustedError, match="run out of file descriptors"):
            outer.connect()
        elapsed_seconds = time.monotonic() - started_at

    assert elapsed_seconds < SSH_CONNECT_HANDSHAKE_RETRY_DEADLINE_SECONDS


def _connect_recording_its_error(outer: OuterHost, errors: list[Exception]) -> None:
    try:
        outer.connect()
    except HostConnectionError as e:
        errors.append(e)


def _is_running_with_marker_in_its_command(process: psutil.Process, marker: str) -> bool:
    try:
        return marker in " ".join(process.cmdline())
    except psutil.NoSuchProcess:
        # Exited since it was listed, or (on macOS) a zombie not yet reaped.
        return False


def _proxy_command_children(marker: str) -> list[psutil.Process]:
    return [
        child
        for child in psutil.Process().children(recursive=True)
        if _is_running_with_marker_in_its_command(child, marker)
    ]


@pytest.mark.timeout(60)
def test_a_connect_waiting_on_an_ssh_banner_gives_up_as_soon_as_its_concurrency_group_shuts_down(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """The in-flight handshake is closed rather than ridden out (banner timeout, then retries until the deadline).

    The shape of a quit on a network that lets TCP through to a workspace but never brings back its SSH banner.
    """
    marker = "52818"
    ssh_config_path = _write_ssh_config_with_proxy_command(tmp_path, shlex.join(["sh", "-c", f"exec sleep {marker}"]))
    errors: list[Exception] = []
    with ConcurrencyGroup(name=f"connect-under-shutdown-{uuid4().hex}") as concurrency_group:
        mngr_ctx = temp_mngr_ctx.model_copy_update(
            to_update(temp_mngr_ctx.field_ref().concurrency_group, concurrency_group)
        )
        outer = _make_outer_host_from_ssh_config(ssh_config_path, tmp_path / "known_hosts", mngr_ctx)
        threads_before_connecting = frozenset(threading.enumerate())
        connect_thread = threading.Thread(target=_connect_recording_its_error, args=(outer, errors), daemon=True)
        connect_thread.start()
        # paramiko closes only a transport whose session has started.
        assert poll_until(
            lambda: _census_of_threads_started_since(threads_before_connecting).active_proxied_count == 1, timeout=10
        )

        shutdown_started_at = time.monotonic()
        concurrency_group.shutdown()
        connect_thread.join(timeout=SSH_CONNECT_HANDSHAKE_RETRY_DEADLINE_SECONDS)
        elapsed_seconds = time.monotonic() - shutdown_started_at

    assert not connect_thread.is_alive()
    assert elapsed_seconds < 2.0
    assert len(errors) == 1 and isinstance(errors[0], HostConnectAbandonedError)
    assert poll_until(lambda: _proxy_command_children(marker) == [], timeout=_RELEASE_SETTLE_TIMEOUT_SECONDS)


def _connect_outer_host_expecting_an_incompatible_banner(
    ssh_config_path: Path, known_hosts_path: Path, mngr_ctx: MngrContext
) -> None:
    outer = _make_outer_host_from_ssh_config(ssh_config_path, known_hosts_path, mngr_ctx)
    with pytest.raises(HostConnectionError, match="Incompatible version"):
        outer.connect()


@pytest.mark.timeout(60)
def test_a_failed_connect_through_a_proxy_command_releases_its_child_and_pipes_before_any_disconnect(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """A failed connect attempt's ProxyCommand is released at once, since the handshake retry's next attempt replaces it.

    The proxy answers with a banner paramiko refuses and stays running, which fails the attempt
    without retrying it.
    """
    ssh_config_path = _write_ssh_config_with_proxy_command(
        tmp_path, shlex.join(["sh", "-c", "printf 'SSH-1.0-incompatible\\r\\n'; exec sleep 75913"])
    )
    known_hosts_path = tmp_path / "known_hosts"

    assert_runs_leave_no_descriptors_or_child_processes_behind(
        lambda: _connect_outer_host_expecting_an_incompatible_banner(ssh_config_path, known_hosts_path, temp_mngr_ctx),
        1,
    )


def _run_echo_on_outer_host_pinned_to(
    public_key_line: str, port: int, client_private_key: Path, known_hosts_path: Path, mngr_ctx: MngrContext
) -> str:
    """Pin ``public_key_line`` for the in-process sshd, connect the way providers do, and return the echoed text."""
    add_host_to_known_hosts(known_hosts_path, "127.0.0.1", port, public_key_line)
    pyinfra_host = create_pyinfra_host("127.0.0.1", port, client_private_key, known_hosts_path)
    outer = OuterHost(id=HostId.generate(), connector=PyinfraConnector(pyinfra_host), mngr_ctx=mngr_ctx)
    try:
        return outer.execute_idempotent_command("echo pinned-key-81734").stdout.strip()
    finally:
        outer.disconnect()


@pytest.mark.timeout(60)
def test_a_host_serving_a_key_other_than_its_pin_fails_as_a_host_key_mismatch(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """A host whose served key differs from the pinned one is refused as a key mismatch, not a generic failure.

    The same server, pinned with the key it actually serves, answers -- so the
    refusal is the key's doing, not the connection's.
    """
    client_private_key, host_private_key = make_client_and_host_ssh_keys(tmp_path)
    served_key_line = Path(f"{host_private_key}.pub").read_text().strip()
    other_key = paramiko.ECDSAKey.generate()
    other_key_line = f"{other_key.get_name()} {other_key.get_base64()}"

    with in_process_paramiko_sshd(
        host_private_key, client_private_key, is_auth_held=False, dropped_connection_count=0
    ) as (port, _server):
        with pytest.raises(HostKeyMismatchError):
            _run_echo_on_outer_host_pinned_to(
                other_key_line, port, client_private_key, tmp_path / "known_hosts_other", temp_mngr_ctx
            )
        assert (
            _run_echo_on_outer_host_pinned_to(
                served_key_line, port, client_private_key, tmp_path / "known_hosts_served", temp_mngr_ctx
            )
            == "pinned-key-81734"
        )
