import hashlib
import ipaddress
import os
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import paramiko
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SkipValidation

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.imbue_common.suspension import was_suspended_since
from imbue.mngr.errors import SSHPrivateKeyEncryptedError
from imbue.mngr.errors import SSHPrivateKeyError
from imbue.mngr.hosts.outer_host import is_ssh_auth_timeout
from imbue.mngr.providers.host_access_manifest import is_per_host_key_path
from imbue.mngr.providers.ssh_utils import load_ssh_private_key_file
from imbue.mngr_forward.relay import relay_data

_SHUTDOWN_POLL_SECONDS: Final[float] = 0.2

# How long to wait for a retired tunnel's accept loop to exit before refusing to
# reclaim its socket path. The loop polls its stop event once per
# ``_SHUTDOWN_POLL_SECONDS``, so this is many times what it can need.
_TUNNEL_RETIREMENT_TIMEOUT_SECONDS: Final[float] = 5.0

# Pending-connection backlog on each tunnel's Unix socket. A page that draws
# many items at once opens dozens of connections before the accept loop takes
# the first, and macOS refuses every one that finds the queue full. The kernel
# clamps this to its own ceiling (128 on macOS).
_TUNNEL_LISTEN_BACKLOG: Final[int] = socket.SOMAXCONN

_REVERSE_TUNNEL_HEALTH_CHECK_SECONDS: Final[float] = 30.0

# Per-tunnel backoff for the health-check repair loop. After each failed
# repair attempt the next attempt is scheduled at ``min(2 ** failures, cap)``
# seconds in the future. The retry continues forever (with the per-tunnel
# wait saturating at the 5-minute backoff ceiling) so a tunnel whose
# target is temporarily unreachable -- e.g. the user's laptop went offline
# overnight -- still recovers when the target comes back, instead of being
# permanently dropped.
_REVERSE_TUNNEL_BACKOFF_CAP_SECONDS: Final[float] = 300.0

# Maximum AF_UNIX socket path length, conservative across macOS and Linux.
# macOS sun_path is 104 bytes, Linux is 108. Python's socket.bind rejects
# paths >= sizeof(sun_path) (it wants room for a NUL terminator), so the
# usable max is 103 on macOS and 107 on Linux. We use 103 to be portable.
_MAX_AF_UNIX_PATH_LENGTH: Final[int] = 103

# Interval (seconds) for SSH-level keepalives on every tunnel connection.
# Without keepalives an idle reverse tunnel can silently half-die: paramiko
# keeps the transport marked "active" and the remote sshd keeps the forwarded
# listener bound, so the remote port is orphaned across restarts (the next
# run's ``request_port_forward`` is then denied). Periodic keepalives keep the
# connection from idling out. Kept below the 30s health-check interval.
#
# They do NOT detect a dead peer, despite the name: ``set_keepalive`` never
# waits for a reply, so a peer that vanished mid-connection leaves the transport
# reporting ``is_active() == True`` for minutes. Detecting that is the job of
# the bounded channel open in ``_open_and_relay``.
_SSH_KEEPALIVE_INTERVAL_SECONDS: Final[int] = 15

# How long to wait for sshd's reply to a ``direct-tcpip`` channel open before
# calling the peer gone. paramiko defaults this to 3600s, so an open against a
# peer that silently went away waits an hour -- long enough that the tunnel is
# effectively dead for the rest of the session.
#
# Kept in step with the proxy's dial budget
# (``server._PROXY_CONNECT_TIMEOUT_SECONDS``): this open is the tunnel's own
# dial, and one open is a single round trip to sshd, so 30s is already far
# beyond what a healthy link needs. It is deliberately NOT tied to how long
# the request may then wait for a response -- that is bounded by the client
# staying connected. Deliberately no tighter either, because hitting it closes
# the whole SSH connection out from under every other channel on it -- a
# merely loaded sshd must not pay that price.
#
# It bounds the wait, NOT the whole open: ``Transport.open_channel`` sends its
# request before starting the clock, and that send can block independently. A
# link that black-holes without ever erroring can therefore still stall an open
# past this.
_CHANNEL_OPEN_TIMEOUT_SECONDS: Final[float] = 30.0

# Threshold for reporting a channel open that did succeed. One open is a single
# round trip to sshd, so anything beyond this means the link or the remote sshd
# is degrading. This is the only trace of a link slow enough to ruin the page
# but never slow enough to trip the bound above.
#
# Reported at debug, not warning: the loading page re-polls once a second and
# each poll opens its own channel, so a degraded link would otherwise warn every
# second for as long as the page is open, all of it restating one fact.
_CHANNEL_OPEN_SLOW_THRESHOLD_SECONDS: Final[float] = 5.0


class RemoteSSHInfo(FrozenModel):
    """SSH connection info for a remote agent host."""

    user: str = Field(description="SSH username (e.g. 'root')")
    host: str = Field(description="SSH hostname")
    port: int = Field(description="SSH port")
    key_path: Path = Field(description="Path to SSH private key file")
    known_hosts_path: Path | None = Field(
        default=None,
        description=(
            "Path to the known_hosts file pinning the host's SSH host key, when the producer "
            "supplied one. None falls back to the file next to key_path."
        ),
    )


class SSHTunnelPhase(UpperCaseStrEnum):
    """Which step of tunnel setup an :class:`SSHTunnelError` was raised from.

    Carried on the exception so a caller classifies the failure from what the
    tunnel layer knows rather than from the exception type, which cannot tell
    these apart: paramiko raises the same ``SSHException`` for a host that
    vanished and for trust material this machine is missing.

    - ``LOCAL_SETUP``: this device could not build its own end of the tunnel --
      no known_hosts file to pin the host key against, no private key to
      authenticate with, a Unix socket it could not create or bind. Every one
      is raised against this device's own filesystem or socket table, so
      nothing was learned about the agent's host and no restart of it can help.
      (Not all of them precede a packet: the socket is built after the SSH
      connection is up. What they share is what they are raised *against*.)
    - ``HOST_CONNECT``: the SSH connection to the agent's host is what failed
      (it was dialed and did not answer, it answered and then hung up, or an
      established transport has since gone inactive). Evidence about the host.
    """

    LOCAL_SETUP = auto()
    HOST_CONNECT = auto()


class SSHTunnelError(Exception):
    """Raised when an SSH tunnel operation fails.

    ``phase`` says which side of the tunnel failed; see :class:`SSHTunnelPhase`.
    """

    def __init__(self, message: str, phase: SSHTunnelPhase) -> None:
        super().__init__(message)
        self.phase = phase


def _ssh_connection_is_active(client: paramiko.SSHClient) -> bool:
    """Check whether the SSH client's transport is active."""
    transport = client.get_transport()
    return transport is not None and transport.is_active()


def _ssh_connection_transport(client: paramiko.SSHClient) -> paramiko.Transport:
    """Get the SSH client's transport, raising if not active."""
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        raise SSHTunnelError("SSH transport is not active", SSHTunnelPhase.HOST_CONNECT)
    return transport


class ReverseTunnelInfo(FrozenModel):
    """Metadata for an active reverse port forward."""

    ssh_info: RemoteSSHInfo = Field(description="SSH connection info for the remote host")
    local_port: int = Field(description="Local port being forwarded to the remote host")
    remote_port: int = Field(description="Port assigned on the remote host")
    requested_remote_port: int = Field(
        default=0,
        description=(
            "Remote port originally requested from the remote sshd. ``0`` means a dynamically "
            "assigned port (the default for the plugin's ``--reverse 0:<local>`` flag); a fixed "
            "value (e.g. ``AGENT_SIDE_LATCHKEY_PORT`` for the Latchkey gateway) is used when the "
            "caller wants a well-known port inside the container so an in-container env var that "
            "names the URL keeps working across tunnel re-establishments. The health check "
            "re-requests this same value when re-establishing a broken tunnel."
        ),
    )
    agent_id: str | None = Field(
        default=None,
        description=(
            "Stringified ID of the agent that owns this tunnel, when known. Tagged by the "
            "caller of ``setup_reverse_tunnel`` (currently the Latchkey discovery handler) and "
            "read by ``remove_reverse_tunnels_for_agent`` so all tunnels belonging to a "
            "destroyed agent can be torn down together. ``None`` when the caller does not "
            "associate the tunnel with a specific agent (e.g. bare ``--reverse <r>:<l>`` "
            "specs from the plugin CLI)."
        ),
    )


class _TunnelFailureState(MutableModel):
    """Per-tunnel backoff bookkeeping for the health-check repair loop.

    Held by ``SSHTunnelManager._failure_state`` keyed by the same
    ``(conn_key, local_port)`` tuple as ``_reverse_tunnels``. Tunnels with
    ``consecutive_failures == 0`` (the steady-state "healthy" case) need not
    appear here at all; entries are created on first failure and removed on
    successful repair or when the tunnel itself is dropped.
    """

    consecutive_failures: int = Field(
        default=0,
        description="Number of consecutive failed repair attempts since the last success",
    )
    next_attempt_at: float = Field(
        default=0.0,
        description=(
            "Earliest ``time.monotonic()`` value at which the health check should retry this "
            "tunnel. Tunnels whose ``next_attempt_at`` is in the future are skipped this tick."
        ),
    )


class _HostSetupSlot(MutableModel):
    """The threads setting up tunnels over one SSH host, in or waiting on its turn.

    Held in ``SSHTunnelManager._host_setup_slots`` from the first thread's
    arrival until the last one leaves. Every field but ``setup_lock`` is guarded
    by the manager's ``_lock``.
    """

    # ``Exception`` is not pydantic-native.
    model_config = ConfigDict(frozen=False, extra="forbid", arbitrary_types_allowed=True)

    setup_lock: SkipValidation[threading.Lock] = Field(
        default_factory=threading.Lock,
        description="Held for the whole of one tunnel's setup, so the host's tunnels are set up one at a time",
    )
    occupant_count: int = Field(default=0, description="Threads in or waiting on the setup lock")
    failed_connect_count: int = Field(default=0, description="Connects to the host that have failed in this slot")
    last_connect_failure: Exception | None = Field(
        default=None, description="What the latest connect in this slot raised, or None if it succeeded"
    )


