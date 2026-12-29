"""Concrete OuterHost: a minimal pyinfra-backed host with no agent / lifecycle /
snapshot / tag machinery.

Used to access the underlying machine (VPS, local box, SSH-reachable docker
daemon host) that hosts a container/sandbox managed by mngr. Has no host_dir,
no certified data, no agents, no idle tracking. Just file ops, command
execution, and SSH info.

A regular Host (which implements OnlineHostInterface, which extends
OuterHostInterface) is also an OuterHostInterface, so providers whose outer
is itself an mngr-managed Host can return that Host directly. OuterHost is for
the cases where the outer is *not* an mngr-managed host (e.g. the VPS hosting
a container, or the SSH-reachable docker daemon machine).
"""

from __future__ import annotations

import errno
import io
import os
import re
import select
import shlex
import stat
import subprocess
import threading
import time
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Final
from typing import IO
from typing import Iterator
from typing import Mapping
from uuid import uuid4

from loguru import logger
from paramiko import AuthenticationException
from paramiko import BadHostKeyException
from paramiko import Channel
from paramiko import ChannelException
from paramiko import ProxyCommand
from paramiko import SFTPClient
from paramiko import SFTPError
from paramiko import SSHClient
from paramiko import SSHException
from paramiko import Transport
from paramiko.common import cMSG_CHANNEL_REQUEST
from paramiko.message import Message
from paramiko.ssh_exception import NoValidConnectionsError
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SkipValidation
from pyinfra.api import Host as PyinfraHost
from pyinfra.api.command import StringCommand
from pyinfra.api.exceptions import ConnectError
from pyinfra.connectors.util import CommandOutput
from pyinfra.connectors.util import OutputLine
from tenacity import Retrying
from tenacity import retry
from tenacity import retry_if_exception
from tenacity import stop_after_attempt
from tenacity import stop_after_delay
from tenacity import wait_chain
from tenacity import wait_fixed

from imbue.concurrency_group.errors import ProcessSetupError
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import CommandStartError
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectAbandonedError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostKeyMismatchError
from imbue.mngr.errors import LocalFileDescriptorsExhaustedError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.common import LOCAL_CONNECTOR_NAME
from imbue.mngr.hosts.common import get_ssh_known_hosts_file
from imbue.mngr.hosts.pyinfra_host_builder import build_pyinfra_host
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import FileTailRead
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import VolumeFile
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.utils.command_logging import loggable_command
from imbue.mngr.utils.command_logging import withheld_command_label
from imbue.mngr.utils.file_utils import fsync_path
from imbue.mngr.utils.file_utils import write_bytes_with_mode
from imbue.mngr.utils.read_deadline import remaining_read_timeout
from imbue.mngr.utils.ssh_transport import SSH_CONNECT_HANDSHAKE_RETRY_BACKOFF_SECONDS
from imbue.mngr.utils.ssh_transport import SSH_CONNECT_HANDSHAKE_RETRY_DEADLINE_SECONDS


@contextmanager
def _raise_local_spawn_failure_as_command_start_error(command: str) -> Generator[None, None, None]:
    """Turn a local process that could not be spawned (e.g. its argv holds a NUL byte) into a ``CommandStartError``.

    The concurrency group reports a failed spawn as ``ProcessSetupError``, which is not a ``MngrError``,
    so it would escape every caller that handles a host's failures as one.
    """
    try:
        yield
    except ProcessSetupError as e:
        raise CommandStartError(f"Could not start command ({e.stderr}): {loggable_command(command)}") from e


def create_local_pyinfra_host() -> PyinfraHost:
    return build_pyinfra_host("@local")


def create_ssh_pyinfra_host_using_user_config(
    hostname: str,
    port: int | None = None,
    user: str | None = None,
) -> PyinfraHost:
    """Create a pyinfra SSH host that defers credential resolution to OpenSSH.

    Used for outer-host SSH connections where mngr does not own the credentials
    (e.g. ``DOCKER_HOST=ssh://user@host``). The user's ``~/.ssh/config`` and
    ssh-agent supply the key.

    No ``ssh_key`` / ``ssh_known_hosts_file`` is set so paramiko falls back to
    its default lookup chain (``~/.ssh/id_*``, agent, ``~/.ssh/known_hosts``).
    """
    host_data: dict[str, object] = {}
    if user is not None:
        host_data["ssh_user"] = user
    if port is not None:
        host_data["ssh_port"] = port

    return build_pyinfra_host(hostname, host_data)


def _local_dir_entry(entry_path: str) -> VolumeFile | None:
    """Stat a local path into a VolumeFile, or None if it cannot be stat'd.

    Classification uses ``lstat`` (does not follow symlinks) so it matches the
    remote SFTP listing, which also reports symlink attributes rather than their
    targets -- local and remote agree on the full entry type (symlinks classify
    as ``SYMLINK``, devices/pipes/sockets as their own types) and on the mode
    string surfaced as ``permissions``.
    """
    try:
        st = os.lstat(entry_path)
    except OSError:
        return None
    return VolumeFile(
        path=entry_path,
        file_type=FileType.from_stat_mode(st.st_mode),
        mtime=int(st.st_mtime),
        size=st.st_size,
        permissions=stat.filemode(st.st_mode),
    )


def _list_directory_local(path: Path, recursive: bool) -> list[VolumeFile]:
    """List a directory on the local filesystem."""
    entries: list[VolumeFile] = []
    str_path = str(path)
    if recursive:
        for root, dirs, files in os.walk(str_path):
            for name in dirs + files:
                entry = _local_dir_entry(os.path.join(root, name))
                if entry is not None:
                    entries.append(entry)
    else:
        try:
            names = os.listdir(str_path)
        except OSError:
            return []
        for name in names:
            entry = _local_dir_entry(os.path.join(str_path, name))
            if entry is not None:
                entries.append(entry)
    return entries


@pure
def _bounded_tail_read_size(file_size: int, start_byte: int, max_byte_count: int | None) -> int:
    """How many bytes a tail read from ``start_byte`` returns: to EOF, capped at ``max_byte_count``."""
    remaining = max(0, file_size - start_byte)
    return remaining if max_byte_count is None else min(remaining, max_byte_count)


def _is_missing_file_sftp_error(error: IOError) -> bool:
    """Whether an SFTP read failed because the remote file does not exist."""
    error_msg = str(error)
    return "No such file" in error_msg or "not found" in error_msg.lower()


def _is_remote_directory(sftp: SFTPClient, path: str) -> bool:
    """Whether ``path`` is a directory, asked of the server rather than inferred.

    An SFTP server refuses to open a directory for reading with an opaque
    failure whose message is server-specific, so the only portable way to tell
    that case apart from a genuine read error is to ask what the path is. A
    stat that itself fails answers False, leaving the original error to stand.
    """
    try:
        attrs = sftp.stat(path)
    except IOError as e:
        logger.trace("stat failed while classifying {}: {}", path, e)
        return False
    return attrs.st_mode is not None and stat.S_ISDIR(attrs.st_mode)


def _sftp_walk(sftp: SFTPClient, dir_path: str, recursive: bool) -> list[VolumeFile]:
    """List a remote directory via SFTP ``listdir_attr``, optionally recursing.

    Entry paths are absolute (built from ``dir_path``). Classification uses the
    entry's own mode (SFTP reports symlink attributes, not their targets), so a
    symlink is reported as ``SYMLINK`` and is not descended into, matching the
    ``lstat``-based local listing. A directory that cannot be listed (e.g. does
    not exist) yields no entries.
    """
    try:
        attrs = sftp.listdir_attr(dir_path)
    except IOError as e:
        logger.trace("list_directory failed for {}: {}", dir_path, e)
        return []
    base = dir_path.rstrip("/")
    entries: list[VolumeFile] = []
    for attr in attrs:
        entry_path = f"{base}/{attr.filename}"
        # SFTP may omit st_mode; without it we cannot classify, so fall back to
        # FILE (and leave permissions None) rather than guessing.
        if attr.st_mode is not None:
            file_type = FileType.from_stat_mode(attr.st_mode)
            permissions: str | None = stat.filemode(attr.st_mode)
        else:
            file_type = FileType.FILE
            permissions = None
        entries.append(
            VolumeFile(
                path=entry_path,
                file_type=file_type,
                mtime=int(attr.st_mtime) if attr.st_mtime is not None else 0,
                size=int(attr.st_size) if attr.st_size is not None else 0,
                permissions=permissions,
            )
        )
        if recursive and file_type == FileType.DIRECTORY:
            entries.extend(_sftp_walk(sftp, entry_path, recursive))
    return entries


# Interval for paramiko transport-level keepalives, set on every SSH connection
# at connect time. paramiko sends these without awaiting a reply, so they do not
# detect a wedged-but-ACKing sshd on their own; what they provide is periodic
# *writes*, so a silently dead TCP path (laptop slept mid-operation, NAT state
# dropped, peer vanished without a FIN) surfaces as a transport error within the
# TCP retransmission window instead of never -- a reader blocked in ``recv()``
# on such a path would otherwise wait forever, since a pure reader generates no
# traffic of its own for TCP to fail on.
SSH_KEEPALIVE_INTERVAL_SECONDS: Final[int] = 15

# Bound on opening a new channel on an established transport (exec sessions,
# SFTP). A healthy sshd answers a channel open within a round trip; only a
# wedged one stalls, and an unbounded open would hang there indefinitely.
SSH_CHANNEL_OPEN_TIMEOUT_SECONDS: Final[float] = 30.0

# Per-read silence bound applied to SFTP channels, and to the exec channel a
# remote write runs on, when the caller supplies no timeout. ``settimeout``
# applies per socket operation, so arbitrarily large transfers stay safe as
# long as bytes keep flowing.
SSH_CHANNEL_SILENCE_TIMEOUT_SECONDS: Final[float] = 300.0

# Size of each ``sendall`` call that feeds a remote write's bytes to its exec
# channel. paramiko's ``sendall`` re-slices the unsent remainder after every
# packet it puts on the wire, so handing it a whole large file would copy that
# file once per packet; bounded chunks keep the copying linear in the file size.
EXEC_WRITE_STDIN_CHUNK_BYTES: Final[int] = 64 * 1024