class _HostSetupTicket(FrozenModel):
    """A thread's place in its host's setup slot, which it must hold to be handed the host's connection."""

    ssh_info: RemoteSSHInfo = Field(description="The host this thread is setting up a tunnel over")
    slot: _HostSetupSlot = Field(description="The host's slot, entered by this thread")
    failed_connect_count_on_arrival: int = Field(
        description="The slot's failed-connect count when this thread arrived, so it can tell which failures it waited on"
    )

    @property
    def conn_key(self) -> str:
        return _ssh_connection_key(self.ssh_info)


def _ssh_connection_key(ssh_info: RemoteSSHInfo) -> str:
    """Identify the one SSH connection the tunnels to ``ssh_info``'s host share.

    One function, because the maps keyed by it are written and read in
    different methods: :meth:`SSHTunnelManager._drop_tunnel_keys` matches a
    reverse tunnel's key against the hosts with a setup in progress, and a
    disagreement would close a connection out from under that setup.
    """
    return f"{ssh_info.host}:{ssh_info.port}"


def _shutdown_error(activity: str) -> SSHTunnelError:
    """The error a tunnel operation raises on finding :meth:`SSHTunnelManager.cleanup` has started.

    ``LOCAL_SETUP``: the manager on this device is going away, which says nothing about the host.
    """
    return SSHTunnelError(f"The SSH tunnel manager shut down {activity}", SSHTunnelPhase.LOCAL_SETUP)


def _forward_tunnel_key(ssh_info: RemoteSSHInfo, remote_host: str, remote_port: int) -> str:
    """Identify one forward tunnel: an SSH connection, plus the endpoint inside it.

    A function rather than the format repeated at each use, because a refusal is
    recorded under this key by the relay thread and read back under it by a
    request, from two different methods. Were the two ever to disagree the count
    would read zero forever and ``BACKEND_NOT_LISTENING`` would silently stop
    firing, which nothing observes.
    """
    return f"{_ssh_connection_key(ssh_info)}->{remote_host}:{remote_port}"


class SSHTunnelManager(MutableModel):
    """Manages SSH tunnels to remote agent backends via paramiko.

    Two flavours of tunnel are supported on the same manager:

    * **Forward (direct-tcpip)**: for each unique (SSH host, remote endpoint)
      pair, a Unix domain socket in a secure temporary directory forwards
      connections through an SSH direct-tcpip channel. Used by the
      ``mngr forward`` plugin's per-service forwarding so subdomain requests
      hit the right backend inside the remote agent. Created on demand by
      :meth:`get_tunnel_socket_path`.
    * **Reverse**: ``Transport.request_port_forward("127.0.0.1", remote_port)``
      asks the remote sshd to listen on a port and tunnel connections back
      to a local TCP port. Used by the ``mngr forward`` plugin's
      ``--reverse <remote>:<local>`` flag and by ``mngr latchkey forward`` to
      reverse-tunnel the host-side Latchkey gateway into every discovered
      agent. Created by :meth:`setup_reverse_tunnel` and kept healthy by an
      optional background thread started via
      :meth:`start_reverse_tunnel_health_check`.

    Reverse tunnels are keyed by ``(conn_key, local_port)`` so a single SSH
    host can host multiple concurrent tunnels for different purposes -- e.g.
    one for ``--reverse 8420:8420`` and one per agent for the Latchkey
    gateway. The tunnels of one host share its connection, whose inbound
    channels a ``_ReverseForwardDispatcher`` relays by the remote port each
    arrived on. Optional :attr:`ReverseTunnelInfo.agent_id` tags let the
    Latchkey destruction path tear down all tunnels belonging to a
    destroyed agent via :meth:`remove_reverse_tunnels_for_agent`.

    The repair loop uses a per-tunnel exponential backoff (capped at
    ``_REVERSE_TUNNEL_BACKOFF_CAP_SECONDS``) so a tunnel whose target is
    temporarily unreachable still recovers when the target comes back
    without hammering it on every 30s tick. Each successful repair fires
    the registered :meth:`add_on_tunnel_repaired_callback` callbacks so
    consumers (e.g. the plugin's ``ReverseTunnelHandler``) can emit a
    fresh envelope event with the possibly-new remote port.

    Forward-tunnel Unix sockets are created in a temporary directory with
    0o700 permissions (and 0o600 sockets), so the sockets are inaccessible
    to other users and same-user processes would need to discover the
    randomly generated directory path.
    """

    _tmpdir: tempfile.TemporaryDirectory[str] | None = PrivateAttr(default=None)
    # Guards ``_tmpdir`` and the maps below. Never held across a wait on a host
    # (an SSH connect, a port-forward request) or on a thread (a retired accept
    # loop), so a host that never answers holds up only the requests for that
    # host.
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _connections: dict[str, paramiko.SSHClient] = PrivateAttr(default_factory=dict)
    # When each cached connection was established, so one that outlived a machine
    # suspension can be retired. Guarded by ``_lock``, dropped with ``_connections``.
    _connection_established_at: dict[str, ClockReading] = PrivateAttr(default_factory=dict)
    _tunnel_socket_paths: dict[str, Path] = PrivateAttr(default_factory=dict)
    _tunnel_threads: dict[str, threading.Thread] = PrivateAttr(default_factory=dict)
    # When the connection each accept loop captured was established. A copy of the
    # per-connection stamp rather than a read of it, since several tunnels share one
    # connection and the first of them rebuilt after a wake replaces that stamp.
    # Guarded by ``_lock``, dropped with the tunnel.
    _tunnel_connection_established_at: dict[str, ClockReading] = PrivateAttr(default_factory=dict)
    # Per-forward-tunnel stop flags, so a tunnel can be retired by key.
    _tunnel_stop_events: dict[str, threading.Event] = PrivateAttr(default_factory=dict)
    _shutdown_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    # Reverse tunnels are keyed by ``(conn_key, local_port)`` so that a single
    # SSH host can host multiple concurrent tunnels for different purposes --
    # e.g. one for a host application's API (``local_port == server_port``) and
    # one per agent for the Latchkey gateway (``local_port == per_agent_gateway_port``).
    _reverse_tunnels: dict[tuple[str, int], ReverseTunnelInfo] = PrivateAttr(default_factory=dict)
    # The client each reverse tunnel's port forward was registered on: a forward
    # is bound to one transport, so a replacement client under the same conn_key
    # means the tunnel is gone. Guarded by ``_lock``, dropped with ``_reverse_tunnels``.
    _reverse_tunnel_clients: dict[tuple[str, int], paramiko.SSHClient] = PrivateAttr(default_factory=dict)
    # The dispatcher of each connection's reverse forwards, with the client it is
    # registered on: a replacement client under the same conn_key starts a new one.
    # Guarded by ``_lock``.
    _reverse_forward_dispatchers: dict[str, tuple[paramiko.SSHClient, "_ReverseForwardDispatcher"]] = PrivateAttr(
        default_factory=dict
    )
    # The setup slot of each host some thread is setting up a tunnel over, keyed
    # by conn_key. See :meth:`_host_setup`. Guarded by ``_lock``.
    _host_setup_slots: dict[str, _HostSetupSlot] = PrivateAttr(default_factory=dict)
    _health_check_thread: threading.Thread | None = PrivateAttr(default=None)
    _on_tunnel_repaired_callbacks: list[Callable[["ReverseTunnelInfo"], None]] = PrivateAttr(default_factory=list)
    # Failure bookkeeping for the per-tunnel exponential backoff used by the
    # health-check loop. Created lazily on first failure for a given tunnel
    # key and removed on success or when the tunnel itself is dropped.
    _failure_state: dict[tuple[str, int], _TunnelFailureState] = PrivateAttr(default_factory=dict)
    # Monotonically increasing count of ``direct-tcpip`` opens the remote sshd
    # refused while its transport stayed healthy, per forward-tunnel key. Read
    # by :meth:`get_backend_refusal_count`; never reset, so a reader only ever
    # compares two of its own readings.
    _backend_refusal_counts: dict[str, int] = PrivateAttr(default_factory=dict)
    # Guards ``_backend_refusal_counts`` alone, deliberately not ``_lock``. The
    # counter is read from the proxy's event loop on every request, and it
    # shares no invariant with the connection/tunnel maps, so it needs nothing
    # that lock provides and should not contend with every tunnel operation.
    _backend_refusal_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def _get_tmpdir(self) -> Path:
        """Get or create the secure temporary directory for Unix sockets.

        Must hold ``self._lock``.

        The directory is chmodded to 0o700 and contains only 0o600 sockets, so
        sharing /tmp with other users on the machine is safe. Raises once
        :meth:`cleanup` has started, rather than make a directory it has
        already removed or is about to.
        """
        if self._shutdown_event.is_set():
            raise _shutdown_error("while setting up a tunnel")
        if self._tmpdir is None:
            self._tmpdir = _create_short_path_tmpdir("mngr-forward-ssh-")
            os.chmod(self._tmpdir.name, 0o700)
        return Path(self._tmpdir.name)

    @contextmanager
    def _host_setup(self, ssh_info: RemoteSSHInfo) -> Generator[_HostSetupTicket, None, None]:
        """Wait for, then hold, the turn to set up a tunnel over ``ssh_info``'s host.

        Must not hold ``self._lock``. Only threads for the same host wait here,
        so a host that never answers holds up only its own requests. While any
        thread is in or waiting on the slot, :meth:`_drop_tunnel_keys` treats
        the host's connection as in use. :meth:`_get_or_create_connection` takes
        the ticket this yields, so a connection is only handed to a thread that
        holds the host's turn.
        """
        conn_key = _ssh_connection_key(ssh_info)
        with self._lock:
            slot = self._host_setup_slots.get(conn_key)
            if slot is None:
                slot = _HostSetupSlot()
                self._host_setup_slots[conn_key] = slot
            slot.occupant_count += 1
            ticket = _HostSetupTicket(
                ssh_info=ssh_info, slot=slot, failed_connect_count_on_arrival=slot.failed_connect_count
            )
        try:
            with slot.setup_lock:
                yield ticket
        finally:
            with self._lock:
                slot.occupant_count -= 1
                if slot.occupant_count == 0:
                    del self._host_setup_slots[conn_key]

    def _get_or_create_connection(self, ticket: _HostSetupTicket) -> tuple[paramiko.SSHClient, ClockReading | None]:
        """Get or create an SSH connection to the ticket's host, with when it was established.

        Must not hold ``self._lock``: the connect waits for the host to answer
        or time out.

        Reuses existing active connections. Creates a new connection if none
        exists, the existing one has become inactive, or it was established
        before a machine suspension (see :meth:`_has_connection_outlived_a_suspension`).
        When the latest connect to the host failed while this thread waited for
        its turn, it is not tried again: this raises that failure instead, so
        the requests queued behind a host that does not answer each fail as soon
        as the one connect in progress does, rather than one connect timeout
        after another.
        Once :meth:`cleanup` has started, this raises instead of dialing.

        The stamp is returned alongside the client rather than read back by the
        caller, since an invalidation can replace or drop the cached entry before
        then.
        """
        ssh_info = ticket.ssh_info
        conn_key = ticket.conn_key
        slot = ticket.slot
        with self._lock:
            if self._shutdown_event.is_set():
                raise _shutdown_error(f"before connecting to {conn_key}")
            existing = self._connections.get(conn_key)
            if (
                existing is not None
                and _ssh_connection_is_active(existing)
                and not self._has_connection_outlived_a_suspension(conn_key)
            ):
                return existing, self._connection_established_at.get(conn_key)
            if existing is not None:
                del self._connections[conn_key]
                self._connection_established_at.pop(conn_key, None)
            awaited_failure = (
                slot.last_connect_failure
                if slot.failed_connect_count > ticket.failed_connect_count_on_arrival
                else None
            )

        if existing is not None:
            try:
                existing.close()
            except (OSError, paramiko.SSHException) as e:
                logger.trace("Error closing stale SSH connection: {}", e)

        if awaited_failure is not None:
            # The very exception, as ``concurrent.futures`` hands every waiter:
            # callers classify a failure by its type and phase, so a waiter must
            # see exactly what the request that dialed saw.
            logger.debug(
                "Failing a request queued on the SSH connect to {} that failed: {}", conn_key, awaited_failure
            )
            raise awaited_failure

        logger.debug("Establishing SSH connection to {}", conn_key)
        try:
            client = _create_ssh_client(ssh_info, is_compressed=_is_compression_worthwhile_for_host(ssh_info.host))
        except (SSHTunnelError, paramiko.SSHException, OSError) as e:
            with self._lock:
                slot.failed_connect_count += 1
                slot.last_connect_failure = e
            raise
        established_at = read_clocks()
        with self._lock:
            slot.last_connect_failure = None
            # :meth:`cleanup` sets the event before emptying the map under this
            # lock, so a connect it did not wait for is closed here instead.
            is_shut_down = self._shutdown_event.is_set()
            if not is_shut_down:
                self._connections[conn_key] = client
                self._connection_established_at[conn_key] = established_at
        if is_shut_down:
            try:
                client.close()
            except (OSError, paramiko.SSHException) as e:
                logger.trace("Error closing SSH connection made during cleanup: {}", e)
            raise _shutdown_error(f"while connecting to {conn_key}")
        return client, established_at

    def _has_connection_outlived_a_suspension(self, conn_key: str) -> bool:
        """Whether the cached connection for ``conn_key`` predates a machine suspension.

        Must hold ``self._lock``.

        ``transport.is_active()`` cannot answer it: a suspension leaves the
        transport half-open, and where the peer's reset never arrives it goes on
        reporting active until an open runs out ``_CHANNEL_OPEN_TIMEOUT_SECONDS``
        -- paid by the first requests after the wake, and long enough for a
        consumer to conclude the host is gone.
        """
        established_at = self._connection_established_at.get(conn_key)
        return established_at is not None and was_suspended_since(established_at)

    def _has_tunnel_outlived_a_suspension(self, tunnel_key: str) -> bool:
        """Whether the connection ``tunnel_key``'s accept loop captured predates a machine suspension.

        Must hold ``self._lock``.

        Asked of the connection the loop captured rather than of whatever is
        cached under the host key now, because they are not the same question:
        one host serves a tunnel per agent and per service, all of them running
        over one connection, and the first tunnel rebuilt after a wake replaces
        that connection and its stamp. Reading the host's stamp would exonerate
        every sibling still relaying over the transport that rebuild closed.
        """
        established_at = self._tunnel_connection_established_at.get(tunnel_key)
        return established_at is not None and was_suspended_since(established_at)

    def _retire_tunnel(self, tunnel_key: str) -> None:
        """Stop ``tunnel_key``'s accept loop and wait for it, so the caller can rebuild it.

        Must hold the turn of ``tunnel_key``'s host (see :meth:`_host_setup`), and not ``self._lock``.

        Joined rather than merely signalled: the socket path is a hash of the
        tunnel key, so the replacement binds the very path this loop unlinks in
        its ``finally``. A loop still running when the new listener binds would
        delete the new socket for the rest of the session. Holding the host's
        turn keeps a second request from building its own tunnel for the key
        during the wait. If the loop outlasts the wait, the tunnel is left
        recorded (so the next request retries the retirement) and this raises.
        """
        with self._lock:
            stop_event = self._tunnel_stop_events.get(tunnel_key)
            thread = self._tunnel_threads.get(tunnel_key)
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join(timeout=_TUNNEL_RETIREMENT_TIMEOUT_SECONDS)
            if thread.is_alive():
                raise SSHTunnelError(
                    f"The previous tunnel for {tunnel_key} did not stop within "
                    f"{_TUNNEL_RETIREMENT_TIMEOUT_SECONDS:.0f}s, so its socket cannot be reclaimed",
                    SSHTunnelPhase.LOCAL_SETUP,
                )
        with self._lock:
            self._tunnel_stop_events.pop(tunnel_key, None)
            self._tunnel_socket_paths.pop(tunnel_key, None)
            self._tunnel_threads.pop(tunnel_key, None)
            self._tunnel_connection_established_at.pop(tunnel_key, None)

    def _invalidate_connection(self, conn_key: str, client: paramiko.SSHClient) -> None:
        """Drop ``client`` from the connection cache so the next request reconnects.

        The identity check makes concurrent invalidations idempotent: several
        connections can be in flight against the same dead transport and all
        time out, but only the first should close it. The rest must not tear
        down whatever replacement a later request has already established.
        """
        with self._lock:
            if self._connections.get(conn_key) is not client:
                return
            del self._connections[conn_key]
            self._connection_established_at.pop(conn_key, None)
        # Closed outside the lock: closing a wedged transport can itself block,
        # and every other tunnel operation takes this lock.
        try:
            client.close()
        except (OSError, paramiko.SSHException) as e:
            logger.trace("Error closing invalidated SSH connection: {}", e)

    def _record_backend_refusal(self, tunnel_key: str) -> None:
        """Count one ``direct-tcpip`` open the remote sshd refused over a healthy transport."""
        with self._backend_refusal_lock:
            self._backend_refusal_counts[tunnel_key] = self._backend_refusal_counts.get(tunnel_key, 0) + 1

    def get_backend_refusal_count(self, ssh_info: RemoteSSHInfo, remote_host: str, remote_port: int) -> int:
        """How many opens this tunnel's remote sshd has refused, over the manager's lifetime.

        Only the *difference* between two readings means anything: a caller reads
        it before dialing and again after its dial failed, and an increase says
        the host answered and refused the inner port rather than being
        unreachable. The absolute value is arbitrary, and the count is never
        reset, so a reader can only ever be comparing its own two readings.

        Concurrent requests over the same tunnel can attribute one refusal to
        each other, since the count is per tunnel rather than per connection.
        That is harmless: it takes two dials to the same port failing at the same
        instant, which is one condition, not two.

        Free to call from an event loop: it takes ``_backend_refusal_lock``, held
        only across this dict lookup, and never ``_lock``.
        """
        tunnel_key = _forward_tunnel_key(ssh_info, remote_host, remote_port)
        with self._backend_refusal_lock:
            return self._backend_refusal_counts.get(tunnel_key, 0)

    def get_tunnel_socket_path(
        self,
        ssh_info: RemoteSSHInfo,
        remote_host: str,
        remote_port: int,
    ) -> Path:
        """Get or create a Unix socket that tunnels to the given remote endpoint.

        Returns the path to a Unix domain socket. Connecting to this socket
        will forward traffic through an SSH tunnel to (remote_host, remote_port)
        on the remote host identified by ssh_info.

        An existing tunnel is reused when its accept loop is still running and
        the SSH connection that loop captured has not outlived a machine
        suspension; otherwise both are rebuilt before the path is handed back.
        """
        conn_key = _ssh_connection_key(ssh_info)
        tunnel_key = _forward_tunnel_key(ssh_info, remote_host, remote_port)

        # Checked before waiting for the host's turn too, so a request for a
        # tunnel that is already up never waits behind another tunnel's setup.
        with self._lock:
            live_path = self._live_tunnel_path_locked(tunnel_key)
            if live_path is not None and not self._has_tunnel_outlived_a_suspension(tunnel_key):
                return live_path

        with self._host_setup(ssh_info) as ticket:
            with self._lock:
                live_path = self._live_tunnel_path_locked(tunnel_key)
                is_live_tunnel_stale = self._has_tunnel_outlived_a_suspension(tunnel_key)
            if live_path is not None:
                # The loop captured its transport, so the connection alone cannot be retired.
                if not is_live_tunnel_stale:
                    return live_path
                logger.info(
                    "Rebuilding the tunnel to {}:{} through {}: it was established before this machine "
                    "suspended, so its SSH connection is half-open whatever the transport reports",
                    remote_host,
                    remote_port,
                    conn_key,
                )
                self._retire_tunnel(tunnel_key)

            client, established_at = self._get_or_create_connection(ticket)
            transport = _ssh_connection_transport(client)
            stop_event = threading.Event()
            on_transport_failure = _TransportFailureHandler(
                manager=self,
                conn_key=conn_key,
                client=client,
                stop_event=stop_event,
            )
            on_backend_refused = _BackendRefusalHandler(manager=self, tunnel_key=tunnel_key)

            # Use a short hash of tunnel_key for the filename. Encoding the full
            # tunnel_key produces paths that can exceed AF_UNIX's 104-byte
            # sun_path limit on macOS, especially with long hostnames or IPv6
            # addresses. 12 hex chars (48 bits) is ample to avoid collisions
            # between tunnels within a single manager instance.
            tunnel_id = hashlib.blake2b(tunnel_key.encode(), digest_size=6).hexdigest()
            # Tagged LOCAL_SETUP for the same reason the listener below is: the
            # SSH connection above already answered, so a directory that cannot
            # be created or a stale socket file that cannot be removed is this
            # device's own end failing, and says nothing about the agent's host.
            # Bound under the lock, so :meth:`cleanup` cannot be removing the
            # directory while the socket file appears in it.
            with self._lock:
                try:
                    socket_path = self._get_tmpdir() / f"t-{tunnel_id}.sock"
                    if socket_path.exists():
                        socket_path.unlink()
                except OSError as e:
                    raise SSHTunnelError(
                        f"Could not prepare the tunnel socket directory: {e}", SSHTunnelPhase.LOCAL_SETUP
                    ) from e

                # Bound and listening before the path is handed back, so a caller
                # that connects immediately cannot land in the window between the
                # socket file appearing (at bind) and the listen that makes it
                # connectable -- where the dial is refused.
                server = _create_tunnel_listener(socket_path)
            thread = threading.Thread(
                target=_tunnel_accept_loop,
                args=(
                    server,
                    socket_path,
                    transport,
                    remote_host,
                    remote_port,
                    self._shutdown_event,
                    stop_event,
                    on_transport_failure,
                    on_backend_refused,
                ),
                daemon=True,
                name=f"ssh-tunnel-{tunnel_key}",
            )
            thread.start()

            with self._lock:
                # A tunnel finished after :meth:`cleanup` emptied the maps is not
                # recorded into them; its accept loop exits on the shutdown event.
                is_shut_down = self._shutdown_event.is_set()
                if not is_shut_down:
                    self._tunnel_socket_paths[tunnel_key] = socket_path
                    self._tunnel_threads[tunnel_key] = thread
                    self._tunnel_stop_events[tunnel_key] = stop_event
                    # Copied from the connection just handed over, so a tunnel built on a
                    # reused connection inherits that connection's age instead of looking
                    # as new as the request that built it. A connection with no stamp
                    # leaves the tunnel unstamped, which reads as no evidence.
                    if established_at is None:
                        self._tunnel_connection_established_at.pop(tunnel_key, None)
                    else:
                        self._tunnel_connection_established_at[tunnel_key] = established_at
            if is_shut_down:
                raise _shutdown_error(f"while setting up the tunnel {tunnel_key}")
            return socket_path

    def _live_tunnel_path_locked(self, tunnel_key: str) -> Path | None:
        """The socket path of ``tunnel_key``'s tunnel, if its accept loop is still running.

        Must hold ``self._lock``.
        """
        path = self._tunnel_socket_paths.get(tunnel_key)
        thread = self._tunnel_threads.get(tunnel_key)
        if path is None or thread is None or not thread.is_alive():
            return None
        return path

    def _is_reverse_tunnel_transport_alive_locked(self, tunnel_key: tuple[str, int]) -> bool:
        """Whether ``tunnel_key``'s port forward is still on a live transport.

        Must hold ``self._lock``.

        Asked of the client the forward was registered on, not whatever is cached
        under the host key now: a connection rebuilt under a live reverse tunnel
        carries none of the old forwards. A suspension is checked separately
        because it leaves the same client in place, still reporting active;
        without it a reverse tunnel on a host nobody is browsing would never be
        repaired after a sleep.
        """
        conn_key, _local_port = tunnel_key
        client = self._connections.get(conn_key)
        if client is None or client is not self._reverse_tunnel_clients.get(tunnel_key):
            return False
        if self._has_connection_outlived_a_suspension(conn_key):
            return False
        return _ssh_connection_is_active(client)

    def _reverse_forward_dispatcher_locked(
        self, conn_key: str, client: paramiko.SSHClient
    ) -> "_ReverseForwardDispatcher":
        """The dispatcher of ``client``'s reverse forwards, made on the first forward of the connection.

        Must hold ``self._lock``.

        Raises once :meth:`cleanup` has started, rather than record a
        dispatcher into the map it has emptied and go on to ask the host for a
        port forward.
        """
        if self._shutdown_event.is_set():
            raise _shutdown_error(f"while setting up the reverse tunnel to {conn_key}")
        held = self._reverse_forward_dispatchers.get(conn_key)
        if held is not None and held[0] is client:
            return held[1]
        dispatcher = _ReverseForwardDispatcher(shutdown_event=self._shutdown_event)
        self._reverse_forward_dispatchers[conn_key] = (client, dispatcher)
        return dispatcher

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        """Set up a reverse port forward so the remote host can reach the local server.

        Asks the remote sshd to listen on ``remote_port`` (0 = dynamically
        assigned, the default) and forward connections back to
        ``127.0.0.1:local_port`` on the local machine. Returns the port the
        remote sshd actually bound (equal to ``remote_port`` when it is
        non-zero, or the dynamically assigned port when it is 0).

        Reuses an existing tunnel identified by the ``(conn_key, local_port)``
        key so that multiple callers targeting the same local service share a
        single tunnel. Different ``local_port``s on the same SSH host produce
        independent tunnels.

        Concurrent calls for the same host take turns (see :meth:`_host_setup`)
        to prevent establishing duplicate reverse tunnels.

        ``agent_id`` (optional) tags the resulting ``ReverseTunnelInfo`` with
        the owning agent's stringified ID so callers can later ask the manager
        to tear down all tunnels belonging to a destroyed agent via
        :meth:`remove_reverse_tunnels_for_agent`. Pass ``None`` (the default)
        when the tunnel is not associated with a specific agent.
        """
        conn_key = _ssh_connection_key(ssh_info)
        tunnel_key = (conn_key, local_port)
        # Checked before waiting for the host's turn too, so a request for a
        # tunnel that is already up never waits behind another tunnel's setup.
        with self._lock:
            live_remote_port = self._live_reverse_tunnel_remote_port_locked(tunnel_key)
        if live_remote_port is not None:
            return live_remote_port

        with self._host_setup(ssh_info) as ticket:
            with self._lock:
                live_remote_port = self._live_reverse_tunnel_remote_port_locked(tunnel_key)
            if live_remote_port is not None:
                return live_remote_port

            client, _established_at = self._get_or_create_connection(ticket)
            transport = _ssh_connection_transport(client)
            with self._lock:
                dispatcher = self._reverse_forward_dispatcher_locked(conn_key, client)

            # A fixed remote port is routed before sshd is asked to bind it, so
            # that on an SSH connection that forwards another port already, a
            # connection made the moment this one is bound finds its local port.
            # paramiko refuses one made that early on a first forward.
            is_route_added_ahead = remote_port != 0 and dispatcher.add_route_if_absent(remote_port, local_port)
            try:
                assigned_remote_port = transport.request_port_forward("127.0.0.1", remote_port, handler=dispatcher)
            # A transport whose peer has just hung up raises a bare ``EOFError`` here.
            except EOFError as e:
                if is_route_added_ahead:
                    dispatcher.forget_route(remote_port)
                raise SSHTunnelError(
                    f"SSH host {conn_key} closed the connection while setting up the reverse tunnel",
                    SSHTunnelPhase.HOST_CONNECT,
                ) from e
            except paramiko.SSHException:
                if is_route_added_ahead:
                    dispatcher.forget_route(remote_port)
                raise
            dispatcher.set_route(assigned_remote_port, local_port)
            logger.info(
                "Reverse tunnel established: remote 127.0.0.1:{} -> local 127.0.0.1:{}",
                assigned_remote_port,
                local_port,
            )

            tunnel_info = ReverseTunnelInfo(
                ssh_info=ssh_info,
                local_port=local_port,
                remote_port=assigned_remote_port,
                requested_remote_port=remote_port,
                agent_id=agent_id,
            )
            with self._lock:
                # A tunnel finished after :meth:`cleanup` emptied the maps is not
                # recorded into them; cleanup closes the connection it is on.
                is_shut_down = self._shutdown_event.is_set()
                if not is_shut_down:
                    self._reverse_tunnels[tunnel_key] = tunnel_info
                    self._reverse_tunnel_clients[tunnel_key] = client
                    # Successful setup clears any prior failure bookkeeping so the
                    # next health-check tick treats the tunnel as healthy.
                    self._failure_state.pop(tunnel_key, None)
            if is_shut_down:
                raise _shutdown_error(f"while setting up the reverse tunnel to {conn_key}")

            return assigned_remote_port

    def _live_reverse_tunnel_remote_port_locked(self, tunnel_key: tuple[str, int]) -> int | None:
        """The remote port of ``tunnel_key``'s reverse tunnel, if its forward is still on a live transport.

        Must hold ``self._lock``.
        """
        existing = self._reverse_tunnels.get(tunnel_key)
        if existing is None or not self._is_reverse_tunnel_transport_alive_locked(tunnel_key):
            return None
        return existing.remote_port

    def start_reverse_tunnel_health_check(self) -> None:
        """Start a background thread that checks reverse tunnels every 30 seconds."""
        if self._health_check_thread is not None:
            return
        self._health_check_thread = threading.Thread(
            target=self._reverse_tunnel_health_check_loop,
            daemon=True,
            name="reverse-tunnel-health-check",
        )
        self._health_check_thread.start()

    def _check_and_repair_tunnels(self) -> None:
        """Check all reverse tunnels and re-establish any that are broken.

        Called once per health-check iteration. Broken tunnels are
        re-established with the same originally-requested remote port (so
        any in-container env var naming the tunnel URL keeps pointing at a
        working endpoint). After a successful repair each registered
        ``on_tunnel_repaired`` callback is fired with the new
        ``ReverseTunnelInfo`` so consumers (e.g. the plugin's
        ``ReverseTunnelHandler``) can emit a fresh envelope event.

        Failed repair attempts back off exponentially (per tunnel, capped at
        ``_REVERSE_TUNNEL_BACKOFF_CAP_SECONDS``) so the manager does not pay
        for a fresh paramiko handshake against a permanently-gone target on
        every 30s tick. The retry continues indefinitely so that a tunnel
        whose target is temporarily unreachable still recovers once the
        target comes back. A successful repair clears the backoff state.
        """
        with self._lock:
            tunnels = dict(self._reverse_tunnels)
            callbacks = list(self._on_tunnel_repaired_callbacks)

        now = time.monotonic()
        for tunnel_key, tunnel_info in tunnels.items():
            # :meth:`cleanup` waits on this thread for a bounded time only.
            if self._shutdown_event.is_set():
                return
            conn_key, _local_port = tunnel_key
            with self._lock:
                is_alive = self._is_reverse_tunnel_transport_alive_locked(tunnel_key)
                failure_state = self._failure_state.get(tunnel_key)

            if is_alive:
                # This tunnel's forward is still on the transport it was
                # registered on, so a failure recorded for it earlier is stale:
                # ``setup_reverse_tunnel`` clears failure_state only for the
                # tunnel_key it set up, and leaving it here would make this
                # tunnel's next failure back off from the cap instead of zero.
                if failure_state is not None:
                    with self._lock:
                        self._failure_state.pop(tunnel_key, None)
                continue

            if failure_state is not None and failure_state.next_attempt_at > now:
                # Still inside the backoff window from the last failure;
                # skip this tick to avoid hammering a dead target.
                continue

            logger.info(
                "Reverse tunnel to {} (local {}) is broken, re-establishing...",
                conn_key,
                tunnel_info.local_port,
            )
            try:
                new_remote_port = self.setup_reverse_tunnel(
                    ssh_info=tunnel_info.ssh_info,
                    local_port=tunnel_info.local_port,
                    remote_port=tunnel_info.requested_remote_port,
                    agent_id=tunnel_info.agent_id,
                )
                logger.info(
                    "Reverse tunnel re-established to {} (local {}) on remote port {}",
                    conn_key,
                    tunnel_info.local_port,
                    new_remote_port,
                )
                with self._lock:
                    repaired_info = self._reverse_tunnels.get(tunnel_key)
                if repaired_info is not None:
                    for callback in callbacks:
                        try:
                            callback(repaired_info)
                        except (OSError, RuntimeError) as e:
                            logger.warning("Tunnel-repaired callback failed: {}", e)
            except (paramiko.SSHException, OSError, SSHTunnelError) as e:
                if self._shutdown_event.is_set():
                    return
                self._record_repair_failure(tunnel_key, conn_key, tunnel_info, e)

    def _record_repair_failure(
        self,
        tunnel_key: tuple[str, int],
        conn_key: str,
        tunnel_info: ReverseTunnelInfo,
        error: Exception,
    ) -> None:
        """Record backoff state after a failed repair (the retry itself is
        driven from :meth:`_check_and_repair_tunnels`).

        Split out for readability; the only caller is the ``except`` arm of
        the repair loop, which catches ``paramiko.SSHException``,
        ``OSError``, and our own ``SSHTunnelError``. The retry continues
        forever -- the backoff is capped at
        ``_REVERSE_TUNNEL_BACKOFF_CAP_SECONDS`` so a permanently-gone target
        only costs one paramiko handshake every five minutes, but a target
        that comes back online still gets repaired.

        Once the exponential schedule has reached the cap, the failure
        counter stops incrementing. Otherwise a tunnel that fails forever
        would compute an ever-growing ``2 ** failures`` per tick (e.g.
        ~30K-digit bigints after a year of one-failure-per-five-minutes)
        before clamping it back down to the cap, which is wasted work.
        """
        with self._lock:
            failure_state = self._failure_state.get(tunnel_key)
            if failure_state is None:
                failure_state = _TunnelFailureState()
                self._failure_state[tunnel_key] = failure_state
            # Stop incrementing once the exponential schedule has already
            # reached the cap; further increments would just keep
            # recomputing larger ``2 ** failures`` values that immediately
            # get clamped back down.
            if 2**failure_state.consecutive_failures < _REVERSE_TUNNEL_BACKOFF_CAP_SECONDS:
                failure_state.consecutive_failures += 1
            backoff_seconds = min(float(2**failure_state.consecutive_failures), _REVERSE_TUNNEL_BACKOFF_CAP_SECONDS)
            failure_state.next_attempt_at = time.monotonic() + backoff_seconds
            failures = failure_state.consecutive_failures

        logger.warning(
            "Failed to re-establish reverse tunnel to {} (local {}): {} (failure {}, backoff {:.0f}s)",
            conn_key,
            tunnel_info.local_port,
            error,
            failures,
            backoff_seconds,
        )

    def remove_reverse_tunnel(self, ssh_info: RemoteSSHInfo, local_port: int) -> bool:
        """Tear down the one reverse tunnel to ``ssh_info``'s endpoint forwarding ``local_port``, if any.

        The exact inverse of :meth:`setup_reverse_tunnel`: the tunnel is
        identified by the same ``(host:port, local_port)`` key, so only the
        tunnel to this endpoint is dropped. Tunnels sharing the same
        ``agent_id`` tag but targeting other endpoints are untouched -- use
        :meth:`remove_reverse_tunnels_for_agent` to drop everything an agent
        owns. Returns whether a tunnel existed and was removed.
        """
        tunnel_key = (_ssh_connection_key(ssh_info), local_port)
        return self._drop_tunnel_keys((tunnel_key,)) == 1

    def remove_reverse_tunnels_for_agent(self, agent_id: str) -> int:
        """Tear down every reverse tunnel associated with ``agent_id``.

        Cancels each matching port forward on the underlying SSH transport,
        drops the tunnel from the registry, and clears any backoff
        bookkeeping. If the SSH client for a given host has no remaining
        tunnels (forward or reverse, recorded or still being set up) after
        removal, that client is closed too -- otherwise its paramiko
        transport thread would keep polling forever even though no live
        reverse tunnel uses it.

        Returns the number of tunnels removed. Safe to call when no tunnel
        for ``agent_id`` exists (returns ``0``).
        """
        with self._lock:
            keys = [tunnel_key for tunnel_key, info in self._reverse_tunnels.items() if info.agent_id == agent_id]
        return self._drop_tunnel_keys(tuple(keys))

    def _drop_tunnel_keys(self, tunnel_keys: tuple[tuple[str, int], ...]) -> int:
        """Internal shared cleanup used by :meth:`remove_reverse_tunnel` and
        :meth:`remove_reverse_tunnels_for_agent`.

        A key with no registered tunnel is skipped, so callers may pass keys
        that might not exist.

        For each ``(conn_key, local_port)`` in ``tunnel_keys``: cancel its
        reverse port forward (best-effort -- the transport may already be
        dead), drop it from ``_reverse_tunnels``, drop its backoff entry.
        For each conn_key whose last *reverse* tunnel is being removed AND
        which has no other tunnel (forward or reverse) recorded or being set
        up, close and forget the SSH client so its transport thread exits.
        (Every tunnel to a host goes through the same SSH client, so it must
        not be closed out from under one that is live or still being built,
        even if no recorded reverse tunnel uses the host anymore.)
        """
        if not tunnel_keys:
            return 0

        with self._lock:
            removed_infos: list[tuple[tuple[str, int], ReverseTunnelInfo]] = []
            for tunnel_key in tunnel_keys:
                info = self._reverse_tunnels.pop(tunnel_key, None)
                self._reverse_tunnel_clients.pop(tunnel_key, None)
                self._failure_state.pop(tunnel_key, None)
                if info is not None:
                    removed_infos.append((tunnel_key, info))
            # A conn_key whose every remaining tunnel was just removed has
            # no further use for its SSH client *unless* another tunnel uses
            # it or is being set up over it. Pop it now so we can close it
            # outside the lock; the still-in-use checks are below.
            affected_conn_keys = {tunnel_key[0] for tunnel_key, _ in removed_infos}
            # A host with a setup slot has a tunnel being set up over it, which
            # may already hold the connection without being recorded.
            still_in_use_conn_keys = {
                *(tunnel_key[0] for tunnel_key in self._reverse_tunnels),
                *self._host_setup_slots,
            }
            # Forward-tunnel keys have the shape ``"<host>:<port>-><rhost>:<rport>"``;
            # the conn_key prefix tells us if any forward tunnel currently
            # uses the connection.
            forward_in_use_conn_keys = {
                tunnel_path.split("->", 1)[0] for tunnel_path in self._tunnel_socket_paths if "->" in tunnel_path
            }
            orphaned_conn_keys = affected_conn_keys - still_in_use_conn_keys - forward_in_use_conn_keys
            orphaned_clients: dict[str, paramiko.SSHClient] = {}
            for conn_key in orphaned_conn_keys:
                client = self._connections.pop(conn_key, None)
                self._connection_established_at.pop(conn_key, None)
                if client is not None:
                    orphaned_clients[conn_key] = client
            dispatchers = {
                conn_key: self._reverse_forward_dispatchers.get(conn_key) for conn_key in affected_conn_keys
            }
            for conn_key in orphaned_conn_keys:
                self._reverse_forward_dispatchers.pop(conn_key, None)
            # Snapshot remaining clients for shared-host tunnel cancellation
            # so we don't reach back into ``_connections`` after dropping the
            # lock (another thread could mutate the dict in the meantime).
            remaining_clients: dict[str, paramiko.SSHClient] = {
                conn_key: client for conn_key, client in self._connections.items() if conn_key in affected_conn_keys
            }

        for tunnel_key, info in removed_infos:
            conn_key, _local_port = tunnel_key
            client = orphaned_clients.get(conn_key) or remaining_clients.get(conn_key)
            # Forgotten before the cancel is sent: a tunnel set up on the same
            # remote port while the cancel is on its way routes the port anew,
            # and forgetting afterwards would take that route with it.
            held_dispatcher = dispatchers.get(conn_key)
            if held_dispatcher is not None and held_dispatcher[0] is client:
                held_dispatcher[1].forget_route(info.remote_port)
            # Best-effort cancel -- if the transport is already dead this is
            # a no-op. We still want to ask paramiko nicely first so an alive
            # remote sshd actually frees the bound port.
            if client is not None:
                try:
                    transport = client.get_transport()
                    if transport is not None and transport.is_active():
                        _cancel_reverse_forward(transport, info.remote_port)
                # ``EOFError``: what paramiko raises from the cancel's write when
                # the peer hung up under a transport still reporting active.
                except (paramiko.SSHException, EOFError, OSError) as e:
                    logger.trace("Error cancelling reverse port forward during removal: {}", e)

        for client in orphaned_clients.values():
            try:
                client.close()
            except (OSError, paramiko.SSHException) as e:
                logger.trace("Error closing orphaned SSH connection during removal: {}", e)

        return len(removed_infos)

    def add_on_tunnel_repaired_callback(self, callback: "Callable[[ReverseTunnelInfo], None]") -> None:
        """Register a callback fired once per successful repair of a broken tunnel.

        Used by the plugin's ``ReverseTunnelHandler`` to re-emit a
        ``reverse_tunnel_established`` envelope (with a possibly-new remote
        port) so consumers can rewire any URL files they own.
        """
        with self._lock:
            self._on_tunnel_repaired_callbacks.append(callback)

    def _reverse_tunnel_health_check_loop(self) -> None:
        """Periodically check reverse tunnels and re-establish broken ones."""
        while not self._shutdown_event.wait(timeout=_REVERSE_TUNNEL_HEALTH_CHECK_SECONDS):
            self._check_and_repair_tunnels()

    def cleanup(self) -> None:
        """Shut down all tunnels (forward and reverse) and SSH connections."""
        self._shutdown_event.set()

        # Wait for health check thread
        if self._health_check_thread is not None:
            self._health_check_thread.join(timeout=5.0)
            self._health_check_thread = None

        # Read and emptied under the lock, since a tunnel being set up can be
        # writing these maps right up until it sees the shutdown event. Joins,
        # cancels and closes happen outside it: each can wait on a peer.
        with self._lock:
            tunnel_threads = tuple(self._tunnel_threads.values())
        for thread in tunnel_threads:
            thread.join(timeout=5.0)

        with self._lock:
            reverse_forwards = tuple(
                (self._connections.get(conn_key), tunnel_info.remote_port)
                for (conn_key, _local_port), tunnel_info in self._reverse_tunnels.items()
            )
            self._reverse_tunnels.clear()
            self._reverse_tunnel_clients.clear()
            self._reverse_forward_dispatchers.clear()
            self._failure_state.clear()
        # Cancel reverse port forwards. Attempt the cancel unconditionally
        # (best-effort) instead of skipping it when the connection looks
        # inactive: a half-dead transport that paramiko has not yet noticed
        # would otherwise leave the remote sshd's forwarded listener bound,
        # orphaning the port across restarts.
        for client, remote_port in reverse_forwards:
            if client is None:
                continue
            try:
                transport = client.get_transport()
                if transport is not None:
                    _cancel_reverse_forward(transport, remote_port)
            except (paramiko.SSHException, EOFError, OSError) as e:
                logger.trace("Error cancelling reverse port forward: {}", e)
        # Safe to drop only here, where every tunnel is being retired: a probe
        # armed against a live tunnel compares two readings of its own, and
        # resetting under one would read a later refusal as no refusal at all.
        with self._backend_refusal_lock:
            self._backend_refusal_counts.clear()

        # Emptied under the lock, because a relay thread whose channel open is
        # still in flight outlives the accept loops joined above and invalidates
        # against this dict. Closing happens outside the lock: closing a wedged
        # transport can itself block.
        with self._lock:
            clients = tuple(self._connections.values())
            self._connections.clear()
            self._connection_established_at.clear()
            self._tunnel_socket_paths.clear()
            self._tunnel_threads.clear()
            self._tunnel_stop_events.clear()
            self._tunnel_connection_established_at.clear()
            tmpdir = self._tmpdir
            self._tmpdir = None
        for client in clients:
            try:
                client.close()
            except (OSError, paramiko.SSHException) as e:
                logger.trace("Error closing SSH connection during cleanup: {}", e)

        if tmpdir is not None:
            try:
                tmpdir.cleanup()
            except OSError as e:
                logger.trace("Error cleaning up tunnel tmpdir: {}", e)