@pure
def is_dead_ssh_connection_error(exception: OSError) -> bool:
    """Whether this ``OSError`` is a connection this side still believes in, now dead.

    The three shapes that wreckage arrives in, which every caller has to treat
    alike: a socket pyinfra closed under us ("Socket is closed"); a peer that
    reset one we were still holding -- what a transport cached across a laptop
    sleep gets when it is next used; and a socket whose own local address
    vanished under it (``EADDRNOTAVAIL``) -- what a network switch, VPN toggle
    or sleep/wake does to a connection that outlives it, which the kernel then
    drops. paramiko's reader thread saves that ``recv`` failure and re-raises it
    bare from the next channel open. The reset is matched on the type and the
    lost address on the errno (49 on macOS, 99 on Linux), because the message of
    each is only the errno text, which no message match for the first shape
    will ever catch.

    Whichever it was, the connection cannot be reused: a retry has to disconnect
    and rebuild rather than let ``_ensure_connected`` hand the same dead one
    back. Shared so that a further shape of wire death is classified once instead
    of in each of the paths that have to react to it.
    """
    return (
        isinstance(exception, ConnectionResetError)
        or exception.errno == errno.EADDRNOTAVAIL
        or "Socket is closed" in str(exception)
    )


# The errnos a TCP connect fails with when it could not reach the host or its network at
# all. A refusal is absent because Python already raises that as its own
# ``ConnectionRefusedError``, whose errno differs between platforms.
_UNREACHABLE_PEER_ERRNOS: Final[frozenset[int]] = frozenset(
    (errno.EHOSTUNREACH, errno.EHOSTDOWN, errno.ENETUNREACH, errno.ENETDOWN)
)


@pure
def is_unreachable_peer_connect_error(exception: OSError) -> bool:
    """Whether this ``OSError`` is a connect that never reached a listening peer.

    The counterpart to :func:`is_dead_ssh_connection_error`: nothing was ever
    established here, so there is no connection to tear down and rebuild -- only
    a host that is not answering yet, or not answering from where this machine
    is sitting. Which shape the failure arrives in is decided by the network
    rather than by the host: paramiko folds ``ECONNREFUSED`` and
    ``EHOSTUNREACH`` into a ``NoValidConnectionsError`` (whose own errno is
    ``None``, so it has to be matched on the type) and re-raises every other
    connect failure bare.
    """
    return (
        isinstance(exception, (NoValidConnectionsError, ConnectionRefusedError))
        or exception.errno in _UNREACHABLE_PEER_ERRNOS
    )


def _exception_chain_with_context(exception: BaseException) -> Iterator[BaseException]:
    """Yield the exception and every exception behind it the way Python's traceback shows them, outermost first.

    Follows an explicit ``__cause__`` and, where there is none, an implicit
    ``__context__`` (an exception raised while handling another, without
    ``from``) unless it was suppressed: pyinfra raises its ``ConnectError``
    inside the ``except`` block that caught paramiko's exception, so that is the
    only link to it.
    """
    yield exception
    behind = (
        exception.__cause__
        if exception.__cause__ is not None or exception.__suppress_context__
        else exception.__context__
    )
    if behind is not None:
        yield from _exception_chain_with_context(behind)


# paramiko raises the same ``AuthenticationException`` both when sshd rejects every
# key ("Authentication failed.") and when sshd has not answered by ``auth_timeout``
# (``AuthHandler.wait_for_response``); this message is the only thing telling them apart.
_PARAMIKO_AUTH_TIMEOUT_MESSAGE: Final[str] = "Authentication timeout."


@pure
def is_ssh_auth_timeout(exception: BaseException) -> bool:
    """Whether paramiko gave up waiting for sshd to answer authentication somewhere behind this exception.

    ``OuterHost._ensure_connected`` reports every paramiko authentication
    failure as a ``HostAuthenticationError``, timeouts included, so a caller
    that needs to tell a slow sshd from a rejected key has to look at paramiko's
    own exception. Only that exact class counts: its subclasses
    (``BadAuthenticationType`` and the like) are always a refusal.
    """
    return any(
        type(link) is AuthenticationException and link.args == (_PARAMIKO_AUTH_TIMEOUT_MESSAGE,)
        for link in _exception_chain_with_context(exception)
    )


@pure
def is_transient_ssh_error(exception: BaseException) -> bool:
    """Check if the exception is a transient SSH connection error worth retrying.

    Matches:
    - OSError naming a dead connection, per :func:`is_dead_ssh_connection_error`
      (a stale socket from pyinfra, a peer that reset the connection, or a
      connection whose local address vanished)
    - SSHException (e.g. "SSH session not active" when transport dies),
      including ChannelException (server refused to open a new channel,
      e.g. MaxSessions limit -- the transport may still be alive)
    - EOFError (remote end closed connection)
    - SFTPError (the SFTP byte stream lost its framing, e.g. "Garbage packet
      received" after a read timed out mid-packet across a laptop sleep)
    - TimeoutError (pyinfra read_output_buffers timeout when the remote
      sshd is reloaded mid-command, e.g. during cloud-init bootstrap).
      Note: ``TimeoutError`` is an OSError subclass on Python 3, but the
      OSError branch above matches none of the dead-connection shapes, so
      bare timeouts fall through and need this explicit branch to be
      classified transient.
    """
    if isinstance(exception, OSError) and is_dead_ssh_connection_error(exception):
        return True
    if isinstance(exception, SSHException):
        return True
    if isinstance(exception, EOFError):
        return True
    if isinstance(exception, SFTPError):
        return True
    if isinstance(exception, TimeoutError):
        return True
    return False


# Retry policy for SSH operations that encounter transient connection errors: one
# pause per retry, so the attempt count follows from the backoff list. Exposed as
# constants so callers that bound a command per attempt can size the bound against the
# worst case (every attempt plus every backoff).
SSH_TRANSIENT_RETRY_BACKOFFS_SECONDS: Final[tuple[float, ...]] = (0.0, 1.0, 3.0, 6.0)
SSH_TRANSIENT_RETRY_MAX_ATTEMPTS: Final[int] = len(SSH_TRANSIENT_RETRY_BACKOFFS_SECONDS) + 1

# Shared retry decorator built from the policy above. Also used by the Host subclass in
# ``imbue.mngr.hosts.host``.
retry_on_transient_ssh_error = retry(
    retry=retry_if_exception(is_transient_ssh_error),
    stop=stop_after_attempt(SSH_TRANSIENT_RETRY_MAX_ATTEMPTS),
    wait=wait_chain(*(wait_fixed(seconds) for seconds in SSH_TRANSIENT_RETRY_BACKOFFS_SECONDS)),
    reraise=True,
)


# The transient SSH *handshake* failures a freshly provisioned or tunnel-fronted sshd
# (a new Modal sandbox, a new VPS) exhibits, each of which clears on its own within
# seconds. paramiko raises a distinct message per shape, and pyinfra wraps every one as
# ``ConnectError("SSH error (<paramiko message>)")``, so they are recognized by substring:
#   - "error reading ssh protocol banner": the endpoint accepted the TCP connection but
#     had not answered the SSH banner yet, or a fronting tunnel accepted then reset the
#     connection before the backend sshd was up.
#   - "no existing session": the transport was torn down mid-handshake, so paramiko's
#     ``get_remote_server_key`` finds no active session -- a tunnel blip during key
#     exchange, which can strike even after a readiness probe has already succeeded.
#   - "could not connect (timed out)": the TCP connect got no answer at all from an
#     endpoint a readiness probe has already authenticated through -- the same window as
#     the two above. Matched on the timeout specifically rather than on the shared
#     "could not connect" prefix, which also carries refusals.
# Refused/unreachable/auth/host-key failures are deliberately excluded (they carry other
# messages) so a genuinely-down host still fails fast.
_TRANSIENT_SSH_HANDSHAKE_CONNECT_ERROR_MESSAGES: Final[tuple[str, ...]] = (
    "error reading ssh protocol banner",
    "no existing session",
    "could not connect (timed out)",
)


def _is_transient_ssh_connect_error(exception: BaseException) -> bool:
    """Whether ``exception`` is a transient SSH handshake failure worth retrying.

    True only for pyinfra ``ConnectError``s whose message names one of
    ``_TRANSIENT_SSH_HANDSHAKE_CONNECT_ERROR_MESSAGES`` (defined above).
    """
    if not isinstance(exception, ConnectError):
        return False
    message = str(exception).lower()
    return any(known in message for known in _TRANSIENT_SSH_HANDSHAKE_CONNECT_ERROR_MESSAGES)


def _underlying_connect_error(error: ConnectError) -> BaseException | None:
    """The exception (paramiko's, or the socket's) a pyinfra ``ConnectError`` stands for, or None.

    pyinfra raises its ``ConnectError`` inside the ``except`` that caught
    paramiko's exception, so that is where the underlying class is.
    """
    return error.__cause__ if error.__cause__ is not None else error.__context__


def _connect_pyinfra_host_retrying_transient_handshake_failures(
    pyinfra_host: PyinfraHost,
    deadline_seconds: float,
    backoff_seconds: float,
    shutdown_event: ShutdownEvent,
) -> None:
    """Connect a pyinfra host, retrying transient handshake failures until it answers, the deadline passes, or shutdown.

    A connect that was retried and still failed logs how long it was ridden out
    and how it last failed, so a host whose handshake stays flaky for longer than
    ``deadline_seconds`` can be told apart from one that refused outright.

    Setting ``shutdown_event`` closes the attempt in flight, whose handshake then
    fails within a tenth of a second, and stops the retries, including during
    the backoff between two attempts. An attempt whose SSH session has not
    started when the event is set has no active transport to close, so it runs
    to the end of its own timeouts, handshake included; no attempt follows it.

    Raises:
        HostConnectAbandonedError: when ``shutdown_event`` is set before the
            connect succeeds.
    """
    _raise_if_connect_abandoned(shutdown_event)
    retrying = Retrying(
        retry=retry_if_exception(_is_transient_ssh_connect_error),
        stop=stop_after_delay(deadline_seconds),
        wait=wait_fixed(backoff_seconds),
        sleep=lambda seconds: _sleep_for_backoff_or_until_connect_abandoned(shutdown_event, seconds),
        reraise=True,
    )
    try:
        with shutdown_event.call_on_set(lambda: _close_ssh_transport_of_connect_in_flight(pyinfra_host)):
            retrying(lambda: _connect_pyinfra_host_unless_abandoned(pyinfra_host, shutdown_event))
    except ConnectError as e:
        if shutdown_event.is_set():
            raise HostConnectAbandonedError(f"Gave up connecting to the host: shutting down ({e})") from e
        attempt_count = retrying.statistics["attempt_number"]
        if attempt_count > 1:
            underlying = _underlying_connect_error(e)
            logger.warning(
                "Gave up connecting to the host after {} attempts over {:.1f}s (deadline {}s, stopped because {}); "
                "the last attempt's underlying error was {}",
                attempt_count,
                time.monotonic() - retrying.statistics["start_time"],
                deadline_seconds,
                "the deadline passed" if _is_transient_ssh_connect_error(e) else "the last failure is not retried",
                None if underlying is None else type(underlying).__name__,
            )
        raise