def _is_user_config_host(ssh_info: RemoteSSHInfo) -> bool:
    """True when the producer supplied no key of its own (``Path("")`` coerces to ``Path(".")``)."""
    return str(ssh_info.key_path) == "."


def _resolve_known_hosts_path(ssh_info: RemoteSSHInfo) -> Path | None:
    """Pick the known_hosts file to verify the host key against, or None when no candidate exists.

    The explicitly-supplied path wins when it exists on disk. A supplied path
    that is missing falls back to the key-sibling rather than failing: a stale
    producer path must never break a connection the sibling convention would
    have allowed. A host with no producer-owned key at all (an empty
    ``key_path``: mngr defers its credentials to the user's own SSH setup, e.g.
    a ``DOCKER_HOST=ssh://...`` outer host) is verified against the user's own
    ``~/.ssh/known_hosts`` -- the pinned-key source that credential-deferral
    convention implies (resolved via ``$HOME``, matching the pyinfra-based
    consumers of the same hosts).
    """
    if ssh_info.known_hosts_path is not None and ssh_info.known_hosts_path.exists():
        return ssh_info.known_hosts_path
    if _is_user_config_host(ssh_info):
        user_known_hosts_path = Path.home() / ".ssh" / "known_hosts"
        if user_known_hosts_path.exists():
            return user_known_hosts_path
        return None
    # CLEANUP: drop this key-sibling fallback (and the sibling branch of the
    # error message in _create_ssh_client) once every supported producer of
    # SSH info events/snapshots emits the explicit known_hosts_path field.
    sibling_path = ssh_info.key_path.parent / "known_hosts"
    if sibling_path.exists():
        return sibling_path
    return None


def _load_private_key(key_path: Path) -> paramiko.PKey | None:
    """Load the key this device authenticates with, or None when only the user's own SSH setup can use it.

    A passphrase-protected key gives None: mngr has no passphrase for it, but an
    ssh-agent holding it can still authenticate. Any other key that will not
    load is a misconfiguration of this device, so it raises ``SSHTunnelError``
    tagged ``LOCAL_SETUP`` rather than falling back.
    """
    try:
        return load_ssh_private_key_file(key_path)
    except SSHPrivateKeyEncryptedError as e:
        logger.warning("Authenticating with the user's own SSH setup instead of the configured key: {}", e)
        return None
    except SSHPrivateKeyError as e:
        raise SSHTunnelError(str(e), SSHTunnelPhase.LOCAL_SETUP) from e


@pure
def _is_compression_worthwhile_for_host(host: str) -> bool:
    """Whether an SSH connection to ``host`` should ask for zlib compression.

    Pages an agent's services serve are mostly uncompressed text, and over a WAN link
    the bytes cost far more than the CPU to compress them. A loopback host, such
    as a local VM or container reached through a forwarded port, has no such
    link to save. Decided on the spelling alone, without resolving the name, so
    it never blocks.
    """
    if host.lower() == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _create_ssh_client(ssh_info: RemoteSSHInfo, is_compressed: bool) -> paramiko.SSHClient:
    """Create a paramiko SSH connection to the given host.

    ``is_compressed`` asks the server for zlib compression on every channel of
    the connection; a server that does not offer it falls back to none, so it
    never makes the connection fail.

    Prefers the explicitly-supplied known_hosts path, falling back to the file
    next to the SSH key (the long-standing "mngr stores it next to the key"
    convention). A missing known_hosts file in both places is an error: falling
    back to trust-on-first-use would silently pin whatever key an interposer
    presents, defeating strict host-key checking everywhere else.

    Raises ``SSHTunnelError`` tagged ``LOCAL_SETUP`` when either piece of trust
    material this device is supposed to hold -- the known_hosts file or the
    private key -- is not on disk, or when the key is on disk but will not
    load. All of it is checked before connecting, which is what earns it that
    phase: paramiko would otherwise report a missing key only during
    authentication, after the host has answered, where it is indistinguishable
    from the host rejecting us and would be read as the host's fault. A key
    that is present but no longer accepted (rotated out) cannot be told from a
    rejection without asking the host, so it is left as paramiko's
    ``AuthenticationException`` and never tagged ``LOCAL_SETUP``.

    A host that hangs up mid-handshake also raises ``SSHTunnelError`` tagged
    ``HOST_CONNECT``: paramiko reports it as a bare ``EOFError``, which is
    neither an ``SSHException`` nor an ``OSError``.

    The one exception to the key check is a credential-deferring host (no
    producer-owned key at all): its authentication material is the user's own
    SSH setup, so only the known_hosts check applies to it. A key that needs a
    passphrase is left to that same setup (see ``_load_private_key``).
    """
    client = paramiko.SSHClient()

    # A host record with no key at all reaches here as ``Path("")``, which
    # pathlib normalises to ``.``: that is the deliberate credential-deferral
    # sentinel (e.g. a ``DOCKER_HOST=ssh://...`` outer host), NOT missing
    # material -- paramiko's default lookup chain supplies the key for it, so
    # the missing-key refusal below must not fire.
    is_user_config_host = _is_user_config_host(ssh_info)
    # ``is_file`` rather than ``exists``: a stale record could name a directory,
    # which ``exists()`` reports as present.
    if not is_user_config_host and not ssh_info.key_path.is_file():
        raise SSHTunnelError(
            f"No SSH key file at {ssh_info.key_path}; this device is missing the material to authenticate with",
            SSHTunnelPhase.LOCAL_SETUP,
        )

    known_hosts_path = _resolve_known_hosts_path(ssh_info)
    if known_hosts_path is None:
        fallback_path = (
            Path.home() / ".ssh" / "known_hosts" if is_user_config_host else ssh_info.key_path.parent / "known_hosts"
        )
        # Deduplicated because the two candidates routinely coincide: a producer
        # that stores known_hosts beside the key and also names it explicitly
        # (the docker provider does both) would otherwise have this read "at X or
        # X" -- verbatim, in the details the device-side recovery card expands.
        checked_paths = (
            f"{ssh_info.known_hosts_path} or {fallback_path}"
            if ssh_info.known_hosts_path is not None and ssh_info.known_hosts_path != fallback_path
            else fallback_path
        )
        raise SSHTunnelError(
            f"No known_hosts file at {checked_paths}; refusing to connect without a pinned host key",
            SSHTunnelPhase.LOCAL_SETUP,
        )
    client.load_host_keys(str(known_hosts_path))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())

    # A host with a key of its own is authenticated with that key alone: it is
    # the only one the host is expected to accept, and also offering the agent's
    # keys and ``~/.ssh/id_*`` would let one of their failures be the one
    # paramiko reports. Without a key mngr can load, paramiko's default lookup
    # chain is the only credential there is.
    private_key = None if is_user_config_host else _load_private_key(ssh_info.key_path)
    is_ambient_authentication_used = private_key is None
    is_connected = False
    try:
        client.connect(
            hostname=ssh_info.host,
            port=ssh_info.port,
            username=ssh_info.user,
            pkey=private_key,
            allow_agent=is_ambient_authentication_used,
            look_for_keys=is_ambient_authentication_used,
            timeout=10.0,
            compress=is_compressed,
        )
        is_connected = True
    except paramiko.SSHException as e:
        if _was_rejected_during_authentication(client, e):
            _log_authentication_failure(ssh_info, private_key, e)
        raise
    except EOFError as e:
        raise SSHTunnelError(
            f"SSH host {ssh_info.host}:{ssh_info.port} closed the connection during the handshake",
            SSHTunnelPhase.HOST_CONNECT,
        ) from e
    finally:
        # paramiko starts the transport's thread before it checks the host key or
        # authenticates, and leaves it running when ``connect`` fails; nothing else
        # references this client.
        if not is_connected:
            client.close()

    # Send periodic keepalives so an idle reverse tunnel is not reaped for
    # inactivity, which would leave the remote sshd's forwarded listener bound
    # and orphan the remote port across restarts. See
    # ``_SSH_KEEPALIVE_INTERVAL_SECONDS`` for why they do not detect a dead peer.
    transport = client.get_transport()
    if transport is not None:
        transport.set_keepalive(_SSH_KEEPALIVE_INTERVAL_SECONDS)

    return client