def _raise_if_connect_abandoned(shutdown_event: ShutdownEvent) -> None:
    if shutdown_event.is_set():
        raise HostConnectAbandonedError("Gave up connecting to the host: shutting down")


def _sleep_for_backoff_or_until_connect_abandoned(shutdown_event: ShutdownEvent, seconds: float) -> None:
    """Sleep for ``seconds``, waking early once ``shutdown_event`` is set."""
    shutdown_event.wait(seconds)


def _connect_pyinfra_host_unless_abandoned(pyinfra_host: PyinfraHost, shutdown_event: ShutdownEvent) -> None:
    """One connect attempt, refused once shutdown is set: tenacity starts an attempt after its backoff unchecked."""
    _raise_if_connect_abandoned(shutdown_event)
    _connect_pyinfra_host_releasing_replaced_clients(pyinfra_host)


def _close_ssh_transport_of_connect_in_flight(pyinfra_host: PyinfraHost) -> None:
    """Close the transport of a connect in flight, so its handshake fails at once; called from another thread.

    Only the transport, which closes without blocking: the connecting thread
    releases the client, and any ProxyCommand it holds, once its attempt fails.
    """
    transport = _get_ssh_transport(pyinfra_host)
    if transport is None:
        return
    try:
        transport.close()
    except (OSError, SSHException) as e:
        logger.debug("Ignored error closing the transport of a connect in flight: {}", e)


def _get_paramiko_client(pyinfra_host: Any) -> SSHClient | None:
    """The paramiko client a pyinfra host holds, or None for non-SSH connectors and not-yet-connected hosts."""
    try:
        return pyinfra_host.connector.client
    except AttributeError:
        return None


def _get_ssh_transport(pyinfra_host: Any) -> Transport | None:
    """Extract the paramiko Transport from a pyinfra host, or None for non-SSH connectors."""
    client = _get_paramiko_client(pyinfra_host)
    if client is not None:
        return client.get_transport()
    return None


# How long a closed transport's thread gets to exit before its ProxyCommand child is freed.
_TRANSPORT_THREAD_EXIT_TIMEOUT_SECONDS: Final[float] = 5.0
# How long a ProxyCommand child gets to exit after it is told to terminate, and again after it is killed.
_PROXY_COMMAND_EXIT_TIMEOUT_SECONDS: Final[float] = 5.0


def _close_paramiko_client_logging_errors(client: SSHClient) -> None:
    try:
        client.close()
    except (OSError, SSHException) as e:
        logger.debug("Ignored error closing a paramiko client: {}", e)


class SshTransportCensus(FrozenModel):
    """Counts of the paramiko transport threads among a given set of threads."""

    running_count: int = Field(description="Transport threads still running")
    proxied_count: int = Field(description="Running transports connected through a ProxyCommand child")
    active_proxied_count: int = Field(description="Proxied transports whose session is still active")


def take_ssh_transport_census(threads: Sequence[threading.Thread]) -> SshTransportCensus:
    """Count the paramiko transports among ``threads`` (``threading.enumerate()`` for the whole process)."""
    transports = [thread for thread in threads if isinstance(thread, Transport)]
    proxied_transports = [transport for transport in transports if isinstance(transport.sock, ProxyCommand)]
    return SshTransportCensus(
        running_count=len(transports),
        proxied_count=len(proxied_transports),
        active_proxied_count=sum(1 for transport in proxied_transports if transport.is_active()),
    )


def close_paramiko_client_releasing_its_proxy_command(client: SSHClient) -> None:
    """Close a paramiko client and free the pipes and child process of the ProxyCommand it connected through, if any.

    paramiko's ``ProxyCommand.close()`` only signals the proxy child: its three pipes stay
    open and the child stays unreaped until the transport is garbage-collected. A transport
    holds bound methods of itself, so only a full collection frees it, and a long-running
    process can run out of descriptors first (paramiko issues #1713 and #1715).
    """
    transport = client.get_transport()
    _close_paramiko_client_logging_errors(client)
    if transport is None:
        return
    proxy_command = transport.sock
    if not isinstance(proxy_command, ProxyCommand):
        return
    # The transport's thread closes its proxy, which signals the child's pid, as it exits.
    # Reaping the child before then would let that signal reach a reused pid.
    if transport.is_alive():
        transport.join(timeout=_TRANSPORT_THREAD_EXIT_TIMEOUT_SECONDS)
    if transport.is_alive():
        logger.warning(
            "An SSH transport's thread did not exit within {}s of closing; leaving its ProxyCommand to the "
            "garbage collector",
            _TRANSPORT_THREAD_EXIT_TIMEOUT_SECONDS,
        )
        return
    _close_pipes_and_reap_proxy_command_process(proxy_command.process)


def _close_pipes_and_reap_proxy_command_process(process: subprocess.Popen[bytes]) -> None:
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
    process.terminate()
    try:
        process.wait(timeout=_PROXY_COMMAND_EXIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(
            "An SSH ProxyCommand did not exit within {}s of being told to terminate; killing it",
            _PROXY_COMMAND_EXIT_TIMEOUT_SECONDS,
        )
        _kill_and_reap_proxy_command_process(process)


def _kill_and_reap_proxy_command_process(process: subprocess.Popen[bytes]) -> None:
    """Kill a ProxyCommand child and reap it, giving up after a bounded wait.

    A killed process can still outlive the wait while it is stuck in an uninterruptible
    kernel call. Giving up is safe: subprocess keeps an unreaped ``Popen`` it frees and
    reaps it later, so its pid is never reused while this process still refers to it.
    """
    process.kill()
    try:
        process.wait(timeout=_PROXY_COMMAND_EXIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(
            "An SSH ProxyCommand did not exit within {}s of being killed; leaving it for subprocess to reap",
            _PROXY_COMMAND_EXIT_TIMEOUT_SECONDS,
        )


def _close_pyinfra_host_paramiko_client(pyinfra_host: PyinfraHost) -> None:
    """Close the paramiko client a pyinfra host holds, if any, releasing its ProxyCommand. A no-op for local connectors."""
    client = _get_paramiko_client(pyinfra_host)
    if client is not None:
        close_paramiko_client_releasing_its_proxy_command(client)


def _is_beyond_select_range(fd: int) -> bool:
    try:
        select.select([fd], [], [], 0)
    except ValueError:
        return True
    return False


def _is_proxy_command_pipe_beyond_select_range(pyinfra_host: PyinfraHost) -> bool:
    """Whether the ProxyCommand a pyinfra host's client connected through has a pipe numbered too high for ``select()``.

    paramiko reads a ProxyCommand through ``select()``, so a connect through such a pipe
    can never succeed: the process has used up the descriptor numbers ``select()`` can
    watch. paramiko reports that as a banner read failure or as "No existing session",
    depending on which of its two threads notices first, so the pipe is checked instead
    of the error.
    """
    transport = _get_ssh_transport(pyinfra_host)
    if transport is None or not isinstance(transport.sock, ProxyCommand):
        return False
    proxy_stdout = transport.sock.process.stdout
    return proxy_stdout is not None and _is_beyond_select_range(proxy_stdout.fileno())


def _is_descriptor_limit_connect_error(error: ConnectError) -> bool:
    """Whether pyinfra raised ``error`` for an ``OSError`` saying this process is at its descriptor limit (``EMFILE``).

    That is what opening the connection's socket, or the pipes of its ProxyCommand,
    raises once the process holds as many descriptors as ``RLIMIT_NOFILE`` allows.
    """
    underlying = _underlying_connect_error(error)
    return isinstance(underlying, OSError) and underlying.errno == errno.EMFILE


def _connect_pyinfra_host_releasing_replaced_clients(pyinfra_host: PyinfraHost) -> None:
    """Connect a pyinfra host once, releasing the client of any connection it replaces and of a failed attempt.

    A connection dropped for a retry is not closed, and connecting replaces its client,
    so it is released first. Raises ``LocalFileDescriptorsExhaustedError`` when the
    attempt failed because this process has run out of file descriptors.
    """
    _close_pyinfra_host_paramiko_client(pyinfra_host)
    try:
        pyinfra_host.connect(raise_exceptions=True)
    except ConnectError as e:
        if _is_proxy_command_pipe_beyond_select_range(pyinfra_host) or _is_descriptor_limit_connect_error(e):
            raise LocalFileDescriptorsExhaustedError(
                f"Failed to connect to host: this process has run out of file descriptors ({e})"
            ) from e
        raise
    finally:
        if not pyinfra_host.connected:
            _close_pyinfra_host_paramiko_client(pyinfra_host)


class ActiveRemoteLock(FrozenModel):
    """The remote cooperative host lock currently held over SSH, tracked for reconnect safety.

    A remote lock is a ``flock(2)`` held by a remote shell over one SSH channel,
    so its ownership is bound to that channel's liveness. This records what is
    needed to detect and recover a loss across a reconnect: the paths, the
    acquisition counter value observed at the last (re)acquire, and the live lock
    channel (replaced by a successful re-acquire).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    lock_file_path: Path = Field(description="Path to the flock file on the remote host")
    generation_file_path: Path = Field(description="Path to the acquisition counter file beside the lock")
    token: int = Field(description="Acquisition counter value observed when this lock was last (re)acquired")
    # SkipValidation: paramiko's Channel is a live, non-pydantic object (and tests
    # supply a duck-typed fake), so we keep the static type but skip isinstance validation.
    channel: SkipValidation[Channel] = Field(description="The live SSH channel whose remote shell holds the flock")


class _StreamingOutputAccumulator(MutableModel):
    """Adapter that fits into ``ConcurrencyGroup.run_process_to_completion``'s
    ``on_output(line, is_stdout)`` shape, forwarding each clean line to a
    caller ``on_output(line, is_stdout)``.

    Also accumulates stdout / stderr text so the caller can build a final
    ``CommandResult``. Lines arrive with their trailing newline; we strip it
    before forwarding so callers see clean lines (matching the SSH path).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    on_output: Callable[[str, bool], None] = Field(description="Callback invoked with each clean line and its stream")
    stdout_lines: list[str] = Field(default_factory=list, description="Captured stdout lines")
    stderr_lines: list[str] = Field(default_factory=list, description="Captured stderr lines")

    def __call__(self, line: str, is_stdout: bool) -> None:
        stripped = line.rstrip("\n")
        self.on_output(stripped, is_stdout)
        if is_stdout:
            self.stdout_lines.append(stripped)
        else:
            self.stderr_lines.append(stripped)

    @property
    def stdout(self) -> str:
        return "\n".join(self.stdout_lines) + ("\n" if self.stdout_lines else "")

    @property
    def stderr(self) -> str:
        return "\n".join(self.stderr_lines) + ("\n" if self.stderr_lines else "")


class _SSHStderrState(MutableModel):
    """State for the daemon thread that streams stderr from a paramiko channel.

    The thread reads lines off ``stderr`` until EOF, calls ``on_output`` for
    each one (with ``is_stdout=False``), and accumulates the raw line list.
    Errors during reading are swallowed (logged at debug); the stdout reader on
    the main thread is the source of truth for command failure.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    stderr: Any = Field(repr=False, description="Paramiko channel stderr file-like object")
    on_output: Callable[[str, bool], None] = Field(description="Callback invoked with each clean line and its stream")
    lines: list[str] = Field(default_factory=list, description="Captured stderr lines")


def _drain_ssh_stderr_into(state: _SSHStderrState) -> None:
    """Daemon-thread target that reads ``state.stderr`` line-by-line into ``state.lines``."""
    try:
        for raw in iter(state.stderr.readline, ""):
            stripped = raw.rstrip("\n")
            state.lines.append(stripped)
            state.on_output(stripped, False)
    except (OSError, SSHException, EOFError) as exc:
        logger.debug("stderr reader stopped: {}", exc)


def _prepend_env_exports(command: str, env: Mapping[str, str] | None) -> str:
    """Prefix a remote command with ``export KEY=VAL &&`` for each env var.

    paramiko's ``exec_command(env=...)`` is unreliable across servers (sshd's
    ``AcceptEnv`` usually rejects it), so we set env vars inside the command
    instead. We use ``export KEY=VAL &&`` (mirroring pyinfra's non-streaming
    path) rather than a bare ``KEY=VAL command`` prefix: a variable-assignment
    prefix only applies to the single simple command it precedes, so it would
    NOT survive a compound ``command`` containing ``&&`` / ``||`` / ``|`` (e.g.
    ``install && depot build`` would lose the var before ``depot build``).
    ``export`` sets it in the shell environment for the whole command.
    """
    if not env:
        return command
    exports = " ".join(f"export {shlex.quote(f'{k}={v}')} &&" for k, v in env.items())
    return f"{exports} {command}"


# A ``write_file`` mode: three or four octal digits, the only shape ``chmod`` gets
# handed. ``int(mode, 8)`` alone would also accept a sign, whitespace, underscores
# and any length, and a negative or oversized value is not refused downstream but
# applied: ``Path.chmod(-1)`` leaves a file at ``07777``.
_FILE_MODE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-7]{3,4}")


def _parse_file_mode(mode: str | None) -> int | None:
    """Parse a ``write_file`` mode (an octal string such as ``"0755"``) into the number ``chmod`` gets."""
    if mode is None:
        return None
    if _FILE_MODE_PATTERN.fullmatch(mode) is None:
        raise MngrError(f"File mode must be an octal string such as '0755', not {mode!r}")
    return int(mode, 8)


def _write_bytes_with_mode(write_path: Path, content: bytes, mode: int | None) -> None:
    """Write ``content`` to ``write_path``, which has ``mode``, when one is named, before it holds any of it."""
    if mode is None:
        write_path.write_bytes(content)
        return
    write_bytes_with_mode(write_path, content, mode)


def _build_exec_write_command(
    write_path: str, mode: int | None, rename_onto: str | None, *, is_durable: bool = False
) -> str:
    """Build the one shell command that lands a file from stdin, with its mode and final name.

    Everything a remote write needs is chained into a single command so that the
    whole write is one exec channel: the parent directory, the bytes (read from the
    channel's stdin), the mode on the staged file, and the rename onto the
    destination. ``mkdir -p`` is a no-op when the directory exists, so folding it
    in costs nothing.

    ``mv`` onto an existing directory would move the staged file *into* it and
    report success, where ``rename(2)`` fails; GNU ``mv -T`` refuses that but BSD
    ``mv`` has no such flag, so the destination is checked first.

    An exec request is run by the remote user's login shell, which need not be a
    POSIX one (fish has no ``{ }`` grouping; csh reads ``>&2`` as a file name), so
    the chain is handed to ``sh -c`` explicitly, as pyinfra does for every command
    ``execute_idempotent_command`` runs.

    ``is_durable`` syncs the staged file before the rename and its directory after,
    as the local write does. ``sync FILE`` fsyncs just that file under GNU coreutils
    (8.24 and later) and BusyBox; a ``sync`` that takes no operands (BSD) or rejects
    one syncs every filesystem instead.
    """
    staged = shlex.quote(write_path)
    directory = shlex.quote(str(Path(write_path).parent))
    # A file that names a mode may hold a secret, so it is created readable by its owner alone: under the
    # login shell's umask it would be readable by every user of the host until the chmod below.
    land_bytes = f"cat > {staged}" if mode is None else f"(umask 077 && cat > {staged})"
    parts = [
        f"mkdir -p {directory}",
        land_bytes,
    ]
    if mode is not None:
        parts.append(f"chmod {mode:04o} {staged}")
    if is_durable:
        parts.append(f"{{ sync {staged} || sync; }}")
    if rename_onto is not None:
        destination = shlex.quote(rename_onto)
        failure_message = shlex.quote(f"{rename_onto}: Is a directory")
        parts.append(f"{{ [ ! -d {destination} ] || {{ echo {failure_message} >&2; rm -f {staged}; exit 1; }}; }}")
        parts.append(f"mv -f {staged} {destination}")
    if is_durable:
        parts.append(f"{{ sync {directory} || sync; }}")
    return f"sh -c {shlex.quote(' && '.join(parts))}"


def _send_exec_request_without_waiting(channel: Channel, command: str) -> None:
    """Send an ``exec`` request on an open session channel and do not wait for the reply.

    ``Channel.exec_command`` asks for a reply and blocks on it, which is a full
    round trip before a single byte of stdin can go out. With ``want_reply`` off
    the request, the stdin bytes and the EOF all leave in one flight, and the
    exit status that comes back is the only wait. A command that cannot run
    reports that through its exit status (paramiko reports ``-1`` when the
    channel closes without one); a server that refuses the request outright
    sends nothing back, so that case is bounded only by the channel's silence
    timeout.

    ``_send_user_message`` is private to paramiko, which is why the dependency
    is pinned to an exact version (see ``outer_host_test.py``).
    """
    message = Message()
    message.add_byte(cMSG_CHANNEL_REQUEST)
    message.add_int(channel.remote_chanid)
    message.add_string("exec")
    message.add_boolean(False)
    message.add_string(command)
    transport = channel.transport
    if transport is None:
        raise HostConnectionError("Session channel has no transport to send the exec request on")
    transport._send_user_message(message)  # ty: ignore[missing-attribute]


def _send_stdin_until_sent_or_exited(channel: Channel, content: bytes) -> int:
    """Feed ``content`` to the channel's stdin in bounded chunks; return how many bytes went out.

    A command that exits before it has read all of its input (``mkdir -p``
    refused, the disk full under ``cat``) closes the channel, and paramiko reports
    that from the next send as an ``OSError`` even though the transport is fine and
    the command's exit status and stderr are already waiting on the channel. That
    is the command's verdict, so the send stops and leaves them to be read. A
    channel that closed without a status (``-1``) is a transport that died, and
    that error propagates for the connection-error handling.
    """
    sent = 0
    for offset in range(0, len(content), EXEC_WRITE_STDIN_CHUNK_BYTES):
        chunk = content[offset : offset + EXEC_WRITE_STDIN_CHUNK_BYTES]
        try:
            channel.sendall(chunk)
        except OSError as e:
            if channel.exit_status_ready() and channel.recv_exit_status() != -1:
                logger.debug("Remote write command exited after {} of {} stdin bytes: {}", sent, len(content), e)
                return sent
            raise
        sent += len(chunk)
    return sent


class OuterHost(OuterHostInterface):
    """A minimal, agent-less host backed by a pyinfra connector.

    Implements only the safe primitives of OuterHostInterface. Construction
    is a pure function of (connector, mngr_ctx, id) — no provider, no host_dir,
    no agents.
    """

    mngr_ctx: MngrContext = Field(frozen=True, repr=False, description="The mngr context")

    # Set to True by disconnect() to suppress paramiko cleanup in __del__.
    _explicitly_disconnected: bool = PrivateAttr(default=False)

    # The remote cooperative lock currently held over SSH, or None when no lock is
    # held. OuterHost never locks (it has no host_dir); only the Host subclass sets
    # this via _hold_remote_host_lock. The reconnect chokepoint and the retry
    # primitives read it to keep a held lock correct across dropped connections.
    _active_lock: ActiveRemoteLock | None = PrivateAttr(default=None)

    # Re-entrancy guard: set while _reacquire_and_verify_lock is re-establishing the
    # lock, so the reconnect/channel-death checks it triggers do not recurse into it.
    _is_reacquiring_lock: bool = PrivateAttr(default=False)

    # One SFTP channel kept open for the reads a follow repeats (tail reads, source scans) and reused
    # across them, with the transport it was opened on. A follow tails each source once a second, and
    # every new channel makes sshd start an sftp-server process on the host, which under gVisor is most
    # of an idle workspace's SSH cost.
    _kept_sftp_client: SFTPClient | None = PrivateAttr(default=None)
    _kept_sftp_transport: Transport | None = PrivateAttr(default=None)
    _kept_sftp_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    @property
    def is_local(self) -> bool:
        """Check if this host uses the local connector."""
        return self.connector.connector_cls_name == LOCAL_CONNECTOR_NAME

    def get_name(self) -> str:
        """Return the connector's display name (typically the SSH hostname or IP).

        See ``OuterHostInterface.get_name`` for why this returns ``str``
        rather than ``HostName`` -- IPv4 addresses and DNS-style names
        like ``vps-x.vps.ovh.us`` contain dots and are rejected by
        ``HostName``'s validator.
        """
        return self.get_connector_host_name()

    def get_connector_host_name(self) -> str:
        """Return the literal hostname/address used by the pyinfra connector."""
        name = self.connector.name
        if name.startswith("@"):
            name = name[1:]
        return name

    @contextmanager
    def _notify_on_connection_error(self) -> Generator[None, None, None]:
        """Default: no provider to notify. Overridden by Host subclass."""
        yield

    @contextmanager
    def _translate_ssh_errors(
        self, *, failed: str, closed: str, timed_out: str | None = None
    ) -> Generator[None, None, None]:
        """Map post-retry pyinfra/paramiko SSH failures to a structured HostConnectionError.

        Centralizes the except-chain that was otherwise duplicated across every
        remote SSH operation (run command, get/put file, streaming exec, list
        directory). The branch order matters: ``timed_out``, when provided,
        wraps a post-retry ``TimeoutError`` and MUST be caught before the
        ``OSError`` branch because ``TimeoutError`` is an ``OSError`` subclass.
        An ``OSError`` naming a dead connection (see
        :func:`is_dead_ssh_connection_error`) means the channel died
        mid-operation; any other ``OSError`` propagates unchanged. Pass
        ``timed_out=None`` to let a raw ``TimeoutError`` propagate, for callers
        that classify a timeout themselves instead of as a connection error.
        """
        try:
            yield
        except TimeoutError as e:
            if timed_out is None:
                raise
            raise HostConnectionError(timed_out) from e
        except OSError as e:
            if is_dead_ssh_connection_error(e):
                raise HostConnectionError(closed) from e
            raise
        except (EOFError, SSHException, SFTPError) as e:
            raise HostConnectionError(failed) from e

    def _ensure_connected(self) -> None:
        """Ensure the pyinfra host is connected, re-verifying a held cooperative lock across reconnects."""
        if self.connector.host.connected:
            return
        try:
            _connect_pyinfra_host_retrying_transient_handshake_failures(
                pyinfra_host=self.connector.host,
                deadline_seconds=SSH_CONNECT_HANDSHAKE_RETRY_DEADLINE_SECONDS,
                backoff_seconds=SSH_CONNECT_HANDSHAKE_RETRY_BACKOFF_SECONDS,
                shutdown_event=self.mngr_ctx.concurrency_group.shutdown_event,
            )
        except ConnectError as e:
            if isinstance(_underlying_connect_error(e), BadHostKeyException):
                raise HostKeyMismatchError(f"Failed to connect to host: {e}") from e
            message = str(e).lower()
            # Missing/unverifiable host keys are a trust failure: we have no basis to
            # authenticate the remote sshd, so this is an authentication problem rather
            # than a generic connectivity one.
            if "authentication error" in message or "no host key for" in message:
                raise HostAuthenticationError(f"Authentication failed when connecting to host: {e}") from e
            else:
                raise HostConnectionError(f"Failed to connect to host: {e}") from e
        except ValueError as e:
            # paramiko's per-connection certificate probe raises a bare ``ValueError``
            # (e.g. "Not enough fields for public blob") when it parses a malformed
            # ``.pub`` sitting next to the private key. Surface it as a structured
            # connection error so callers that catch ``MngrError`` (e.g. best-effort
            # host discovery) treat it as a per-host connection failure rather than
            # letting it abort the whole operation.
            raise HostConnectionError(f"Failed to connect to host: {e}") from e
        # Keepalives on every fresh transport: without them, a connection whose
        # path dies silently leaves any blocked reader (a command's output read,
        # the lock channel's recv) waiting forever. See the constant's comment
        # for what they do and do not detect.
        transport = _get_ssh_transport(self.connector.host)
        if transport is not None:
            transport.set_keepalive(SSH_KEEPALIVE_INTERVAL_SECONDS)
        # Keepalives cannot detect a peer that vanished during a suspension.
        self.mngr_ctx.suspension_watchdog.register(transport)
        # We just (re)built the connection. If a cooperative lock was held, the dropped
        # connection orphaned its lock channel and released the flock, so re-acquire and
        # verify that no other actor acquired in the gap before any operation proceeds.
        if self._active_lock is not None and not self._is_reacquiring_lock:
            self._reacquire_and_verify_lock()

    def _reacquire_and_verify_lock(self) -> None:
        """Re-acquire a held cooperative lock over a rebuilt connection and verify no actor intervened.

        OuterHost holds no cooperative lock (``_active_lock`` stays None), so this
        base implementation is a no-op that is never reached; the Host subclass
        overrides it. It is declared here so the reconnect chokepoint in
        ``_ensure_connected`` can route through it uniformly.
        """

    def _reverify_lock_if_channel_died(self) -> None:
        """Re-acquire a held cooperative lock if its channel died while the transport stayed up.

        OuterHost holds no cooperative lock, so this is a no-op; the Host subclass
        overrides it. Called at operation boundaries in the retry primitives to catch
        an independent lock-channel death that no reconnect would otherwise surface.
        """

    def _disconnect_for_retry(self) -> None:
        """Disconnect so the next retry rebuilds the connection, preserving a live lock transport.

        While a cooperative lock is held, a still-active transport must not be torn
        down: the lock channel lives on it, so disconnecting would needlessly release
        a lock we validly hold and open an avoidable window for another actor. Only a
        confirmed-dead transport is disconnected (its reconnect then routes through
        re-acquire-and-verify). When no lock is held, this is an unconditional
        disconnect, preserving the prior behavior.
        """
        if self._active_lock is not None:
            transport = _get_ssh_transport(self.connector.host)
            if transport is not None and transport.is_active():
                logger.debug("Preserving live SSH transport while holding host lock; retrying on same transport")
                return
        self.connector.host.disconnect()

    @contextmanager
    def _disconnect_on_transient_ssh_error(self, operation: str) -> Generator[None, None, None]:
        """Decide, when one attempt of a retried SSH ``operation`` fails, whether its retry needs a fresh connection.

        A refused channel open or a channel the server closed leaves the transport
        usable, so the retry reuses it. A timeout, an EOF, an SFTP stream that lost its
        framing (the tell of a read that timed out mid-packet, whose timeout paramiko's
        file close then masks), any other SSH error, or a socket that is already dead
        means the connection only looks open, so it is torn down first
        (``_disconnect_for_retry`` spares a live transport that holds the cooperative
        lock) and the retry rebuilds it. The error is re-raised either way for
        ``retry_on_transient_ssh_error`` to act on. ``TimeoutError`` is an ``OSError``,
        so it has to be matched before the ``OSError`` branch.
        """
        try:
            yield
        except ChannelException as e:
            logger.debug("Channel open refused while {}: {}, retrying without disconnect", operation, e)
            raise
        except SSHException as e:
            if "Channel closed" in str(e):
                logger.debug("Channel closed while {}: {}, retrying without disconnect", operation, e)
            else:
                logger.debug("SSH error while {}: {}, disconnecting for retry", operation, e)
                self._disconnect_for_retry()
            raise
        except (EOFError, SFTPError) as e:
            logger.debug("SSH error while {}: {}, disconnecting for retry", operation, e)
            self._disconnect_for_retry()
            raise
        except TimeoutError as e:
            logger.debug("SSH operation timed out while {}: {}, disconnecting for retry", operation, e)
            self._disconnect_for_retry()
            raise
        except OSError as e:
            if is_dead_ssh_connection_error(e):
                logger.debug("SSH connection died while {} ({}), disconnecting for retry", operation, e)
                self._disconnect_for_retry()
            raise

    def _close_paramiko_client(self) -> None:
        """Close the paramiko SSH client if one exists, without blocking on its transport's thread or ProxyCommand child.

        Never blocking makes it safe to call from a finalizer. Safe to call on local
        connectors (no paramiko client) and on already-closed clients.
        """
        client = _get_paramiko_client(self.connector.host)
        if client is not None:
            _close_paramiko_client_logging_errors(client)

    def connect(self) -> None:
        """Connect the pyinfra host if it is not connected already."""
        self._ensure_connected()

    def disconnect(self) -> None:
        """Close the SSH client, releasing its ProxyCommand's pipes and child, then disconnect the pyinfra host if connected.

        Can block for several seconds while the transport's thread and the ProxyCommand child exit.
        """
        # Without the lock: a reader blocked on a dead connection holds it, and closing the channel is what
        # unblocks that reader.
        self._close_kept_sftp_client()
        _close_pyinfra_host_paramiko_client(self.connector.host)
        if self.connector.host.connected:
            self.connector.host.disconnect()
            logger.trace("Disconnected pyinfra host {}", self.id)
        self._explicitly_disconnected = True

    def __del__(self) -> None:
        """Best-effort cleanup of the paramiko SSH client on garbage collection."""
        if self._explicitly_disconnected:
            return
        try:
            self._close_paramiko_client()
        except (OSError, SSHException, AttributeError, TypeError):
            logger.debug("Failed to close paramiko client during OuterHost.__del__ for {}", self.id)

    def _run_shell_command(
        self,
        command: StringCommand,
        *,
        _timeout: int | None = None,
        _success_exit_codes: tuple[int, ...] | None = None,
        _env: dict[str, str] | None = None,
        _chdir: str | None = None,
        _shell_executable: str = "sh",
    ) -> tuple[bool, CommandOutput]:
        """Execute a shell command on the host."""
        if self.is_local:
            return self._run_shell_command_local(
                command,
                _timeout=_timeout,
                _success_exit_codes=_success_exit_codes,
                _env=_env,
                _chdir=_chdir,
                _shell_executable=_shell_executable,
            )
        pyinfra_kwargs: dict[str, Any] = {
            "_timeout": _timeout,
            "_success_exit_codes": _success_exit_codes,
            "_env": _env,
            "_chdir": _chdir,
            "_shell_executable": _shell_executable,
        }
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH command timed out reading output",
                closed="Connection was closed while running command",
                failed="Could not execute command due to connection error",
            ),
        ):
            return self._run_shell_command_with_transient_retry(command, pyinfra_kwargs)

    @retry_on_transient_ssh_error
    def _run_shell_command_with_transient_retry(
        self,
        command: StringCommand,
        pyinfra_kwargs: dict[str, Any],
    ) -> tuple[bool, CommandOutput]:
        """Inner retry loop for _run_shell_command."""
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        transport_before = _get_ssh_transport(self.connector.host)
        with self._disconnect_on_transient_ssh_error("running command"):
            result = self.connector.host.run_shell_command(command, **pyinfra_kwargs)

        success, _output = result
        if not success and transport_before is not None and not transport_before.is_active():
            logger.debug("Command failed and SSH transport is dead, disconnecting for retry")
            self._disconnect_for_retry()
            raise SSHException(
                "Command returned failure with dead SSH transport "
                "(likely channel closed during execution by concurrent disconnect)"
            )

        return result

    def _run_shell_command_local(
        self,
        command: StringCommand,
        *,
        _timeout: int | None,
        _success_exit_codes: tuple[int, ...] | None,
        _env: dict[str, str] | None,
        _chdir: str | None,
        _shell_executable: str,
        _raise_on_timeout: bool = False,
    ) -> tuple[bool, CommandOutput]:
        """Run a shell command on the local machine without going through pyinfra.

        When ``_raise_on_timeout`` is set, a timeout raises ``ProcessTimeoutError``
        instead of being reported as an ordinary failed result. This mirrors the
        remote SSH layer, which always surfaces a timeout as ``socket.timeout``,
        so opt-in callers can treat a timeout as a hard failure uniformly across
        backends. Left off by default because most callers want a timeout to look
        like any other failed command (``success=False``).

        A command that cannot be started at all raises ``CommandStartError`` rather
        than reporting a failed result, so "never ran" is not mistaken for "ran and failed".
        """
        full_env: dict[str, str] | None = None
        if _env is not None:
            full_env = {**os.environ, **_env}
        cwd_path = Path(_chdir) if _chdir is not None else None
        with _raise_local_spawn_failure_as_command_start_error(command.get_raw_value()):
            finished = self.mngr_ctx.concurrency_group.run_process_to_completion(
                [_shell_executable, "-c", command.get_raw_value()],
                timeout=float(_timeout) if _timeout is not None else None,
                is_checked_after=False,
                cwd=cwd_path,
                env=full_env,
                name=withheld_command_label(command.get_raw_value()),
            )
        if _raise_on_timeout and finished.is_timed_out:
            # check() inspects is_timed_out before the return code, so this raises
            # ProcessTimeoutError (not a plain ProcessError) for the timeout case.
            finished.check()
        return self._command_output_from_finished(finished, _success_exit_codes)

    @staticmethod
    def _command_output_from_finished(
        finished: FinishedProcess,
        _success_exit_codes: tuple[int, ...] | None,
    ) -> tuple[bool, CommandOutput]:
        """Convert a FinishedProcess into the (success, CommandOutput) pair pyinfra callers expect."""
        success_codes: tuple[int, ...] = _success_exit_codes if _success_exit_codes else (0,)
        success = finished.returncode in success_codes
        lines: list[OutputLine] = []
        for buffer_name, raw in (("stdout", finished.stdout), ("stderr", finished.stderr)):
            if not raw:
                continue
            text = raw[:-1] if raw.endswith("\n") else raw
            for line in text.split("\n"):
                lines.append(OutputLine(buffer_name=buffer_name, line=line))
        return success, CommandOutput(lines)

    def _get_paramiko_transport(self) -> Transport:
        """Get the paramiko Transport from the SSH connector."""
        try:
            client = self.connector.host.connector.client  # ty: ignore[missing-attribute]
            transport = client.get_transport()
        except AttributeError as e:
            raise HostConnectionError(f"Host does not support SSH file transfer: {e}") from e
        if transport is None:
            raise HostConnectionError("No active SSH transport")
        return transport

    def _create_sftp_client(self, transport: Transport) -> SFTPClient | None:
        """Create an SFTPClient from a paramiko Transport.

        Mirrors ``SFTPClient.from_transport`` but opens the channel with an
        explicit timeout (``from_transport`` passes none, so a wedged sshd
        hangs the open forever) and gives the channel a default silence
        timeout; callers with their own read budget override it via
        ``settimeout`` (see ``_open_sftp_channel``).
        """
        channel = transport.open_session(timeout=SSH_CHANNEL_OPEN_TIMEOUT_SECONDS)
        if channel is None:
            return None
        # Close the channel if any setup step after the open fails (the
        # subsystem request or SFTP version negotiation), so a failed setup
        # never leaks a channel onto the shared transport. Mirrors the
        # host-lock channel handling in ``Host._open_lock_channel``.
        is_sftp_ready = False
        try:
            channel.settimeout(SSH_CHANNEL_SILENCE_TIMEOUT_SECONDS)
            channel.invoke_subsystem("sftp")
            sftp_client = SFTPClient(channel)
            is_sftp_ready = True
        finally:
            if not is_sftp_ready:
                channel.close()
        return sftp_client

    def _get_file(
        self,
        remote_filename: str,
        filename_or_io: str | IO[bytes],
        remote_temp_filename: str | None = None,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Read a file from the host. Raises FileNotFoundError if not found.

        When ``timeout_seconds`` is set, the remote SFTP read is bounded by that
        wall-clock: a stalled transfer raises ``socket.timeout`` on the SFTP
        channel, which (after transient retries) surfaces as a
        ``HostConnectionError``, so a wedged host cannot hang the read forever.
        ``None`` falls back to the channel's default per-read silence bound
        (``SSH_CHANNEL_SILENCE_TIMEOUT_SECONDS``).
        """
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH read timed out while reading file",
                closed="Connection was closed while reading file",
                failed="Could not read file due to connection error",
            ),
        ):
            return self._get_file_with_transient_retry(
                remote_filename, filename_or_io, remote_temp_filename, timeout_seconds
            )

    @retry_on_transient_ssh_error
    def _get_file_with_transient_retry(
        self,
        remote_filename: str,
        filename_or_io: str | IO[bytes],
        remote_temp_filename: str | None = None,
        timeout_seconds: float | None = None,
    ) -> bool:
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        if not isinstance(filename_or_io, str):
            filename_or_io.seek(0)
            filename_or_io.truncate(0)
        with self._disconnect_on_transient_ssh_error(f"reading {remote_filename}"):
            try:
                if not self.is_local:
                    return self._get_file_via_paramiko(remote_filename, filename_or_io, timeout_seconds)
                return self.connector.host.get_file(
                    remote_filename,
                    filename_or_io,
                    remote_temp_filename=remote_temp_filename,
                )
            except OSError as e:
                error_msg = str(e)
                if "No such file or directory" in error_msg or "cannot stat" in error_msg:
                    raise FileNotFoundError(f"File not found: {remote_filename}") from e
                raise

    def _get_file_via_paramiko(
        self,
        remote_filename: str,
        filename_or_io: str | IO[bytes],
        timeout_seconds: float | None = None,
    ) -> bool:
        """Download a file using a dedicated paramiko SFTP channel.

        Creates a fresh SFTPClient from the shared SSH transport for each call.
        This is thread-safe because paramiko transports can multiplex channels.

        When ``timeout_seconds`` is set, the SFTP channel is given that socket
        timeout (overriding the default silence bound applied by
        ``_create_sftp_client``) so a stalled transfer raises ``socket.timeout``
        (a ``TimeoutError``) within the caller's own budget.
        """
        with self._open_sftp_channel(timeout_seconds) as sftp:
            try:
                if isinstance(filename_or_io, str):
                    sftp.get(remote_filename, filename_or_io)
                else:
                    sftp.getfo(remote_filename, filename_or_io)
                return True
            except IOError as e:
                if _is_missing_file_sftp_error(e):
                    raise FileNotFoundError(f"File not found: {remote_filename}") from e
                # Reading a directory fails here with a server-specific message, so
                # classify it by asking the server; this keeps a remote read's error
                # the same OSError subclass a local read of a directory raises. Only
                # a failure the server actually answered is worth asking about: a
                # timed-out or dead connection cannot answer, and must not be made
                # slower by the attempt.
                is_answered_by_server = not isinstance(e, TimeoutError) and not is_dead_ssh_connection_error(e)
                if is_answered_by_server and _is_remote_directory(sftp, remote_filename):
                    raise IsADirectoryError(f"Is a directory: {remote_filename}") from e
                raise

    @contextmanager
    def _open_sftp_channel(self, timeout_seconds: float | None) -> Generator[SFTPClient, None, None]:
        """Open a dedicated SFTP channel on the shared transport, closing it on exit.

        When ``timeout_seconds`` is set, it replaces the channel's default silence
        bound, so a stalled transfer raises ``socket.timeout`` within the caller's budget.
        """
        transport = self._get_paramiko_transport()
        sftp = self._create_sftp_client(transport)
        if sftp is None:
            raise HostConnectionError("Failed to create SFTP channel from transport")
        if timeout_seconds is not None:
            channel = sftp.get_channel()
            if channel is not None:
                channel.settimeout(timeout_seconds)
        try:
            yield sftp
        finally:
            sftp.close()

    @contextmanager
    def _kept_sftp_channel(self, timeout_seconds: float | None) -> Generator[SFTPClient, None, None]:
        """The host's kept-open SFTP channel for repeated small reads, held by one reader at a time.

        A new channel replaces it when there is none, when the transport changed (a reconnect), or
        when the channel has closed. A connection or protocol error other than a missing file
        closes it, since a read that failed part way may leave the channel's framing out of step. ``timeout_seconds``
        bounds this use's silence, as in ``_open_sftp_channel``.
        """
        with self._kept_sftp_lock:
            transport = self._get_paramiko_transport()
            sftp = self._kept_sftp_client
            channel = sftp.get_channel() if sftp is not None else None
            if sftp is None or channel is None or channel.closed or self._kept_sftp_transport is not transport:
                self._close_kept_sftp_client()
                sftp = self._create_sftp_client(transport)
                if sftp is None:
                    raise HostConnectionError("Failed to create SFTP channel from transport")
                self._kept_sftp_client = sftp
                self._kept_sftp_transport = transport
                channel = sftp.get_channel()
            if channel is not None:
                channel.settimeout(
                    timeout_seconds if timeout_seconds is not None else SSH_CHANNEL_SILENCE_TIMEOUT_SECONDS
                )
            try:
                yield sftp
            except FileNotFoundError:
                raise
            except (OSError, SSHException, SFTPError, EOFError):
                self._close_kept_sftp_client()
                raise

    def _close_kept_sftp_client(self) -> None:
        """Close and forget the kept-open SFTP channel, if any."""
        sftp = self._kept_sftp_client
        self._kept_sftp_client = None
        self._kept_sftp_transport = None
        if sftp is None:
            return
        try:
            sftp.close()
        except (OSError, SSHException, EOFError) as e:
            logger.debug("Closing the kept SFTP channel for {} failed: {}", self.id, e)

    def _put_file(
        self,
        filename_or_io: str | IO[bytes],
        remote_filename: str,
        remote_temp_filename: str | None = None,
    ) -> bool:
        """Write a file to the host."""
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH write timed out while writing file",
                closed="Connection was closed while writing file",
                failed="Could not write file due to connection error",
            ),
        ):
            return self._put_file_with_transient_retry(filename_or_io, remote_filename, remote_temp_filename)

    @retry_on_transient_ssh_error
    def _put_file_with_transient_retry(
        self,
        filename_or_io: str | IO[bytes],
        remote_filename: str,
        remote_temp_filename: str | None = None,
    ) -> bool:
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        if not isinstance(filename_or_io, str):
            filename_or_io.seek(0)
        with self._disconnect_on_transient_ssh_error(f"writing {remote_filename}"):
            if not self.is_local:
                return self._put_file_via_paramiko(filename_or_io, remote_filename)
            return self.connector.host.put_file(
                filename_or_io,
                remote_filename,
                remote_temp_filename=remote_temp_filename,
            )

    def _put_file_via_paramiko(
        self,
        filename_or_io: str | IO[bytes],
        remote_filename: str,
    ) -> bool:
        """Upload a file using a dedicated paramiko SFTP channel.

        Creates a fresh SFTPClient from the shared SSH transport for each call.
        This is thread-safe because paramiko transports can multiplex channels.
        """
        transport = self._get_paramiko_transport()
        sftp = self._create_sftp_client(transport)
        if sftp is None:
            raise HostConnectionError("Failed to create SFTP channel from transport")
        try:
            if isinstance(filename_or_io, str):
                sftp.put(filename_or_io, remote_filename)
            else:
                sftp.putfo(filename_or_io, remote_filename)
            return True
        finally:
            sftp.close()

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        """Execute a command and return the result."""
        logger.trace("Executing command on outer host {}: {}", self.id, loggable_command(command))
        if user is not None:
            raise NotImplementedError("OuterHost does not support su user; pass an SSH user via the connector instead")
        success, output = self._run_shell_command(
            StringCommand(command),
            _chdir=str(cwd) if cwd else None,
            _env=dict(env) if env else None,
            _timeout=int(timeout_seconds) if timeout_seconds else None,
        )
        return CommandResult(stdout=output.stdout, stderr=output.stderr, success=success)

    def execute_stateful_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        on_output: Callable[[str, bool], None] | None = None,
    ) -> CommandResult:
        """Execute a stateful command (currently delegates to execute_idempotent_command).

        When ``on_output`` is provided, the command's output is streamed to it
        line-by-line as it arrives (via the same paramiko read loop as
        ``execute_streaming_command``) rather than being captured and returned
        only at the end; the full ``CommandResult`` is still returned. Like that
        path it may retry on a transient SSH error, so a caller passing
        ``on_output`` should tolerate the (rare) duplicate line on retry --
        matching the retry the non-streaming idempotent delegate already does.

        The command runs inside a ``host.exec`` tracer span; an outer host belongs
        to no provider, so the span names the host alone.
        """
        with get_profiler().span("host.exec", host_id=str(self.id)) as span:
            if on_output is not None:
                if user is not None:
                    raise NotImplementedError(
                        "OuterHost does not support su user; pass an SSH user via the connector instead"
                    )
                result = self._run_streaming_command(command, on_output, env, timeout_seconds, cwd)
            else:
                result = self.execute_idempotent_command(
                    command, user=user, cwd=cwd, env=env, timeout_seconds=timeout_seconds
                )
            span.add_args(is_success=result.success)
            return result

    def execute_streaming_command(
        self,
        command: str,
        on_line: Callable[[str], None],
        *,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        """Execute a command, streaming each output line to ``on_line`` as it arrives.

        For local outers, runs through ``ConcurrencyGroup.run_process_to_completion``'s
        ``on_output`` callback (already line-streamed). For SSH outers, bypasses
        pyinfra (which buffers) and uses paramiko's ``exec_command`` directly:
        stdout is read line-by-line in this thread, and a daemon thread reads
        stderr in parallel.

        The command is treated as **idempotent**: transient SSH errors (socket
        closed, channel closed, EOF) trigger a retry with backoff. When a retry
        fires, ``on_line`` is re-called with the new attempt's output -- callers
        should expect duplicate lines on retry. Use this only for commands like
        ``docker build`` where re-running from scratch is safe.
        """
        # This line-merged public form drops the stdout/stderr distinction the
        # shared core threads through; adapt it to the 2-arg callback.
        return self._run_streaming_command(
            command,
            lambda line, _is_stdout: on_line(line),
            env,
            timeout_seconds,
            cwd=None,
        )

    def _run_streaming_command(
        self,
        command: str,
        on_output: Callable[[str, bool], None],
        env: Mapping[str, str] | None,
        timeout_seconds: float | None,
        cwd: Path | None,
    ) -> CommandResult:
        """Shared streaming-exec core behind ``execute_streaming_command`` and the
        streaming ``execute_stateful_command`` path.

        Calls ``on_output(line, is_stdout)`` per line as output arrives and
        returns the full ``CommandResult``. Treated as idempotent (transient SSH
        errors retry, so callers may see duplicate lines on retry).
        """
        if self.is_local:
            return self._execute_streaming_local(command, on_output, env, timeout_seconds, cwd)
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH streaming command timed out reading output",
                closed="Connection was closed during streaming command",
                failed="Could not execute streaming command due to connection error",
            ),
        ):
            return self._execute_streaming_ssh_with_retry(command, on_output, env, timeout_seconds, cwd)

    def _execute_streaming_local(
        self,
        command: str,
        on_output: Callable[[str, bool], None],
        env: Mapping[str, str] | None,
        timeout_seconds: float | None,
        cwd: Path | None,
    ) -> CommandResult:
        """Local-process streaming via the concurrency group's on_output callback."""
        full_env: dict[str, str] | None = None
        if env is not None:
            full_env = {**os.environ, **env}
        accumulator = _StreamingOutputAccumulator(on_output=on_output)
        with _raise_local_spawn_failure_as_command_start_error(command):
            finished = self.mngr_ctx.concurrency_group.run_process_to_completion(
                ["sh", "-c", command],
                timeout=timeout_seconds,
                is_checked_after=False,
                cwd=cwd,
                env=full_env,
                on_output=accumulator,
                name=withheld_command_label(command),
            )
        return CommandResult(
            stdout=accumulator.stdout,
            stderr=accumulator.stderr,
            success=(finished.returncode == 0),
            exit_code=finished.returncode,
        )

    @retry_on_transient_ssh_error
    def _execute_streaming_ssh_with_retry(
        self,
        command: str,
        on_output: Callable[[str, bool], None],
        env: Mapping[str, str] | None,
        timeout_seconds: float | None,
        cwd: Path | None,
    ) -> CommandResult:
        """SSH-channel streaming via paramiko's exec_command (bypasses pyinfra's buffering).

        Wrapped with the standard transient-SSH-error retry decorator. On retry,
        ``on_output`` is called again with the new attempt's output.
        """
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        client = self.connector.host.connector.client  # ty: ignore[missing-attribute]
        if client is None:
            raise HostConnectionError("No SSH client available for streaming")

        # Set env vars via an ``export ... &&`` prefix so they survive compound
        # commands (paramiko's exec_command env= is unreliable across servers),
        # then run inside ``cwd`` when one was requested.
        full_command = _prepend_env_exports(command, env)
        if cwd is not None:
            full_command = f"cd {shlex.quote(str(cwd))} && {full_command}"

        try:
            stdin, stdout, stderr = client.exec_command(
                full_command,
                timeout=timeout_seconds,
                get_pty=False,
            )
        except (ChannelException, SSHException, EOFError, OSError) as e:
            logger.debug("SSH error opening streaming channel: {}, disconnecting for retry", e)
            self._disconnect_for_retry()
            raise

        stdin.close()

        stdout_lines: list[str] = []
        stderr_state = _SSHStderrState(stderr=stderr, on_output=on_output)
        stderr_thread = threading.Thread(target=_drain_ssh_stderr_into, args=(stderr_state,), daemon=True)
        stderr_thread.start()

        try:
            for raw in iter(stdout.readline, ""):
                stripped = raw.rstrip("\n")
                stdout_lines.append(stripped)
                on_output(stripped, True)
        except (OSError, SSHException, EOFError) as e:
            logger.debug("stdout reader stopped on error: {}, disconnecting for retry", e)
            self._disconnect_for_retry()
            raise

        # Drain stderr thread; paramiko's stream typically EOFs around the same
        # time as stdout, so the join should be fast.
        stderr_thread.join(timeout=10.0)

        try:
            exit_code = stdout.channel.recv_exit_status()
        except (OSError, SSHException) as e:
            logger.debug("recv_exit_status failed: {}, disconnecting for retry", e)
            self._disconnect_for_retry()
            raise

        return CommandResult(
            stdout="\n".join(stdout_lines) + ("\n" if stdout_lines else ""),
            stderr="\n".join(stderr_state.lines) + ("\n" if stderr_state.lines else ""),
            success=(exit_code == 0),
            exit_code=exit_code,
        )

    def read_file(self, path: Path) -> bytes:
        """Read a file and return its contents as bytes."""
        if self.is_local:
            return path.read_bytes()
        else:
            output = io.BytesIO()
            # Clamp the remote read to any active per-host read budget so a wedged transfer
            # self-terminates within it (surfacing as HostConnectionError) rather than hanging.
            self._get_file(str(path), output, timeout_seconds=remaining_read_timeout(None))
            return output.getvalue()

    def read_file_tail_from_offset(
        self, path: Path, start_byte: int, max_byte_count: int | None = None
    ) -> FileTailRead:
        """Read a file's bytes from ``start_byte`` to EOF (at most ``max_byte_count``), plus the size seen by the same call.

        Raises FileNotFoundError if the file does not exist. Remote hosts serve
        this with a stat and a ranged read on one kept-open SFTP channel instead
        of transferring the whole file.
        """
        if self.is_local:
            file_size = path.stat().st_size
            read_size = _bounded_tail_read_size(file_size, start_byte, max_byte_count)
            if read_size == 0:
                return FileTailRead(file_size=file_size, content=b"")
            with path.open("rb") as local_file:
                local_file.seek(start_byte)
                # Bounded by the size just stat'd, like the remote path, so a file
                # being appended to cannot overshoot it.
                return FileTailRead(file_size=file_size, content=local_file.read(read_size))
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH read timed out while reading file tail",
                closed="Connection was closed while reading file tail",
                failed="Could not read file tail due to connection error",
            ),
        ):
            return self._read_file_tail_from_offset_with_transient_retry(
                str(path), start_byte, max_byte_count, remaining_read_timeout(None)
            )

    @retry_on_transient_ssh_error
    def _read_file_tail_from_offset_with_transient_retry(
        self, remote_filename: str, start_byte: int, max_byte_count: int | None, timeout_seconds: float | None
    ) -> FileTailRead:
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        with self._disconnect_on_transient_ssh_error(f"reading the tail of {remote_filename}"):
            return self._read_file_tail_from_offset_via_paramiko(
                remote_filename, start_byte, max_byte_count, timeout_seconds
            )

    def _read_file_tail_from_offset_via_paramiko(
        self, remote_filename: str, start_byte: int, max_byte_count: int | None, timeout_seconds: float | None
    ) -> FileTailRead:
        """Stat and ranged-read a remote file on the host's kept-open SFTP channel."""
        with self._kept_sftp_channel(timeout_seconds) as sftp:
            try:
                file_size = sftp.stat(remote_filename).st_size or 0
            except IOError as e:
                if _is_missing_file_sftp_error(e):
                    raise FileNotFoundError(f"File not found: {remote_filename}") from e
                raise
            read_size = _bounded_tail_read_size(file_size, start_byte, max_byte_count)
            if read_size == 0:
                return FileTailRead(file_size=file_size, content=b"")
            # A rotating file can be unlinked between the stat and the open.
            try:
                remote_file = sftp.open(remote_filename, "rb")
            except IOError as e:
                if _is_missing_file_sftp_error(e):
                    raise FileNotFoundError(f"File not found: {remote_filename}") from e
                raise
            with remote_file:
                remote_file.seek(start_byte)
                # A range larger than one request is pipelined with prefetch, as
                # ``SFTPClient.getfo`` does; ``prefetch`` queues from the current
                # position, so the seek bounds it.
                if read_size > remote_file.MAX_REQUEST_SIZE:
                    remote_file.prefetch(start_byte + read_size)
                # One request's worth per read, as ``getfo`` does: paramiko grows a
                # larger sized read by bytes concatenation, copying the whole buffer
                # per chunk, which balloons memory on a multi-megabyte range.
                buffer = bytearray()
                while len(buffer) < read_size:
                    chunk = remote_file.read(min(remote_file.MAX_REQUEST_SIZE, read_size - len(buffer)))
                    if not chunk:
                        break
                    buffer += chunk
            return FileTailRead(file_size=file_size, content=bytes(buffer))

    def write_file(
        self,
        path: Path,
        content: bytes,
        mode: str | None = None,
        is_atomic: bool = True,
        is_durable: bool = False,
    ) -> None:
        """Write bytes content to a file, creating parent directories as needed.

        ``mode`` is an octal string (e.g. ``"0755"``) applied to the final path. With
        ``is_atomic`` (the default) the bytes land in a sibling temp file that is renamed
        over ``path`` once complete, so a reader never sees a half-written file; the mode
        goes on before that rename, so the file is never published without it.
        """
        parsed_mode = _parse_file_mode(mode)
        if is_atomic:
            write_path = path.parent / f".{path.name}.{uuid4().hex}.tmp"
        else:
            write_path = path

        if self.is_local:
            self._write_file_local(path, write_path, content, parsed_mode, is_durable)
        else:
            self._write_file_remote(path, write_path, content, parsed_mode, is_durable)

    def _write_file_local(
        self, path: Path, write_path: Path, content: bytes, mode: int | None, is_durable: bool
    ) -> None:
        """Write, chmod, and rename straight through the local filesystem.

        Every step the remote path delegates to a shell command is a direct filesystem
        call here. Spawning a shell to chmod a file this process just wrote costs more
        than the write did, and that latency is what stretches under a loaded machine.
        """
        try:
            _write_bytes_with_mode(write_path, content, mode)
        except FileNotFoundError:
            write_path.parent.mkdir(parents=True, exist_ok=True)
            _write_bytes_with_mode(write_path, content, mode)
        if is_durable:
            # A rename can reach the disk before the bytes it publishes, so a crash could leave the file empty.
            fsync_path(write_path)
        if write_path == path:
            if mode is not None:
                write_path.chmod(mode)
        else:
            try:
                if mode is not None:
                    write_path.chmod(mode)
                # The temp file is a sibling of its destination, so this is a same-filesystem
                # rename: atomic, and it replaces any existing file.
                os.replace(write_path, path)
            except OSError:
                # A staged file that cannot be published (the destination is a directory)
                # must not be left behind next to it, as the remote command also ensures.
                write_path.unlink(missing_ok=True)
                raise
        if is_durable:
            # The file's entry in its directory, new or renamed over, is on disk only once the directory is.
            fsync_path(path.parent)

    def _write_file_remote(
        self, path: Path, write_path: Path, content: bytes, mode: int | None, is_durable: bool
    ) -> None:
        """Write, chmod, and rename over the connection as a single exec channel.

        The bytes go out on the channel's stdin behind the exec request, so after
        the channel open the whole write is one flight out and one exit status
        back: two round trips on the already-open transport, with no SFTP
        subsystem to negotiate and no second command for the mode or the rename.
        """
        rename_onto = str(path) if write_path != path else None
        command = _build_exec_write_command(str(write_path), mode, rename_onto, is_durable=is_durable)
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                timed_out="SSH write timed out while writing file",
                closed="Connection was closed while writing file",
                failed="Could not write file due to connection error",
            ),
        ):
            exit_code, stderr = self._run_exec_write_with_transient_retry(command, content)
        if exit_code != 0:
            raise MngrError(
                f"Failed to write file '{path}' on outer host {self.id} (exit {exit_code}): {stderr.strip()}"
            )

    @retry_on_transient_ssh_error
    def _run_exec_write_with_transient_retry(self, command: str, content: bytes) -> tuple[int, str]:
        """Run ``command`` on a fresh session channel with ``content`` as its stdin.

        Returns the exit status and stderr. The whole write is one retry unit, so
        a replayed attempt re-sends the bytes before the command runs again.
        """
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        transport = self._get_paramiko_transport()
        with self._disconnect_on_transient_ssh_error("writing file"):
            channel = transport.open_session(timeout=SSH_CHANNEL_OPEN_TIMEOUT_SECONDS)
            if channel is None:
                raise HostConnectionError("Failed to open session channel from transport")
            try:
                channel.settimeout(SSH_CHANNEL_SILENCE_TIMEOUT_SECONDS)
                _send_exec_request_without_waiting(channel, command)
                sent = _send_stdin_until_sent_or_exited(channel, content)
                channel.shutdown_write()
                # Drain stdout to EOF first: the command produces none, and EOF only
                # arrives once it has exited, at which point stderr is fully buffered.
                channel.makefile("rb").read()
                stderr = channel.makefile_stderr("rb").read().decode("utf-8", errors="replace")
                exit_code = channel.recv_exit_status()
            finally:
                channel.close()
        # A transport that died mid-write closes the channel without a status, which
        # reads as a failed command rather than a connection error; only a live
        # transport's verdict is the command's own.
        if exit_code != 0 and not transport.is_active():
            logger.debug("Write command failed and SSH transport is dead, disconnecting for retry")
            self._disconnect_for_retry()
            raise SSHException("Write command returned failure with dead SSH transport (likely a dropped connection)")
        if exit_code == 0 and sent < len(content):
            raise MngrError(
                f"Remote write command on outer host {self.id} exited successfully after reading only "
                f"{sent} of {len(content)} bytes"
            )
        return exit_code, stderr

    def read_text_file(self, path: Path, encoding: str = "utf-8") -> str:
        """Read a file and return its contents as a string."""
        return self.read_file(path).decode(encoding)

    def write_text_file(
        self,
        path: Path,
        content: str,
        encoding: str = "utf-8",
        mode: str | None = None,
        is_atomic: bool = True,
    ) -> None:
        """Write string content to a file, creating parent directories as needed."""
        self.write_file(path, content.encode(encoding), mode=mode, is_atomic=is_atomic)

    def _get_file_mtime(self, path: Path) -> datetime | None:
        """Get the mtime of a file on the host."""
        if self.is_local:
            try:
                mtime = path.stat().st_mtime
                return datetime.fromtimestamp(mtime, tz=timezone.utc)
            except (FileNotFoundError, OSError):
                return None
        result = self.execute_idempotent_command(
            f"stat -c %Y '{str(path)}' 2>/dev/null || stat -f %m '{str(path)}' 2>/dev/null"
        )
        if result.success and result.stdout.strip():
            try:
                mtime = int(result.stdout.strip())
                return datetime.fromtimestamp(mtime, tz=timezone.utc)
            except ValueError:
                pass
        return None

    def get_file_mtime(self, path: Path) -> datetime | None:
        """Return the modification time of a file, or None if the file doesn't exist."""
        return self._get_file_mtime(path)

    def list_directory(self, path: Path, *, recursive: bool = False) -> list[VolumeFile]:
        """List the entries under ``path`` on this host.

        Returns one VolumeFile per entry, each with an absolute ``path``. Local
        hosts read the filesystem directly; remote hosts list over SFTP (the
        same paramiko channel used for file reads). Symlinks are not followed
        when classifying entries, so local and remote listings agree. A
        non-existent directory yields an empty list rather than raising.
        """
        if self.is_local:
            return _list_directory_local(path, recursive)
        return self._list_directory_remote(path, recursive)

    def _list_directory_remote(self, path: Path, recursive: bool) -> list[VolumeFile]:
        """List a remote directory over SFTP, classifying connection failures.

        Mirrors ``_get_file``: transient SSH drops are retried and any remaining
        connection-level error is surfaced as :class:`HostConnectionError` (a
        missing directory still yields an empty list, handled in ``_sftp_walk``).
        """
        with (
            self._notify_on_connection_error(),
            self._translate_ssh_errors(
                closed="Connection was closed while listing directory",
                failed="Could not list directory due to connection error",
            ),
        ):
            return self._list_directory_remote_with_retry(path, recursive)

    @retry_on_transient_ssh_error
    def _list_directory_remote_with_retry(self, path: Path, recursive: bool) -> list[VolumeFile]:
        self._ensure_connected()
        self._reverify_lock_if_channel_died()
        with self._kept_sftp_channel(None) as sftp:
            return _sftp_walk(sftp, str(path), recursive)

    def get_ssh_connection_info(self) -> tuple[str, str, int, Path] | None:
        """Get SSH connection info for this host if it's remote."""
        if self.is_local:
            return None

        host_data = self.connector.host.data
        user = host_data.get("ssh_user", "root")
        hostname = self.connector.host.name
        port = host_data.get("ssh_port", 22)
        key_path_str = host_data.get("ssh_key", "")
        if not key_path_str:
            return (user, hostname, port, Path(""))

        return (user, hostname, port, Path(key_path_str))

    def get_ssh_known_hosts_path(self) -> Path | None:
        if self.is_local:
            return None
        return get_ssh_known_hosts_file(self)