def _was_rejected_during_authentication(client: paramiko.SSHClient, error: paramiko.SSHException) -> bool:
    """Whether ``connect`` failed in the authentication phase, after offering credentials the server did not accept.

    paramiko raises only the last failure among the credentials it tried, so
    when it falls back to the user's own keys the error can be one of their
    load errors (a passphrase-protected ``~/.ssh/id_*``, say) rather than an
    ``AuthenticationException``. An authentication attempt on a transport that
    is still unauthenticated identifies the rejection either way.
    """
    if isinstance(error, paramiko.AuthenticationException):
        return True
    transport = client.get_transport()
    return transport is not None and transport.auth_handler is not None and not transport.is_authenticated()


def _log_authentication_failure(
    ssh_info: RemoteSSHInfo, offered_key: paramiko.PKey | None, error: paramiko.SSHException
) -> None:
    """Record what this device offered to an sshd that would not authenticate it.

    A rejection persists across cycles for very different reasons: the host no
    longer authorizes the key we hold (compare the fingerprint with the one the
    host was last configured with), this device holds only the provider-wide
    key for a host that admits its own per-host key, the connection info is
    stale (the user or port), or the host defers to the user's own SSH setup,
    which may not exist for this process. The outcome also distinguishes a
    refusal from a server that never answered.
    Only identifiers are logged, never the key path, which can embed a username.

    Worded so Sentry's default scrubber leaves it alone: it blanks any whole
    string containing ``auth``, ``credentials`` and similar plain substrings
    (see ``submit_manual_bug_report``), which is why paramiko's own exception
    message and class name are not quoted.
    """
    allowed_types = error.allowed_types if isinstance(error, paramiko.BadAuthenticationType) else None
    logger.warning(
        "SSH login as {} on port {} failed: {}; offered {}; login methods the server allows: {}",
        ssh_info.user,
        ssh_info.port,
        _describe_login_failure(error),
        _describe_offered_key(ssh_info, offered_key),
        "not reported" if allowed_types is None else ", ".join(allowed_types),
    )


def _describe_login_failure(error: paramiko.SSHException) -> str:
    """What paramiko's final exception says happened, in words that survive Sentry's scrubber."""
    if isinstance(error, paramiko.BadAuthenticationType):
        return "the server does not accept public-key logins"
    if is_ssh_auth_timeout(error):
        return "the server did not answer the login in time"
    # Raised for an encrypted key file before anything is sent to the server.
    if isinstance(error, paramiko.PasswordRequiredException):
        return "the last key offered is encrypted and no passphrase was given"
    if isinstance(error, paramiko.AuthenticationException):
        return "the server rejected the last key offered"
    # One of the user's own keys that paramiko could not load, after an earlier
    # key was rejected (see ``_was_rejected_during_authentication``).
    return f"the last key attempt raised {type(error).__name__}"


def _describe_offered_key(ssh_info: RemoteSSHInfo, offered_key: paramiko.PKey | None) -> str:
    """Which key this device offered: its source, fingerprint and file modification time, or what it offered instead.

    The source says whether the producer handed over a host's own per-host key
    or the provider-wide fallback key, which a host created with a per-host key
    elsewhere does not admit. It is inferred from where the key file sits
    (``is_per_host_key_path``), so a key outside any provider's key dir reads as
    provider-wide.
    The fingerprint is in the same form ``log_client_key_configuration`` logs
    for the public key a host is configured with: a host configured from a
    ``.pub`` that no longer matches the private key shows up as two different
    fingerprints.
    """
    if offered_key is None:
        reason = (
            "a host with no key of its own"
            if _is_user_config_host(ssh_info)
            else "the configured key needs a passphrase"
        )
        return f"the user's own SSH setup ({reason}): {_describe_default_lookup_keys()}"
    source = "per-host key" if is_per_host_key_path(ssh_info.key_path) else "provider-wide key"
    try:
        modified_at = datetime.fromtimestamp(ssh_info.key_path.stat().st_mtime, tz=timezone.utc)
    except OSError as e:
        return f"{source} {offered_key.fingerprint} (file no longer readable: {type(e).__name__})"
    return f"{source} {offered_key.fingerprint} (file modified {modified_at.isoformat()})"


def _describe_default_lookup_keys() -> str:
    """The keys paramiko's default lookup offers as the user's own SSH setup, any of which can raise the final error.

    Mirrors ``paramiko.SSHClient._auth`` with ``allow_agent`` and
    ``look_for_keys`` on: every key the SSH agent holds, then each
    ``id_<type>`` file under ``~/.ssh`` and ``~/ssh``.
    """
    # ``Agent()`` lists the keys on construction; no agent running is no keys.
    try:
        agent = paramiko.Agent()
    # An agent that answered with something paramiko could not parse, or whose
    # socket failed mid-exchange.
    except (paramiko.SSHException, OSError) as e:
        agent_keys = f"agent keys that could not be listed ({type(e).__name__})"
    else:
        agent_keys = f"{len(agent.get_keys())} agent key(s)"
        agent.close()
    default_key_files = [
        f"~/{directory}/id_{key_type}"
        for key_type in ("rsa", "dsa", "ecdsa", "ed25519")
        for directory in (".ssh", "ssh")
        if (Path.home() / directory / f"id_{key_type}").is_file()
    ]
    return f"{agent_keys}, default key files [{', '.join(default_key_files) or 'none'}]"


def _create_short_path_tmpdir(prefix: str) -> tempfile.TemporaryDirectory[str]:
    """Create a temporary directory short enough to hold AF_UNIX socket paths.

    On macOS, $TMPDIR is a long per-user path under /var/folders/... that can
    push a socket path over ``_MAX_AF_UNIX_PATH_LENGTH`` on its own, so /tmp is
    used directly on Darwin.
    """
    base_dir = "/tmp" if sys.platform == "darwin" else None
    return tempfile.TemporaryDirectory(prefix=prefix, dir=base_dir)


def _create_tunnel_listener(socket_path: Path) -> socket.socket:
    """Create, bind, and listen on the tunnel's Unix domain socket.

    Done on the caller's thread rather than inside the accept loop so that the
    socket is connectable the moment the path is handed out, and so a bind
    failure raises here instead of surfacing on a background thread.

    Every failure here is ``LOCAL_SETUP``: this runs against the local socket
    table and the local filesystem only, so what it can report is that this
    device could not build its own end -- never anything about the agent's host.
    """
    try:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError as e:
        raise SSHTunnelError(f"Could not create tunnel socket {socket_path}: {e}", SSHTunnelPhase.LOCAL_SETUP) from e
    try:
        server.bind(str(socket_path))
    except OSError as e:
        server.close()
        raise SSHTunnelError(f"Could not bind tunnel socket {socket_path}: {e}", SSHTunnelPhase.LOCAL_SETUP) from e
    try:
        os.chmod(str(socket_path), 0o600)
        server.listen(_TUNNEL_LISTEN_BACKLOG)
        server.settimeout(_SHUTDOWN_POLL_SECONDS)
    except OSError as e:
        server.close()
        # The bind above created the socket file, and closing the socket does
        # not remove it. Only this arm may unlink: a path that failed to bind
        # is one we do not own.
        socket_path.unlink(missing_ok=True)
        raise SSHTunnelError(
            f"Could not listen on tunnel socket {socket_path}: {e}", SSHTunnelPhase.LOCAL_SETUP
        ) from e
    return server


class _TransportFailureHandler(FrozenModel):
    """Retires one tunnel and the SSH connection under it, when that connection stops answering.

    Retiring the loop is the half that triggers the rebuild: the next
    :meth:`SSHTunnelManager.get_tunnel_socket_path` finds a dead thread, and by
    then :meth:`SSHTunnelManager._get_or_create_connection` finds no cached
    client either, so both are established fresh.
    """

    # ``threading.Event`` is not pydantic-native, and ``FrozenModel`` disallows
    # arbitrary types by default.
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    manager: "SSHTunnelManager" = Field(description="Manager whose connection cache the dead client is dropped from")
    conn_key: str = Field(description="``host:port`` key of the connection being retired")
    client: paramiko.SSHClient = Field(description="The specific client to drop; a replacement is left alone")
    stop_event: threading.Event = Field(description="Per-tunnel flag that retires this tunnel's accept loop")

    def __call__(self) -> None:
        self.manager._invalidate_connection(self.conn_key, self.client)
        self.stop_event.set()


class _BackendRefusalHandler(FrozenModel):
    """Counts one tunnel's refused ``direct-tcpip`` opens, for a caller to read back.

    A refusal is only observable to the proxy as the tunnel socket closing under
    it, which is the same thing every other connect failure looks like. Counting
    it here is what lets the proxy tell the two apart -- see
    :meth:`SSHTunnelManager.get_backend_refusal_count`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    manager: "SSHTunnelManager" = Field(description="Manager holding the per-tunnel refusal counts")
    tunnel_key: str = Field(description="Key of the tunnel whose count this bumps")

    def __call__(self) -> None:
        self.manager._record_backend_refusal(self.tunnel_key)


def _is_transport_unusable(transport: paramiko.Transport, open_seconds: float) -> bool:
    """Whether a channel open that just failed means the SSH connection itself is unusable.

    The exception paramiko raises cannot answer this:
    ``Transport.saved_exception`` is a single slot shared by every in-flight
    open and reading it clears it, so out of a burst of refusals only the first
    waiter to wake sees the ``ChannelException``. The rest get a bare
    ``SSHException``, the same type a genuine transport failure raises.

    The transport answers it. sshd answering, refusal included, leaves the
    transport active and comes back within a single round trip. A peer that
    vanished either takes the transport down with it, or leaves it reporting
    active while the open runs out ``_CHANNEL_OPEN_TIMEOUT_SECONDS``.

    ``open_seconds`` must be the larger of the monotonic and wall-clock elapsed,
    because paramiko times the open on the wall clock. A machine that suspends
    with an open in flight resumes with the wall clock advanced by the whole
    sleep, so paramiko times out at once while the monotonic elapsed is still
    near zero.
    """
    return not transport.is_active() or open_seconds >= _CHANNEL_OPEN_TIMEOUT_SECONDS


def _open_and_relay(
    client_sock: socket.socket,
    transport: paramiko.Transport,
    remote_host: str,
    remote_port: int,
    on_transport_failure: Callable[[], None],
    on_backend_refused: Callable[[], None],
) -> None:
    """Open a direct-tcpip channel for one accepted connection, then relay it.

    Runs per connection rather than on the accept loop, because opening the
    channel is the step that blocks when the transport has silently died: doing
    it inline would queue every later connection behind the stuck one.

    A failed open is either the target port not listening -- a workspace still
    booting refuses every open until its service comes up -- or the SSH
    connection underneath having stopped answering. The two call for opposite
    responses, and :func:`_is_transport_unusable` is what tells them apart: the
    second retires the connection via ``on_transport_failure``, while the first
    reports the refusal via ``on_backend_refused``.

    That report is the only trace of the refusal a caller can see. All this
    function can do to the connection is close it, which reaches the proxy as an
    indistinguishable connect-time error -- so without the callback a reachable
    host with a dead service is indistinguishable from a host that is gone. It
    fires *before* the close, so a caller that reads the count after observing
    its own failure is guaranteed to see this one.

    ``EOFError`` is caught alongside paramiko's own exceptions because paramiko
    re-raises a bare one from an open that was in flight when the peer closed;
    it is neither an ``SSHException`` nor an ``OSError``.
    """
    started_at = time.monotonic()
    started_at_wall = time.time()
    try:
        channel = transport.open_channel(
            "direct-tcpip",
            (remote_host, remote_port),
            ("127.0.0.1", 0),
            timeout=_CHANNEL_OPEN_TIMEOUT_SECONDS,
        )
    except (paramiko.SSHException, EOFError, OSError) as e:
        open_seconds = max(time.monotonic() - started_at, time.time() - started_at_wall)
        if not _is_transport_unusable(transport, open_seconds):
            on_backend_refused()
            client_sock.close()
            logger.debug("Failed to open an SSH channel to {}:{}: {}", remote_host, remote_port, e)
            return
        client_sock.close()
        logger.warning(
            "Failed to open an SSH channel to {}:{} at the transport level; dropped the connection so "
            "the next request reconnects: {}",
            remote_host,
            remote_port,
            e,
        )
        on_transport_failure()
        return

    # Leave a trace of a degrading link before it starts tripping the hard bound.
    elapsed_seconds = time.monotonic() - started_at
    if elapsed_seconds > _CHANNEL_OPEN_SLOW_THRESHOLD_SECONDS:
        logger.debug(
            "Opened an SSH channel to {}:{} in {:.1f}s, far longer than a single round trip should take",
            remote_host,
            remote_port,
            elapsed_seconds,
        )

    relay_data(client_sock, channel)


def _tunnel_accept_loop(
    server: socket.socket,
    sock_path: Path,
    transport: paramiko.Transport,
    remote_host: str,
    remote_port: int,
    shutdown_event: threading.Event,
    stop_event: threading.Event,
    on_transport_failure: Callable[[], None],
    on_backend_refused: Callable[[], None],
) -> None:
    """Accept connections on an already-listening Unix socket and forward them via SSH.

    Takes ownership of ``server`` (built by :func:`_create_tunnel_listener`) and
    closes and unlinks it on exit. Each accepted connection is handed to its own
    thread, which opens the direct-tcpip channel and relays it.
    ``shutdown_event`` retires every tunnel (manager cleanup); ``stop_event``
    retires just this one, which is how a transport failure gets the tunnel
    rebuilt on the next request. ``on_backend_refused`` is passed straight to
    :func:`_open_and_relay`; see there for what it reports.
    """
    try:
        while not shutdown_event.is_set() and not stop_event.is_set():
            try:
                client_sock, _ = server.accept()
            except socket.timeout:
                continue
            except OSError as e:
                logger.warning("Accept loop socket error, stopping tunnel: {}", e)
                break

            threading.Thread(
                target=_open_and_relay,
                args=(
                    client_sock,
                    transport,
                    remote_host,
                    remote_port,
                    on_transport_failure,
                    on_backend_refused,
                ),
                daemon=True,
                name=f"ssh-relay-{remote_host}:{remote_port}",
            ).start()
    finally:
        # Unlinked before closing, so a late dial finds no socket file rather
        # than a refusing one: the server reads a refused dial as this device
        # turning the connection away, and a retired tunnel is not that.
        try:
            os.unlink(str(sock_path))
        except OSError as e:
            logger.trace("Error unlinking tunnel socket: {}", e)
        server.close()


def _cancel_reverse_forward(transport: paramiko.Transport, remote_port: int) -> None:
    """Ask the remote sshd to stop forwarding ``remote_port`` of its loopback.

    Sent as the global request itself, because ``Transport.cancel_port_forward``
    also drops the transport's one handler of forwarded channels, which stops
    every other reverse forward of the connection.
    """
    transport.global_request("cancel-tcpip-forward", ("127.0.0.1", remote_port), wait=True)


class _ReverseForwardDispatcher(MutableModel):
    """The handler of all of one connection's reverse forwards, which relays each inbound channel to its forward's local port.

    Paramiko keeps one handler for the ``forwarded-tcpip`` channels of a
    transport, and each ``Transport.request_port_forward`` replaces it. So every
    forward of a connection registers this same object, which tells them apart
    by the port the remote sshd bound, named by each channel.

    Paramiko calls it on the transport's own dispatch thread, so it only
    connects to loopback and hands the relaying to a thread of its own.
    """

    model_config = ConfigDict(frozen=False, extra="forbid", arbitrary_types_allowed=True)

    shutdown_event: threading.Event = Field(
        frozen=True, description="Shared shutdown flag; when set, newly arrived channels are closed without relaying"
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _local_port_by_remote_port: dict[int, int] = PrivateAttr(default_factory=dict)

    def set_route(self, remote_port: int, local_port: int) -> None:
        """Relay the channels of the forward bound on ``remote_port`` to ``127.0.0.1:local_port``."""
        with self._lock:
            self._local_port_by_remote_port[remote_port] = local_port

    def add_route_if_absent(self, remote_port: int, local_port: int) -> bool:
        """Route ``remote_port`` unless a forward already holds it, and say whether it was added."""
        with self._lock:
            if remote_port in self._local_port_by_remote_port:
                return False
            self._local_port_by_remote_port[remote_port] = local_port
            return True

    def forget_route(self, remote_port: int) -> None:
        with self._lock:
            self._local_port_by_remote_port.pop(remote_port, None)

    def __call__(
        self,
        channel: paramiko.Channel,
        _origin_addr: tuple[str, int],
        server_addr: tuple[str, int],
    ) -> None:
        if self.shutdown_event.is_set():
            _close_forwarded_channel(channel)
            return
        remote_port = server_addr[1]
        with self._lock:
            local_port = self._local_port_by_remote_port.get(remote_port)
        if local_port is None:
            logger.warning("No reverse tunnel is bound on remote port {}; closing its connection", remote_port)
            _close_forwarded_channel(channel)
            return
        local_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            local_sock.connect(("127.0.0.1", local_port))
        except OSError as e:
            logger.warning("Failed to connect to local port {} for reverse tunnel: {}", local_port, e)
            local_sock.close()
            _close_forwarded_channel(channel)
            return
        threading.Thread(
            target=relay_data,
            args=(local_sock, channel),
            daemon=True,
            name=f"reverse-relay-127.0.0.1:{local_port}",
        ).start()


def _close_forwarded_channel(channel: paramiko.Channel) -> None:
    try:
        channel.close()
    except (paramiko.SSHException, OSError) as e:
        logger.trace("Error closing a forwarded channel that is not relayed: {}", e)


def parse_url_host_port(url: str) -> tuple[str, int]:
    """Extract host and port from a URL.

    Returns (host, port) tuple. Defaults port to 80 for http:// and 443
    for https:// if not specified in the URL.
    """
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    # Normalize localhost to 127.0.0.1 to avoid IPv6 resolution issues.
    # SSH channels don't do dual-stack fallback like curl, so if the remote
    # resolves localhost to ::1 but the server only listens on 127.0.0.1,
    # the channel open fails.
    if host == "localhost":
        host = "127.0.0.1"
    if parsed.port is not None:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80
    return host, port
