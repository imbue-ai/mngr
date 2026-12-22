"""Unit tests for the shared :class:`SSHTunnelManager`.

These tests cover the surfaces that can be driven deterministically: the
URL-parsing helper, the data shapes, the repair / setup loops against fakes, and
the reverse-tunnel bookkeeping.

The direct-tcpip refusal classification at the bottom of this file runs an sshd
of its own on loopback. What it settles cannot be settled against a fake by
construction -- see the comment there.

The manager is the single SSH tunneling implementation in the monorepo:
``mngr forward --service`` uses its forward (direct-tcpip) path, and both
``mngr forward --reverse`` and ``mngr latchkey forward`` use its reverse
path. The agent_id-tagged setup and the
:meth:`remove_reverse_tunnels_for_agent` cleanup hook are there so the
latchkey supervisor can tear down all tunnels belonging to a destroyed
agent in one shot.
"""

import socket
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from typing import Self
from typing import cast

import paramiko
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from loguru import logger
from paramiko.common import AUTH_FAILED
from paramiko.common import AUTH_SUCCESSFUL
from paramiko.common import OPEN_FAILED_CONNECT_FAILED
from paramiko.common import OPEN_SUCCEEDED
from pydantic import PrivateAttr

from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.sentry.testing import find_sentry_scrubbed_substrings
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.imbue_common.testing import assert_model_is_frozen
from imbue.mngr.providers.ssh_utils import save_ssh_keypair
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_forward.primitives import ReverseTunnelSpec
from imbue.mngr_forward.relay import relay_data
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.ssh_tunnel import ReverseTunnelInfo
from imbue.mngr_forward.ssh_tunnel import SSHTunnelError
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.ssh_tunnel import SSHTunnelPhase
from imbue.mngr_forward.ssh_tunnel import _CHANNEL_OPEN_TIMEOUT_SECONDS
from imbue.mngr_forward.ssh_tunnel import _HostSetupSlot
from imbue.mngr_forward.ssh_tunnel import _HostSetupTicket
from imbue.mngr_forward.ssh_tunnel import _REVERSE_TUNNEL_BACKOFF_CAP_SECONDS
from imbue.mngr_forward.ssh_tunnel import _ReverseForwardDispatcher
from imbue.mngr_forward.ssh_tunnel import _TransportFailureHandler
from imbue.mngr_forward.ssh_tunnel import _create_short_path_tmpdir
from imbue.mngr_forward.ssh_tunnel import _create_ssh_client
from imbue.mngr_forward.ssh_tunnel import _create_tunnel_listener
from imbue.mngr_forward.ssh_tunnel import _is_compression_worthwhile_for_host
from imbue.mngr_forward.ssh_tunnel import _is_transport_unusable
from imbue.mngr_forward.ssh_tunnel import _load_private_key
from imbue.mngr_forward.ssh_tunnel import _log_authentication_failure
from imbue.mngr_forward.ssh_tunnel import _open_and_relay
from imbue.mngr_forward.ssh_tunnel import _resolve_known_hosts_path
from imbue.mngr_forward.ssh_tunnel import _tunnel_accept_loop
from imbue.mngr_forward.ssh_tunnel import parse_url_host_port

# How long a deliberately-stuck ``open_channel`` stays stuck. Must stay well
# clear of the window a test then waits for the *second* open: at equal values
# a serialized implementation could release the first open and still deliver
# the second in time, and the regression test would stop discriminating.
_BLOCKED_OPEN_HOLD_SECONDS: Final[float] = 30.0


class FakeChannelFromSocket:
    """Stub that wraps a real socket to provide a paramiko-Channel-like interface.

    Used in tests to simulate paramiko channels without requiring a real SSH connection.
    """

    _sock: socket.socket

    @classmethod
    def create(cls, sock: socket.socket) -> "FakeChannelFromSocket":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_sock", sock)
        return instance

    def sendall(self, data: bytes) -> None:
        self._sock.sendall(data)

    def recv(self, size: int) -> bytes:
        return self._sock.recv(size)

    def recv_ready(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        self._sock.close()


class FakeSSHTransport:
    """Minimal stub for paramiko.Transport that reports an active state.

    Keeps one handler of forwarded channels, as paramiko does: each
    ``request_port_forward`` replaces it, and ``cancel_port_forward`` drops it.
    ``deliver_forwarded_channel`` hands that handler a channel, the way paramiko
    does on its dispatch thread for each connection to a forwarded port.
    """

    _active: bool
    _port_forward_calls: list[tuple[str, int, object | None]]
    _cancel_port_forward_calls: list[tuple[str, int]]
    _assigned_remote_port: int
    _tcp_handler: Callable[[paramiko.Channel, tuple[str, int], tuple[str, int]], None] | None

    @classmethod
    def create(cls, active: bool = True, assigned_remote_port: int = 54321) -> Self:
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_active", active)
        object.__setattr__(instance, "_port_forward_calls", [])
        object.__setattr__(instance, "_cancel_port_forward_calls", [])
        object.__setattr__(instance, "_assigned_remote_port", assigned_remote_port)
        object.__setattr__(instance, "_tcp_handler", None)
        return instance

    def is_active(self) -> bool:
        return self._active

    def request_port_forward(
        self,
        address: str,
        port: int,
        handler: Callable[[paramiko.Channel, tuple[str, int], tuple[str, int]], None] | None = None,
    ) -> int:
        self._port_forward_calls.append((address, port, handler))
        object.__setattr__(self, "_tcp_handler", handler)
        return port if port != 0 else self._assigned_remote_port

    def cancel_port_forward(self, address: str, port: int) -> None:
        object.__setattr__(self, "_tcp_handler", None)
        self._cancel_port_forward_calls.append((address, port))

    def global_request(self, kind: str, data: tuple[str, int] | None = None, wait: bool = True) -> None:
        """Record a cancel sent as the global request itself, which leaves the handler in place."""
        if kind == "cancel-tcpip-forward" and data is not None:
            self._cancel_port_forward_calls.append(data)

    def deliver_forwarded_channel(self, channel: object, remote_port: int) -> bool:
        """Hand a connection to ``remote_port`` to the transport's handler; False when it holds none, as paramiko then rejects the channel."""
        if self._tcp_handler is None:
            return False
        self._tcp_handler(cast(paramiko.Channel, channel), ("10.0.0.1", 33333), ("127.0.0.1", remote_port))
        return True

    def set_active(self, active: bool) -> None:
        """Flip the reported liveness, standing in for a peer that went away mid-session."""
        object.__setattr__(self, "_active", active)

    def open_channel(
        self,
        kind: str,
        dest_addr: tuple[str, int] | None = None,
        src_addr: tuple[str, int] | None = None,
        window_size: int | None = None,
        max_packet_size: int | None = None,
        timeout: float | None = None,
    ) -> paramiko.Channel:
        """Refuse every open, the way sshd does for a target port nothing is listening on."""
        raise paramiko.ChannelException(2, "Connect failed")


class FakeSSHClient(paramiko.SSHClient):
    """Minimal paramiko.SSHClient subclass with a controllable transport for testing.

    Uses __new__ to bypass paramiko SSHClient initialization, injecting only
    the state needed for the methods under test.
    """

    _fake_transport: FakeSSHTransport

    @classmethod
    def create(cls, active: bool = True) -> "FakeSSHClient":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_fake_transport", FakeSSHTransport.create(active=active))
        return instance

    def get_transport(self) -> FakeSSHTransport:  # ty: ignore[incompatible-method-override]
        return self._fake_transport

    def close(self) -> None:
        pass


def _sample_ssh_info(tmp_path: Path) -> RemoteSSHInfo:
    return RemoteSSHInfo(
        user="root",
        host="192.0.2.1",
        port=22,
        key_path=tmp_path / "key",
    )


def _make_manager_with_fake_connection(
    ssh_info: RemoteSSHInfo,
    fake_client: FakeSSHClient,
) -> SSHTunnelManager:
    """Create an SSHTunnelManager with a pre-injected fake SSH connection."""
    manager = SSHTunnelManager()
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        manager._connections[conn_key] = fake_client
    return manager


def _register_reverse_tunnel(
    manager: SSHTunnelManager,
    tunnel_key: tuple[str, int],
    tunnel_info: ReverseTunnelInfo,
    client: FakeSSHClient,
) -> None:
    """Seed a reverse tunnel as ``setup_reverse_tunnel`` leaves one: cached, and registered on ``client``."""
    with manager._lock:
        manager._connections[tunnel_key[0]] = client
        manager._reverse_tunnels[tunnel_key] = tunnel_info
        manager._reverse_tunnel_clients[tunnel_key] = client


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://127.0.0.1:9100", ("127.0.0.1", 9100)),
        ("http://localhost:9100", ("127.0.0.1", 9100)),  # localhost normalized to v4
        ("http://example.com:8080/path", ("example.com", 8080)),
        ("http://example.com/path", ("example.com", 80)),  # default http port
        ("https://example.com/path", ("example.com", 443)),  # default https port
    ],
)
def test_parse_url_host_port(url: str, expected: tuple[str, int]) -> None:
    assert parse_url_host_port(url) == expected


def test_parse_url_host_port_localhost_normalization() -> None:
    """SSH channels don't dual-stack so we always normalize localhost to 127.0.0.1."""
    host, port = parse_url_host_port("http://localhost")
    assert host == "127.0.0.1"
    assert port == 80


def test_create_ssh_client_refuses_to_connect_without_a_known_hosts_file(tmp_path: Path) -> None:
    """A missing known_hosts file must be a hard error, never trust-on-first-use.

    Tagged ``LOCAL_SETUP``, and that is the load-bearing half: the raise happens
    before a packet is sent, so it is evidence about this device and nothing at
    all about the agent's host. A consumer reads the phase to decide whether to
    blame -- and restart -- the workspace, so tagging this one ``HOST_CONNECT``
    would blame a machine that was never contacted, with nothing else in the
    suite noticing.
    """
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=key_path)

    with pytest.raises(SSHTunnelError, match="known_hosts") as exc_info:
        _create_ssh_client(ssh_info, is_compressed=False)
    assert exc_info.value.phase is SSHTunnelPhase.LOCAL_SETUP


def test_create_ssh_client_refuses_to_connect_without_the_private_key(tmp_path: Path) -> None:
    """A key this device does not have must be caught before the host is asked.

    The plan's own #427 case names key material alongside known_hosts, and it is
    only device-side if it is checked here: paramiko opens the key during
    authentication, after the host has answered, where a missing file is
    indistinguishable from the host rejecting the key we offered -- so it would
    surface as CONNECT_ERROR and get a machine restarted over trust material
    that never left this laptop.
    """
    key_path = tmp_path / "ssh_key"
    (tmp_path / "known_hosts").write_text("")
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=key_path)

    with pytest.raises(SSHTunnelError, match="No SSH key") as exc_info:
        _create_ssh_client(ssh_info, is_compressed=False)
    assert exc_info.value.phase is SSHTunnelPhase.LOCAL_SETUP


def test_create_ssh_client_refuses_a_key_path_that_is_not_a_file(tmp_path: Path) -> None:
    """A producer-owned key path naming a directory is refused before connecting.

    An existence check would let a directory through to paramiko, which raises
    ``IsADirectoryError``: an ``OSError``, so it escapes the ``SSHException``
    arm of paramiko's key loop and arrives untagged, read as CONNECT_ERROR.
    That blames the workspace for a key this device never had. (A record with
    no key at all -- ``Path("")``, normalised to ``.`` -- is the
    credential-deferring case instead, covered by the tests below.)
    """
    (tmp_path / "known_hosts").write_text("")

    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=tmp_path)
    with pytest.raises(SSHTunnelError, match="No SSH key file") as exc_info:
        _create_ssh_client(ssh_info, is_compressed=False)
    assert exc_info.value.phase is SSHTunnelPhase.LOCAL_SETUP


def test_create_ssh_client_refuses_a_key_file_it_cannot_load(tmp_path: Path) -> None:
    """A key file that is on disk but will not load is refused before the host is dialed, as this device's fault."""
    key_path = tmp_path / "ssh_key"
    key_path.write_text("not a private key\n")
    (tmp_path / "known_hosts").write_text("")
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=key_path)

    with pytest.raises(SSHTunnelError, match="Could not parse SSH private key") as exc_info:
        _create_ssh_client(ssh_info, is_compressed=False)
    assert exc_info.value.phase is SSHTunnelPhase.LOCAL_SETUP


def test_load_private_key_leaves_a_passphrase_protected_key_to_the_users_own_ssh_setup(tmp_path: Path) -> None:
    key_path = tmp_path / "id_ed25519"
    key_path.write_bytes(
        ed25519.Ed25519PrivateKey.generate().private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.BestAvailableEncryption(b"a passphrase mngr does not have"),
        )
    )
    assert _load_private_key(key_path) is None


def test_create_ssh_client_refusal_names_both_candidate_paths(tmp_path: Path) -> None:
    """When an explicit path was supplied and both candidates are missing, the error names both."""
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    explicit_path = tmp_path / "pins" / "known_hosts"
    ssh_info = RemoteSSHInfo(
        user="root", host="203.0.113.5", port=22, key_path=key_path, known_hosts_path=explicit_path
    )

    with pytest.raises(SSHTunnelError, match=rf"{explicit_path}.*{key_path.parent / 'known_hosts'}"):
        _create_ssh_client(ssh_info, is_compressed=False)


def test_create_ssh_client_refusal_names_one_path_when_the_candidates_coincide(tmp_path: Path) -> None:
    """A producer may store known_hosts beside the key *and* name it explicitly.

    The docker provider does exactly that, so listing both candidates
    unconditionally renders "at X or X" -- and this text is quoted verbatim
    behind the recovery card's "See details", where a path repeated back to the
    user reads as two places checked when only one was.
    """
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    sibling_path = key_path.parent / "known_hosts"
    ssh_info = RemoteSSHInfo(
        user="root", host="203.0.113.5", port=22, key_path=key_path, known_hosts_path=sibling_path
    )

    with pytest.raises(SSHTunnelError) as exc_info:
        _create_ssh_client(ssh_info, is_compressed=False)
    assert str(exc_info.value).count(str(sibling_path)) == 1


def test_resolve_known_hosts_path_prefers_the_explicit_path_when_it_exists(tmp_path: Path) -> None:
    key_path = tmp_path / "keys" / "ssh_key"
    key_path.parent.mkdir()
    key_path.write_text("irrelevant-key-material")
    sibling_path = key_path.parent / "known_hosts"
    sibling_path.write_text("sibling-pin")
    explicit_path = tmp_path / "pins" / "known_hosts"
    explicit_path.parent.mkdir()
    explicit_path.write_text("explicit-pin")
    ssh_info = RemoteSSHInfo(
        user="root", host="203.0.113.5", port=22, key_path=key_path, known_hosts_path=explicit_path
    )

    assert _resolve_known_hosts_path(ssh_info) == explicit_path


def test_resolve_known_hosts_path_falls_back_to_the_key_sibling_when_explicit_is_missing(tmp_path: Path) -> None:
    """A stale producer path must never break a connection the sibling convention would have allowed."""
    key_path = tmp_path / "keys" / "ssh_key"
    key_path.parent.mkdir()
    key_path.write_text("irrelevant-key-material")
    sibling_path = key_path.parent / "known_hosts"
    sibling_path.write_text("sibling-pin")
    missing_explicit_path = tmp_path / "gone" / "known_hosts"
    ssh_info = RemoteSSHInfo(
        user="root", host="203.0.113.5", port=22, key_path=key_path, known_hosts_path=missing_explicit_path
    )

    assert _resolve_known_hosts_path(ssh_info) == sibling_path


def test_resolve_known_hosts_path_uses_the_user_known_hosts_for_credential_deferring_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty key_path defers credentials to the user's SSH setup, so their known_hosts is the pin source."""
    home = tmp_path / "home"
    user_known_hosts = home / ".ssh" / "known_hosts"
    user_known_hosts.parent.mkdir(parents=True)
    user_known_hosts.write_text("user-pin")
    monkeypatch.setenv("HOME", str(home))
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=Path(""))

    assert _resolve_known_hosts_path(ssh_info) == user_known_hosts


def test_resolve_known_hosts_path_returns_none_for_credential_deferring_host_without_user_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No user known_hosts either: still no candidate (the client then refuses rather than TOFU)."""
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=Path(""))

    assert _resolve_known_hosts_path(ssh_info) is None


def test_create_ssh_client_refusal_names_the_user_known_hosts_for_credential_deferring_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty-key refusal points at the user's known_hosts, not a cwd-relative sibling."""
    home = tmp_path / "empty-home"
    monkeypatch.setenv("HOME", str(home))
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=Path(""))

    with pytest.raises(SSHTunnelError, match=str(home / ".ssh" / "known_hosts")):
        _create_ssh_client(ssh_info, is_compressed=False)


def test_resolve_known_hosts_path_returns_none_when_no_candidate_exists(tmp_path: Path) -> None:
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    ssh_info = RemoteSSHInfo(user="root", host="203.0.113.5", port=22, key_path=key_path)

    assert _resolve_known_hosts_path(ssh_info) is None


def test_remote_ssh_info_round_trip() -> None:
    info = RemoteSSHInfo(user="root", host="1.2.3.4", port=22, key_path=Path("/tmp/k"))
    assert info.user == "root"
    assert info.host == "1.2.3.4"
    assert info.port == 22
    assert info.key_path == Path("/tmp/k")


def test_remote_ssh_info_is_frozen() -> None:
    assert_model_is_frozen(RemoteSSHInfo)


def test_reverse_tunnel_info_defaults_and_optional_agent_id() -> None:
    ssh_info = RemoteSSHInfo(user="root", host="h", port=22, key_path=Path("/tmp/k"))
    bare = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=12345)
    assert bare.requested_remote_port == 0  # default: dynamic-assign sentinel
    assert bare.agent_id is None  # default: no agent association
    tagged = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=12345,
        agent_id="agent-abc",
    )
    assert tagged.agent_id == "agent-abc"


def test_reverse_tunnel_spec_remote_zero_means_dynamic() -> None:
    spec = ReverseTunnelSpec(remote_port=NonNegativeInt(0), local_port=PositiveInt(8420))
    assert spec.remote_port == 0
    assert spec.local_port == 8420


def test_reverse_tunnel_spec_local_must_be_positive() -> None:
    with pytest.raises(ValueError):
        ReverseTunnelSpec(remote_port=NonNegativeInt(8420), local_port=0)


def test_ssh_tunnel_manager_cleanup_is_idempotent() -> None:
    """``cleanup`` on an unused manager must succeed without raising."""
    manager = SSHTunnelManager()
    manager.cleanup()
    # Calling twice is fine -- used by the lifespan-shutdown path which can
    # race with explicit cleanup() during error paths.
    manager.cleanup()


def test_cleanup_cancels_reverse_forward_even_when_connection_inactive(tmp_path: Path) -> None:
    """cleanup() must attempt to cancel the reverse forward even when the SSH
    connection reports inactive.

    A half-dead transport that paramiko has not yet noticed would otherwise be
    skipped, leaving the remote sshd's forwarded listener bound and orphaning
    the remote port across restarts (the next run's ``request_port_forward``
    is then denied).
    """
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=False)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = tunnel_info

    manager.cleanup()

    assert fake_client._fake_transport._cancel_port_forward_calls == [("127.0.0.1", 5000)]


def test_ssh_tunnel_manager_repair_callback_registers() -> None:
    """``add_on_tunnel_repaired_callback`` accepts callbacks and stores them."""
    manager = SSHTunnelManager()
    received: list[ReverseTunnelInfo] = []
    manager.add_on_tunnel_repaired_callback(received.append)
    # Without a real broken tunnel we can't trigger the callback, but the
    # registration path itself must not raise.
    assert received == []
    manager.cleanup()


def test_ssh_tunnel_manager_health_check_starts_daemon_thread() -> None:
    """Verify start_reverse_tunnel_health_check creates a daemon thread."""
    manager = SSHTunnelManager()
    manager.start_reverse_tunnel_health_check()
    assert manager._health_check_thread is not None
    assert manager._health_check_thread.daemon is True
    # Starting again should be a no-op.
    first_thread = manager._health_check_thread
    manager.start_reverse_tunnel_health_check()
    assert manager._health_check_thread is first_thread
    manager.cleanup()


#
# These tests call ``_check_and_repair_tunnels`` directly (bypassing the
# 30-second wait in the health check loop) to exercise the repair logic.


class _FakeReverseTunnelManager(SSHTunnelManager):
    """Test double that overrides ``setup_reverse_tunnel`` so tests can
    exercise ``_check_and_repair_tunnels`` without a real SSH server.
    """

    _setup_calls: list[tuple[RemoteSSHInfo, int, int, str | None]] = PrivateAttr(default_factory=list)
    _setup_port: int = PrivateAttr(default=9999)
    _setup_raise: Exception | None = PrivateAttr(default=None)

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        self._setup_calls.append((ssh_info, local_port, remote_port, agent_id))
        if self._setup_raise is not None:
            raise self._setup_raise
        return self._setup_port


def _make_fake_reverse_tunnel_manager(
    remote_port: int = 9999,
    raise_on_setup: Exception | None = None,
) -> _FakeReverseTunnelManager:
    mgr = _FakeReverseTunnelManager()
    mgr._setup_port = remote_port
    mgr._setup_raise = raise_on_setup
    return mgr


def test_check_and_repair_tunnels_no_op_then_repairs_with_requested_port(tmp_path: Path) -> None:
    """Bundles three baseline-repair properties into a single scenario:

    1. With no tunnels registered, repair is a no-op.
    2. After registering a broken tunnel, repair calls ``setup_reverse_tunnel``.
    3. The setup call carries the tunnel's originally-requested remote port,
       so the agent-side URL stays stable across re-establishments.
    """
    manager = _make_fake_reverse_tunnel_manager(remote_port=1989)
    # (1) empty manager: tick is a no-op.
    manager._check_and_repair_tunnels()
    assert manager._setup_calls == []

    # (2) + (3): one broken tunnel with a fixed requested_remote_port.
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=1989,
        requested_remote_port=1989,
    )
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = tunnel_info

    manager._check_and_repair_tunnels()

    assert len(manager._setup_calls) == 1
    # _setup_calls tuple is (ssh_info, local_port, remote_port, agent_id).
    assert manager._setup_calls[0][1] == 8420
    assert manager._setup_calls[0][2] == 1989
    manager.cleanup()


def test_check_and_repair_tunnels_handles_setup_error(tmp_path: Path) -> None:
    """When ``setup_reverse_tunnel`` raises ``SSHTunnelError``, the error is logged and not propagated."""
    manager = _make_fake_reverse_tunnel_manager(
        raise_on_setup=SSHTunnelError("simulated failure", SSHTunnelPhase.HOST_CONNECT)
    )
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=5000,
    )
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = tunnel_info

    manager._check_and_repair_tunnels()

    assert len(manager._setup_calls) == 1
    manager.cleanup()


def test_check_and_repair_tunnels_preserves_agent_id(tmp_path: Path) -> None:
    """A repair must re-tag the new tunnel with the same agent_id so subsequent
    ``remove_reverse_tunnels_for_agent`` calls still match it."""
    manager = _make_fake_reverse_tunnel_manager(remote_port=1989)
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=1989,
        requested_remote_port=1989,
        agent_id="agent-abc",
    )
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = tunnel_info

    manager._check_and_repair_tunnels()

    assert len(manager._setup_calls) == 1
    assert manager._setup_calls[0][3] == "agent-abc"
    manager.cleanup()


def test_check_and_repair_tunnels_skips_alive_tunnel(tmp_path: Path) -> None:
    """When a reverse tunnel's connection is still alive, it is skipped (not re-established)."""
    manager = _make_fake_reverse_tunnel_manager(remote_port=9999)
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=5000,
    )
    _register_reverse_tunnel(manager, (conn_key, 8420), tunnel_info, FakeSSHClient.create(active=True))

    manager._check_and_repair_tunnels()

    assert manager._setup_calls == []
    manager.cleanup()


def test_check_and_repair_tunnels_repairs_a_tunnel_whose_connection_was_replaced(tmp_path: Path) -> None:
    """A forward is bound to the transport it was registered on; a healthy replacement client carries none of it."""
    manager = _make_fake_reverse_tunnel_manager(remote_port=9999)
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    _register_reverse_tunnel(manager, (conn_key, 8420), tunnel_info, FakeSSHClient.create(active=True))

    with manager._lock:
        manager._connections[conn_key] = FakeSSHClient.create(active=True)
    manager._check_and_repair_tunnels()

    assert len(manager._setup_calls) == 1
    manager.cleanup()


def test_check_and_repair_tunnels_fires_on_repaired_callback(tmp_path: Path) -> None:
    """Successful repair fires every registered ``on_tunnel_repaired`` callback."""
    manager = _make_fake_reverse_tunnel_manager(remote_port=22222)
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_info = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=11111,
    )
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = tunnel_info

    received: list[ReverseTunnelInfo] = []
    manager.add_on_tunnel_repaired_callback(received.append)

    manager._check_and_repair_tunnels()

    # The fake setup_reverse_tunnel does not actually rewrite
    # ``_reverse_tunnels`` (real setup does), so we still see the old
    # tunnel_info -- but the callback firing path is what we're pinning.
    assert len(received) == 1
    assert received[0].local_port == 8420
    manager.cleanup()


def test_repair_failure_arms_backoff_and_skips_within_window(tmp_path: Path) -> None:
    """First failure arms the backoff state with a future ``next_attempt_at``,
    and a second tick during that window does not retry."""
    manager = _make_fake_reverse_tunnel_manager(
        raise_on_setup=SSHTunnelError("simulated failure", SSHTunnelPhase.HOST_CONNECT)
    )
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_key = (conn_key, 8420)
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    with manager._lock:
        manager._reverse_tunnels[tunnel_key] = tunnel_info

    # First tick records a failure and arms backoff.
    before = time.monotonic()
    manager._check_and_repair_tunnels()
    after = time.monotonic()
    with manager._lock:
        failure_state = manager._failure_state.get(tunnel_key)
    assert failure_state is not None
    assert failure_state.consecutive_failures == 1
    # First retry is 2**1 = 2s away (give or take loop time).
    assert failure_state.next_attempt_at >= before + 1.0
    assert failure_state.next_attempt_at <= after + 3.0
    assert len(manager._setup_calls) == 1
    # Second tick (well within the 2s backoff window) skips the retry.
    manager._check_and_repair_tunnels()
    assert len(manager._setup_calls) == 1
    manager.cleanup()


def test_repair_failure_backoff_is_capped(tmp_path: Path) -> None:
    """Once the exponential schedule reaches the cap, the counter stops growing."""
    manager = _make_fake_reverse_tunnel_manager(
        raise_on_setup=SSHTunnelError("simulated failure", SSHTunnelPhase.HOST_CONNECT)
    )
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = "192.0.2.1:22"
    tunnel_key = (conn_key, 8420)
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    with manager._lock:
        manager._reverse_tunnels[tunnel_key] = tunnel_info

    # Drive enough manual failures past the cap that the schedule must have
    # saturated. We bypass the backoff-window skip by directly calling the
    # bookkeeping helper instead of waiting between ticks.
    for _ in range(20):
        manager._record_repair_failure(
            tunnel_key, conn_key, tunnel_info, SSHTunnelError("x", SSHTunnelPhase.HOST_CONNECT)
        )

    with manager._lock:
        failure_state = manager._failure_state.get(tunnel_key)
    assert failure_state is not None
    # 2**failures must remain at or above the cap once the counter has saturated.
    assert 2**failure_state.consecutive_failures >= _REVERSE_TUNNEL_BACKOFF_CAP_SECONDS
    manager.cleanup()


def test_successful_setup_clears_failure_state(tmp_path: Path) -> None:
    """A real ``setup_reverse_tunnel`` (against a fake transport) clears the
    backoff bookkeeping for that tunnel_key."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = (conn_key, 8420)
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    with manager._lock:
        manager._reverse_tunnels[tunnel_key] = tunnel_info

    # Simulate a prior failure.
    manager._record_repair_failure(tunnel_key, conn_key, tunnel_info, SSHTunnelError("x", SSHTunnelPhase.HOST_CONNECT))
    with manager._lock:
        assert tunnel_key in manager._failure_state

    # A fresh ``setup_reverse_tunnel`` call for the same key must clear it.
    # The tunnel already exists and the connection is alive, so this path
    # short-circuits before clearing -- recreate without the pre-existing
    # entry to exercise the clear:
    with manager._lock:
        manager._reverse_tunnels.pop(tunnel_key, None)
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420)

    with manager._lock:
        assert tunnel_key not in manager._failure_state
    manager.cleanup()


def test_a_tunnel_on_a_live_transport_clears_stale_failure_state(tmp_path: Path) -> None:
    """When the repair loop observes an alive connection on a tunnel that
    previously failed, it clears the stale backoff so the next failure
    starts a fresh schedule (rather than skipping for 5 minutes)."""
    manager = _make_fake_reverse_tunnel_manager()
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = (conn_key, 8420)
    tunnel_info = ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000)
    _register_reverse_tunnel(manager, tunnel_key, tunnel_info, FakeSSHClient.create(active=True))

    # Stale backoff entry from a previous failure cycle.
    manager._record_repair_failure(tunnel_key, conn_key, tunnel_info, SSHTunnelError("x", SSHTunnelPhase.HOST_CONNECT))
    with manager._lock:
        assert tunnel_key in manager._failure_state

    manager._check_and_repair_tunnels()

    with manager._lock:
        assert tunnel_key not in manager._failure_state
    manager.cleanup()


# remove_reverse_tunnels_for_agent


def test_remove_reverse_tunnels_for_agent_drops_only_matching(tmp_path: Path) -> None:
    """Removing an agent's tunnels leaves other agents' tunnels (and the
    shared SSH connection) untouched, and a no-match lookup returns 0
    without side effects.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = ReverseTunnelInfo(
            ssh_info=ssh_info,
            local_port=8420,
            remote_port=5000,
            agent_id="agent-a",
        )
        manager._reverse_tunnels[(conn_key, 9001)] = ReverseTunnelInfo(
            ssh_info=ssh_info,
            local_port=9001,
            remote_port=6000,
            agent_id="agent-b",
        )

    # No-match lookup returns 0, leaves state alone.
    assert manager.remove_reverse_tunnels_for_agent("missing-agent") == 0
    with manager._lock:
        assert (conn_key, 8420) in manager._reverse_tunnels
        assert (conn_key, 9001) in manager._reverse_tunnels

    # Matching lookup drops only agent-a's tunnel; agent-b's still holds
    # the SSH connection so it must NOT be closed.
    assert manager.remove_reverse_tunnels_for_agent("agent-a") == 1
    with manager._lock:
        assert (conn_key, 8420) not in manager._reverse_tunnels
        assert (conn_key, 9001) in manager._reverse_tunnels
        assert conn_key in manager._connections
    manager.cleanup()


def test_remove_reverse_tunnels_for_agent_closes_orphan_connection(tmp_path: Path) -> None:
    """When the last tunnel on a host is dropped (and no forward tunnel uses
    the same host), the underlying SSH connection is closed too."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        manager._connection_established_at[conn_key] = read_clocks()
        manager._reverse_tunnels[(conn_key, 8420)] = ReverseTunnelInfo(
            ssh_info=ssh_info,
            local_port=8420,
            remote_port=5000,
            agent_id="agent-a",
        )

    removed = manager.remove_reverse_tunnels_for_agent("agent-a")

    assert removed == 1
    with manager._lock:
        assert (conn_key, 8420) not in manager._reverse_tunnels
        assert conn_key not in manager._connections
        # The stamp the suspension check reads goes with the connection it describes.
        assert conn_key not in manager._connection_established_at
    manager.cleanup()


def test_remove_reverse_tunnels_for_agent_keeps_connection_for_forward_tunnel(tmp_path: Path) -> None:
    """If a forward tunnel still uses the same SSH host, removing all reverse
    tunnels for an agent must *not* close the SSH client out from under it."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        manager._reverse_tunnels[(conn_key, 8420)] = ReverseTunnelInfo(
            ssh_info=ssh_info,
            local_port=8420,
            remote_port=5000,
            agent_id="agent-a",
        )
        # Pretend a forward (direct-tcpip) tunnel is also using this host.
        manager._tunnel_socket_paths[f"{conn_key}->127.0.0.1:9100"] = Path("/tmp/dummy.sock")

    removed = manager.remove_reverse_tunnels_for_agent("agent-a")

    assert removed == 1
    with manager._lock:
        assert (conn_key, 8420) not in manager._reverse_tunnels
        # The forward tunnel is still using the connection -- it must survive.
        assert conn_key in manager._connections
    manager.cleanup()


class _ReverseTunnelRemovedMidSetupManager(SSHTunnelManager):
    """Removes ``agent-a``'s reverse tunnels the moment a tunnel being set up has been handed its connection."""

    def _get_or_create_connection(self, ticket: _HostSetupTicket) -> tuple[paramiko.SSHClient, ClockReading | None]:
        connection = super()._get_or_create_connection(ticket)
        self.remove_reverse_tunnels_for_agent("agent-a")
        return connection


_FORWARD_AND_REVERSE_TUNNEL_BUILDS = pytest.mark.parametrize(
    "build_tunnel",
    [
        lambda manager, ssh_info: manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000),
        lambda manager, ssh_info: manager.setup_reverse_tunnel(ssh_info, local_port=9001, agent_id="agent-b"),
    ],
    ids=["forward", "reverse"],
)


@_FORWARD_AND_REVERSE_TUNNEL_BUILDS
def test_removing_a_hosts_last_reverse_tunnel_keeps_the_connection_a_tunnel_is_being_built_over(
    tmp_path: Path, build_tunnel: Callable[[SSHTunnelManager, RemoteSSHInfo], object]
) -> None:
    """A reverse tunnel removed while another tunnel to its host is mid-setup must not close that tunnel's connection."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    fake_client = FakeSSHClient.create(active=True)
    manager = _ReverseTunnelRemovedMidSetupManager()
    _register_reverse_tunnel(
        manager,
        (conn_key, 8420),
        ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000, agent_id="agent-a"),
        fake_client,
    )
    try:
        build_tunnel(manager, ssh_info)

        with manager._lock:
            assert (conn_key, 8420) not in manager._reverse_tunnels
            assert manager._connections.get(conn_key) is fake_client
    finally:
        manager.cleanup()


def test_remove_reverse_tunnel_drops_only_the_named_endpoint(tmp_path: Path) -> None:
    """Removing one endpoint's tunnel leaves a same-agent tunnel to another endpoint intact.

    The latchkey discovery handler clears a stale desktop->container tunnel on
    every discovery cycle while the same agent's desktop->VPS tunnel must stay
    up; an agent-keyed removal would tear down (and force a re-dial of) both.
    """
    container_ssh_info = _sample_ssh_info(tmp_path)
    vps_ssh_info = RemoteSSHInfo(
        user="root",
        host="198.51.100.7",
        port=22,
        key_path=tmp_path / "vps-key",
    )
    container_client = FakeSSHClient.create(active=True)
    vps_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(container_ssh_info, container_client)
    container_conn_key = f"{container_ssh_info.host}:{container_ssh_info.port}"
    vps_conn_key = f"{vps_ssh_info.host}:{vps_ssh_info.port}"
    with manager._lock:
        manager._connections[vps_conn_key] = vps_client
        manager._reverse_tunnels[(container_conn_key, 8420)] = ReverseTunnelInfo(
            ssh_info=container_ssh_info,
            local_port=8420,
            remote_port=1989,
            requested_remote_port=1989,
            agent_id="agent-a@host-1",
        )
        manager._reverse_tunnels[(vps_conn_key, 8420)] = ReverseTunnelInfo(
            ssh_info=vps_ssh_info,
            local_port=8420,
            remote_port=1988,
            requested_remote_port=1988,
            agent_id="agent-a@host-1",
        )

    # Removing an endpoint with no registered tunnel reports nothing removed.
    assert manager.remove_reverse_tunnel(container_ssh_info, 9999) is False

    assert manager.remove_reverse_tunnel(container_ssh_info, 8420) is True
    with manager._lock:
        assert (container_conn_key, 8420) not in manager._reverse_tunnels
        # The same agent's tunnel to the other endpoint (and its SSH
        # connection) survives.
        assert (vps_conn_key, 8420) in manager._reverse_tunnels
        assert vps_conn_key in manager._connections

    # A repeat removal of the already-removed endpoint is a no-op.
    assert manager.remove_reverse_tunnel(container_ssh_info, 8420) is False
    manager.cleanup()


#
# These tests inject a FakeSSHClient directly into _connections so that
# setup_reverse_tunnel can run without making real SSH connections.


def test_setup_reverse_tunnel_returns_assigned_port_and_records_info(tmp_path: Path) -> None:
    """``setup_reverse_tunnel`` returns the assigned remote port AND records
    the resulting ``ReverseTunnelInfo`` (including the optional ``agent_id``
    tag) in the manager's registry.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)

    remote_port = manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420, agent_id="agent-xyz")

    assert remote_port == 54321
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        tunnel_info = manager._reverse_tunnels.get((conn_key, 8420))
    assert tunnel_info is not None
    assert tunnel_info.remote_port == 54321
    assert tunnel_info.local_port == 8420
    assert tunnel_info.agent_id == "agent-xyz"
    manager.cleanup()


def test_setup_reverse_tunnel_reuses_existing_active_tunnel(tmp_path: Path) -> None:
    """When an active reverse tunnel already exists for (host, local_port),
    the same port is returned without re-issuing ``request_port_forward``."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)

    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    existing_tunnel = ReverseTunnelInfo(
        ssh_info=ssh_info,
        local_port=8420,
        remote_port=11111,
    )
    _register_reverse_tunnel(manager, (conn_key, 8420), existing_tunnel, fake_client)

    port = manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420)

    assert port == 11111
    # Active tunnel was reused -- no new port_forward request.
    assert fake_client._fake_transport._port_forward_calls == []
    manager.cleanup()


def test_setup_reverse_tunnel_different_local_ports_produce_independent_tunnels(tmp_path: Path) -> None:
    """Two ``local_port``s on the same SSH host yield two distinct reverse tunnels.

    This is what lets multiple per-agent Latchkey tunnels coexist on a
    single SSH host without cross-routing.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)

    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420)
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=9001, remote_port=1989)

    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        first = manager._reverse_tunnels.get((conn_key, 8420))
        second = manager._reverse_tunnels.get((conn_key, 9001))
    assert first is not None
    assert second is not None
    assert first.requested_remote_port == 0
    assert second.requested_remote_port == 1989
    manager.cleanup()


def test_setup_reverse_tunnel_registers_one_handler_for_a_connections_forwards(tmp_path: Path) -> None:
    """Every forward of a connection registers the same handler, since paramiko keeps only the last one registered."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)

    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420)
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=9001, remote_port=1989)

    calls = fake_client._fake_transport._port_forward_calls
    assert [address for address, _port, _handler in calls] == ["127.0.0.1", "127.0.0.1"]
    assert calls[0][2] is not None
    assert calls[0][2] is calls[1][2]
    manager.cleanup()


def _send_through_forward(transport: FakeSSHTransport, remote_port: int, payload: bytes) -> bytes | None:
    """What a connection to ``remote_port`` of the remote host reads back after sending ``payload``; None when it is closed unanswered."""
    app_sock, relay_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if not transport.deliver_forwarded_channel(FakeChannelFromSocket.create(relay_sock), remote_port):
            return None
        app_sock.settimeout(3.0)
        try:
            app_sock.sendall(payload)
            return app_sock.recv(4096) or None
        except OSError:
            return None
    finally:
        app_sock.close()


@contextmanager
def _echo_server(prefix: bytes) -> Generator[int, None, None]:
    """A loopback server that answers each chunk with ``prefix`` before it, for as long as the block runs. Yields its port."""
    listen, port, thread, stop = _start_echo_server(prefix)
    try:
        yield port
    finally:
        stop.set()
        listen.close()
        thread.join(timeout=3.0)


@contextmanager
def _two_reverse_tunnels_on_one_connection(
    tmp_path: Path,
    # The connection's transport, for a test that needs one of its own kind.
    transport: FakeSSHTransport | None = None,
) -> Generator[tuple[SSHTunnelManager, RemoteSSHInfo, FakeSSHTransport, int], None, None]:
    """One connection with two reverse tunnels, each to an echo server of its own.

    Remote port 1989 reaches the server that answers ``server-a:`` and 1990 the
    one that answers ``server-b:``. Yields the manager, the connection, its
    transport, and the local port of the second tunnel.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    if transport is not None:
        object.__setattr__(fake_client, "_fake_transport", transport)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    with _echo_server(b"server-a:") as port_a, _echo_server(b"server-b:") as port_b:
        try:
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_a, remote_port=1989)
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_b, remote_port=1990)
            yield manager, ssh_info, fake_client._fake_transport, port_b
        finally:
            manager.cleanup()


def test_two_reverse_tunnels_on_one_connection_each_reach_their_own_local_port(tmp_path: Path) -> None:
    """A second tunnel on a connection does not take the first one's connections.

    paramiko keeps one handler for a connection, whichever forward was asked
    for last, so the tunnels of a connection are told apart by the port a
    connection arrives on.
    """
    with _two_reverse_tunnels_on_one_connection(tmp_path) as (_manager, _ssh_info, transport, _port_b):
        for _ in range(3):
            assert _send_through_forward(transport, 1989, b"ping") == b"server-a:ping"
            assert _send_through_forward(transport, 1990, b"ping") == b"server-b:ping"


def test_removing_one_reverse_tunnel_leaves_the_connections_other_tunnel_relaying(tmp_path: Path) -> None:
    """Removing a tunnel cancels its forward alone: the other tunnel of the connection still relays, and the removed port relays nothing."""
    with _two_reverse_tunnels_on_one_connection(tmp_path) as (manager, ssh_info, transport, port_b):
        assert manager.remove_reverse_tunnel(ssh_info, port_b)

        assert transport._cancel_port_forward_calls == [("127.0.0.1", 1990)]
        assert _send_through_forward(transport, 1989, b"ping") == b"server-a:ping"
        assert _send_through_forward(transport, 1990, b"ping") is None


class _WorkDuringCancelTransport(FakeSSHTransport):
    """A transport whose next cancel runs some work before it returns, standing in for what another thread does while the cancel is on its way."""

    _work_during_next_cancel: Callable[[], object] | None = None

    def run_during_next_cancel(self, work: Callable[[], object]) -> None:
        object.__setattr__(self, "_work_during_next_cancel", work)

    def global_request(self, kind: str, data: tuple[str, int] | None = None, wait: bool = True) -> None:
        super().global_request(kind, data, wait)
        work = self._work_during_next_cancel
        if work is not None:
            object.__setattr__(self, "_work_during_next_cancel", None)
            work()


def test_a_tunnel_set_up_on_a_port_while_its_old_forward_is_cancelled_relays(tmp_path: Path) -> None:
    """A tunnel set up on a remote port while the removal of that port's old tunnel is on its way keeps its route."""
    transport = _WorkDuringCancelTransport.create()
    with (
        _two_reverse_tunnels_on_one_connection(tmp_path, transport) as (manager, ssh_info, _transport, port_b),
        _echo_server(b"server-c:") as port_c,
    ):
        transport.run_during_next_cancel(
            lambda: manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_c, remote_port=1990)
        )

        assert manager.remove_reverse_tunnel(ssh_info, port_b)

        assert _send_through_forward(transport, 1990, b"ping") == b"server-c:ping"
        assert _send_through_forward(transport, 1989, b"ping") == b"server-a:ping"


def test_a_reverse_tunnel_on_a_port_sshd_assigns_relays_to_its_local_port(tmp_path: Path) -> None:
    """A forward asked for with remote port 0 is routed by the port sshd answers, beside a forward on a fixed port."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    transport = fake_client._fake_transport
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    with _echo_server(b"server-a:") as port_a, _echo_server(b"server-b:") as port_b:
        try:
            assigned_port = manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_a, remote_port=0)
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_b, remote_port=1990)

            assert assigned_port == transport._assigned_remote_port
            assert _send_through_forward(transport, assigned_port, b"ping") == b"server-a:ping"
            assert _send_through_forward(transport, 1990, b"ping") == b"server-b:ping"
        finally:
            manager.cleanup()


class _RefusingForwardTransport(FakeSSHTransport):
    """A transport on which the forward of one remote port fails, with the error a test names."""

    _refused_port: int | None = None
    _refusal: Exception | None = None

    def refuse(self, port: int, refusal: Exception) -> None:
        object.__setattr__(self, "_refused_port", port)
        object.__setattr__(self, "_refusal", refusal)

    def request_port_forward(
        self,
        address: str,
        port: int,
        handler: Callable[[paramiko.Channel, tuple[str, int], tuple[str, int]], None] | None = None,
    ) -> int:
        if self._refusal is not None and port == self._refused_port:
            raise self._refusal
        return super().request_port_forward(address, port, handler)


@pytest.mark.parametrize(
    "refusal",
    [paramiko.SSHException("TCP forwarding request denied"), EOFError()],
    ids=["denied", "hung-up"],
)
def test_a_reverse_tunnel_that_could_not_be_set_up_leaves_its_port_unrouted(
    tmp_path: Path, refusal: Exception
) -> None:
    """A fixed port is routed before sshd is asked to bind it, and a forward that then fails takes its route back."""
    transport = _RefusingForwardTransport.create()
    with (
        _two_reverse_tunnels_on_one_connection(tmp_path, transport) as (manager, ssh_info, _transport, _port_b),
        _echo_server(b"server-c:") as port_c,
    ):
        transport.refuse(1991, refusal)

        with pytest.raises((SSHTunnelError, paramiko.SSHException)):
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_c, remote_port=1991)

        assert _send_through_forward(transport, 1991, b"ping") is None
        assert _send_through_forward(transport, 1989, b"ping") == b"server-a:ping"


def test_a_forward_refused_on_a_port_another_tunnel_holds_leaves_that_tunnel_relaying(tmp_path: Path) -> None:
    """The route of a port belongs to the tunnel that holds it: a second set-up on the port that fails takes nothing back."""
    transport = _RefusingForwardTransport.create()
    with (
        _two_reverse_tunnels_on_one_connection(tmp_path, transport) as (manager, ssh_info, _transport, _port_b),
        _echo_server(b"server-c:") as port_c,
    ):
        transport.refuse(1989, paramiko.SSHException("TCP forwarding request denied"))

        with pytest.raises(paramiko.SSHException):
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_c, remote_port=1989)

        assert _send_through_forward(transport, 1989, b"ping") == b"server-a:ping"
        assert _send_through_forward(transport, 1990, b"ping") == b"server-b:ping"


class _ConnectingDuringForwardTransport(FakeSSHTransport):
    """A transport on which a connection to a named port arrives while that port's forward is still being asked for."""

    _port_connected_during_forward: int | None = None
    _answers_during_forward: list[bytes | None]

    def connect_during_forward_of(self, port: int) -> list[bytes | None]:
        """Have a connection made to ``port`` as sshd binds it; what it was answered is appended to the list returned."""
        object.__setattr__(self, "_port_connected_during_forward", port)
        object.__setattr__(self, "_answers_during_forward", [])
        return self._answers_during_forward

    def request_port_forward(
        self,
        address: str,
        port: int,
        handler: Callable[[paramiko.Channel, tuple[str, int], tuple[str, int]], None] | None = None,
    ) -> int:
        assigned_port = super().request_port_forward(address, port, handler)
        if port == self._port_connected_during_forward:
            self._answers_during_forward.append(_send_through_forward(self, port, b"ping"))
        return assigned_port


def test_a_connection_made_as_a_fixed_port_is_bound_reaches_its_local_port(tmp_path: Path) -> None:
    """A fixed remote port is routed before sshd is asked to bind it, so no connection finds it unrouted."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create(active=True)
    transport = _ConnectingDuringForwardTransport.create()
    object.__setattr__(fake_client, "_fake_transport", transport)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    with _echo_server(b"server-a:") as port_a, _echo_server(b"server-b:") as port_b:
        try:
            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_a, remote_port=1989)
            answers = transport.connect_during_forward_of(1990)

            manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_b, remote_port=1990)

            assert answers == [b"server-b:ping"]
        finally:
            manager.cleanup()


class _ForwardGrantingSshServer(paramiko.ServerInterface):
    """An sshd's decisions for a host that admits anyone and grants every remote forward, on the port asked for or one of its own."""

    def __init__(self, assigned_port: int) -> None:
        self.assigned_port = assigned_port
        self.cancelled: list[tuple[str, int]] = []

    def get_allowed_auths(self, username: str) -> str:
        return "none"

    def check_auth_none(self, username: str) -> int:
        return AUTH_SUCCESSFUL

    def check_port_forward_request(self, address: str, port: int) -> int:
        return port if port != 0 else self.assigned_port

    def cancel_port_forward_request(self, address: str, port: int) -> None:
        self.cancelled.append((address, port))


def _send_through_real_forward(server_transport: paramiko.Transport, remote_port: int, payload: bytes) -> bytes | None:
    """What a connection to ``remote_port`` of the host reads back after sending ``payload``, as sshd opens one to the client; None when the client takes none."""
    try:
        channel = server_transport.open_forwarded_tcpip_channel(("10.0.0.1", 33333), ("127.0.0.1", remote_port))
    except paramiko.ChannelException:
        return None
    except paramiko.SSHException:
        # A channel the client opened and closed at once can be gone before paramiko hands it back, which it
        # reports as one it could not open. A connection that is down is not that.
        if not server_transport.is_active():
            raise
        return None
    try:
        channel.settimeout(5.0)
        channel.sendall(payload)
        return channel.recv(4096) or None
    # A channel the client closed unanswered fails the send, where the close overtook it.
    except OSError:
        return None
    finally:
        channel.close()


def test_the_reverse_tunnels_of_one_real_paramiko_connection_each_reach_their_own_local_port(tmp_path: Path) -> None:
    """The same as over the stand-in transport, with paramiko itself keeping the one handler and naming the port a connection arrived on."""
    ssh_info = _sample_ssh_info(tmp_path)
    client_sock, server_sock = socket.socketpair()
    server = _ForwardGrantingSshServer(assigned_port=40001)
    server_transport = paramiko.Transport(server_sock)
    client_transport = paramiko.Transport(client_sock)
    try:
        server_transport.add_server_key(paramiko.ECDSAKey.generate())
        server_transport.start_server(event=threading.Event(), server=server)
        client_transport.start_client(timeout=10.0)
        client_transport.auth_none("root")
        client = FakeSSHClient.create(active=True)
        object.__setattr__(client, "_fake_transport", client_transport)
        manager = _make_manager_with_fake_connection(ssh_info, client)
        with (
            _echo_server(b"server-a:") as port_a,
            _echo_server(b"server-b:") as port_b,
            _echo_server(b"server-c:") as port_c,
        ):
            try:
                manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_a, remote_port=1989)
                manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_b, remote_port=1990)
                assigned_port = manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=port_c, remote_port=0)

                assert assigned_port == 40001
                assert _send_through_real_forward(server_transport, 1989, b"ping") == b"server-a:ping"
                assert _send_through_real_forward(server_transport, 1990, b"ping") == b"server-b:ping"
                assert _send_through_real_forward(server_transport, 40001, b"ping") == b"server-c:ping"

                assert manager.remove_reverse_tunnel(ssh_info, port_b)

                assert server.cancelled == [("127.0.0.1", 1990)]
                assert _send_through_real_forward(server_transport, 1989, b"ping") == b"server-a:ping"
                assert _send_through_real_forward(server_transport, 1990, b"ping") is None
                assert _send_through_real_forward(server_transport, 40001, b"ping") == b"server-c:ping"
            finally:
                manager.cleanup()
    finally:
        client_transport.close()
        server_transport.close()


def test_a_forward_set_up_again_on_a_new_connection_gets_a_dispatcher_of_its_own(tmp_path: Path) -> None:
    """A connection that replaced another under the same host holds none of the old one's forwards, so its dispatcher starts empty."""
    ssh_info = _sample_ssh_info(tmp_path)
    first_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, first_client)
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420, remote_port=1989)
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8421, remote_port=1990)

    second_client = FakeSSHClient.create(active=True)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    with manager._lock:
        manager._connections[conn_key] = second_client
    manager.setup_reverse_tunnel(ssh_info=ssh_info, local_port=8420, remote_port=1989)

    first_handler = first_client._fake_transport._port_forward_calls[0][2]
    second_handler = second_client._fake_transport._port_forward_calls[0][2]
    assert second_handler is not first_handler
    channel = _ClosableChannel.create()
    assert second_client._fake_transport.deliver_forwarded_channel(channel, 1990)
    assert channel.is_closed()
    manager.cleanup()


def _start_echo_server(prefix: bytes) -> tuple[socket.socket, int, threading.Thread, threading.Event]:
    """Start a loopback TCP server that prepends ``prefix`` to every chunk it receives.

    Returns ``(listen_sock, port, accept_thread, stop_event)``. Close the
    listening socket and set ``stop_event`` to tear the server down.

    Using a distinct sentinel per server lets tests tell which server a
    relayed connection actually landed on, which is the whole point of the
    regression coverage below.
    """
    listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listen.bind(("127.0.0.1", 0))
    listen.listen(8)
    listen.settimeout(0.2)
    port = listen.getsockname()[1]
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = listen.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(2.0)
            try:
                data = conn.recv(4096)
                if data:
                    conn.sendall(prefix + data)
            except OSError:
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=_serve, daemon=True, name=f"echo-{prefix!r}")
    thread.start()
    return listen, port, thread, stop


class _ClosableChannel:
    """Minimal stand-in for a paramiko Channel that records whether ``close()`` was called.

    Used by the handler tests below to verify that inbound channels are not
    leaked when the handler exits early (shutdown in progress, or local
    connect failed).
    """

    _closed: threading.Event

    @classmethod
    def create(cls) -> "_ClosableChannel":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_closed", threading.Event())
        return instance

    def close(self) -> None:
        self._closed.set()

    def is_closed(self) -> bool:
        return self._closed.is_set()


def test_reverse_forward_dispatcher_closes_channel_when_shutdown() -> None:
    """When the shutdown event is already set, the dispatcher closes the channel without connecting."""
    shutdown = threading.Event()
    shutdown.set()
    dispatcher = _ReverseForwardDispatcher(shutdown_event=shutdown)
    dispatcher.set_route(1989, 1)

    channel = _ClosableChannel.create()
    dispatcher(cast(paramiko.Channel, channel), ("10.0.0.1", 33333), ("127.0.0.1", 1989))
    assert channel.is_closed()


def test_reverse_forward_dispatcher_closes_channel_on_connect_failure() -> None:
    """If connecting to the local port fails, the channel is closed instead of leaking."""
    dispatcher = _ReverseForwardDispatcher(shutdown_event=threading.Event())
    # Port 1 on loopback: connecting as non-root will reliably fail with
    # ConnectionRefusedError on both macOS and Linux.
    dispatcher.set_route(1989, 1)

    channel = _ClosableChannel.create()
    dispatcher(cast(paramiko.Channel, channel), ("10.0.0.1", 33333), ("127.0.0.1", 1989))
    assert channel.is_closed()


def test_reverse_forward_dispatcher_closes_a_channel_for_a_port_no_forward_holds() -> None:
    dispatcher = _ReverseForwardDispatcher(shutdown_event=threading.Event())
    dispatcher.set_route(1989, 1)

    channel = _ClosableChannel.create()
    dispatcher(cast(paramiko.Channel, channel), ("10.0.0.1", 33333), ("127.0.0.1", 1990))
    assert channel.is_closed()


def test_reverse_forward_dispatcher_keeps_the_route_a_port_already_has() -> None:
    dispatcher = _ReverseForwardDispatcher(shutdown_event=threading.Event())

    assert dispatcher.add_route_if_absent(1989, 8420)
    assert not dispatcher.add_route_if_absent(1989, 9001)
    dispatcher.forget_route(1989)
    assert dispatcher.add_route_if_absent(1989, 9001)


#
# A transport that has silently gone away keeps reporting ``is_active() ==
# True``, so the only thing distinguishing it from a healthy one is that
# opening a channel never completes.


class _OpenChannelRecorder:
    """Transport stand-in that records ``open_channel`` calls and raises a chosen error.

    ``blocker``, when set, is waited on before the call returns or raises --
    letting a test hold an open in flight while it asserts that a second
    connection is still served.
    """

    _error: Exception | None
    _calls: list[dict[str, object]]
    _entered: threading.Semaphore
    _blocker: threading.Event | None
    _active: bool

    @classmethod
    def create(
        cls,
        error: Exception | None = None,
        blocker: threading.Event | None = None,
        active: bool = True,
    ) -> "_OpenChannelRecorder":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_error", error)
        object.__setattr__(instance, "_calls", [])
        object.__setattr__(instance, "_entered", threading.Semaphore(0))
        object.__setattr__(instance, "_blocker", blocker)
        object.__setattr__(instance, "_active", active)
        return instance

    def open_channel(
        self,
        kind: str,
        dest_addr: tuple[str, int] | None = None,
        src_addr: tuple[str, int] | None = None,
        window_size: int | None = None,
        max_packet_size: int | None = None,
        timeout: float | None = None,
    ) -> paramiko.Channel:
        self._calls.append({"kind": kind, "dest_addr": dest_addr, "timeout": timeout})
        self._entered.release()
        if self._blocker is not None:
            self._blocker.wait(timeout=_BLOCKED_OPEN_HOLD_SECONDS)
        raise (
            self._error
            if self._error is not None
            else SSHTunnelError("no channel configured", SSHTunnelPhase.HOST_CONNECT)
        )

    def is_active(self) -> bool:
        return self._active

    def wait_for_calls(self, count: int, timeout: float = 5.0) -> bool:
        """Block until ``open_channel`` has been entered ``count`` times."""
        deadline = time.monotonic() + timeout
        for _ in range(count):
            if not self._entered.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return False
        return True


@contextmanager
def _accepted_connection() -> Generator[tuple[socket.socket, socket.socket], None, None]:
    """A connected AF_UNIX pair, standing in for an accepted tunnel connection and its peer.

    Yields ``(client_sock, peer)``: ``client_sock`` is what an accept loop would
    hand to ``_open_and_relay``, and ``peer`` is the end the proxy holds, so a
    test can observe what the proxy observes. Both are closed on exit;
    ``_open_and_relay`` closes the end it is handed, and ``close`` is idempotent.
    """
    client_sock, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        yield client_sock, peer
    finally:
        client_sock.close()
        peer.close()


@contextmanager
def _short_path_tmpdir() -> Generator[Path, None, None]:
    """A temp dir for test sockets, built by the same rule the manager uses for its own.

    pytest's ``tmp_path`` will not do: on macOS it is under /var/folders/... and
    overflows AF_UNIX's sun_path limit on its own.
    """
    with _create_short_path_tmpdir("mngr-fwd-test-") as tmpdir:
        yield Path(tmpdir)


@contextmanager
def _running_accept_loop(
    transport: _OpenChannelRecorder,
) -> Generator[tuple[Path, threading.Event, threading.Thread], None, None]:
    """Run a tunnel accept loop on a listening socket, and tear it down afterwards."""
    shutdown_event = threading.Event()
    stop_event = threading.Event()
    with _short_path_tmpdir() as tmpdir:
        socket_path = tmpdir / "t.sock"
        # Listening before the loop starts, exactly as the manager does it, so
        # the socket is connectable as soon as this returns.
        server = _create_tunnel_listener(socket_path)
        loop = threading.Thread(
            target=_tunnel_accept_loop,
            args=(
                server,
                socket_path,
                cast(paramiko.Transport, transport),
                "127.0.0.1",
                8000,
                shutdown_event,
                stop_event,
                lambda: None,
                lambda: None,
            ),
            daemon=True,
        )
        loop.start()
        try:
            yield socket_path, stop_event, loop
        finally:
            shutdown_event.set()
            loop.join(timeout=5.0)


@pytest.mark.parametrize(
    "is_active, open_seconds, expected",
    [
        # sshd answered, one round trip: the connection is fine either way,
        # whether the refusal kept its ChannelException or not.
        (True, 0.01, False),
        # Ran out the bound while paramiko still called the transport active:
        # the post-sleep half-open case this bound exists for.
        (True, _CHANNEL_OPEN_TIMEOUT_SECONDS, True),
        # Paramiko noticed the peer go away on its own.
        (False, 0.01, True),
    ],
)
def test_transport_is_unusable_only_when_the_peer_stopped_answering(
    is_active: bool, open_seconds: float, expected: bool
) -> None:
    """Which failed opens mean the SSH connection itself must be dropped.

    Covers every way ``Transport.open_channel`` can fail. The exception type is
    deliberately not consulted, because paramiko cannot make it reliable -- see
    ``test_only_a_transport_level_open_failure_invalidates_the_connection``.
    """
    transport = _OpenChannelRecorder.create(active=is_active)
    assert _is_transport_unusable(cast(paramiko.Transport, transport), open_seconds) is expected


def test_channel_open_carries_the_configured_bound() -> None:
    """The open must not fall back to paramiko's 3600s default channel timeout.

    That default is what wedged the tunnel for the rest of the session: an open
    against a peer that silently went away blocked for an hour.
    """
    transport = _OpenChannelRecorder.create(error=paramiko.ChannelException(2, "Connect failed"))

    with _accepted_connection() as (client_sock, _peer):
        _open_and_relay(
            client_sock, cast(paramiko.Transport, transport), "127.0.0.1", 8000, lambda: None, lambda: None
        )

    assert transport._calls[0]["timeout"] == _CHANNEL_OPEN_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "error, is_active, expected_invalidated",
    [
        # sshd answered and refused: a workspace whose system interface has not
        # started listening yet refuses every open until it comes up. Dropping
        # the SSH connection on each one would churn a healthy connection --
        # and every reverse tunnel sharing it -- through a normal cold boot.
        (paramiko.ChannelException(2, "Connect failed"), True, False),
        # The same refusal, arriving as a bare SSHException because it lost the
        # race for ``saved_exception``. A page load fans out several parallel
        # requests, so these are the common case, not the rare one.
        (paramiko.SSHException("Unable to open channel."), True, False),
        # Paramiko noticed the peer go away on its own.
        (paramiko.SSHException("SSH session not active"), False, True),
        # An open that was in flight when the peer closed under it. Closing a
        # shared SSH client is itself one way a sibling tunnel's open lands here.
        (EOFError(), False, True),
    ],
)
def test_only_a_transport_level_open_failure_invalidates_the_connection(
    error: Exception, is_active: bool, expected_invalidated: bool
) -> None:
    """Which failed opens retire the SSH connection, across every exception an open can raise.

    The exception type is deliberately not consulted, because paramiko cannot
    make it reliable: ``Transport.saved_exception`` is one slot shared by every
    in-flight open and ``get_exception`` clears it, so when sshd refuses a burst
    of opens only the first waiter to wake sees the ``ChannelException``; the
    rest get a bare ``SSHException``, the same type a genuine transport failure
    raises. Measured against a real paramiko transport, two opens refused in one
    burst split one and one.

    ``EOFError`` is in the set because paramiko re-raises a bare one from an open
    the peer closed under; it is neither an ``SSHException`` nor an ``OSError``,
    so letting it escape the relay thread would leave the accepted socket open
    and never retire the tunnel.

    Every case must also close the accepted socket, whatever the verdict: that
    close is what makes the proxy see the failure immediately instead of waiting
    out its own timeout.
    """
    transport = _OpenChannelRecorder.create(error=error, active=is_active)
    invalidated = threading.Event()
    refused = threading.Event()

    with _accepted_connection() as (client_sock, peer):
        _open_and_relay(
            client_sock,
            cast(paramiko.Transport, transport),
            "127.0.0.1",
            8000,
            invalidated.set,
            refused.set,
        )

        assert invalidated.is_set() is expected_invalidated
        # The two reports are exclusive: an open that failed is evidence about
        # the inner port or about the SSH connection, never about both. The
        # refusal report is the only trace of a reachable host with nothing
        # listening -- all the proxy sees is the socket closing below.
        assert refused.is_set() is (not expected_invalidated)
        # An empty read means our end is closed.
        peer.settimeout(5.0)
        assert peer.recv(1) == b""


def test_transport_failure_handler_retires_the_connection_and_the_loop(tmp_path: Path) -> None:
    """The handler acts on the live manager, not a copy, and retires the tunnel with it.

    Guards the seam between the two: the handler is a pydantic model holding
    the manager, so a model that copied its ``manager`` on construction would
    invalidate a detached clone and leave the real cache untouched -- a no-op
    that nothing else in the suite would notice.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    stop_event = threading.Event()

    handler = _TransportFailureHandler(
        manager=manager,
        conn_key=conn_key,
        client=fake_client,
        stop_event=stop_event,
    )
    handler()

    assert conn_key not in manager._connections
    assert stop_event.is_set()


def test_invalidate_connection_drops_the_cached_client(tmp_path: Path) -> None:
    """Invalidating removes the client from the cache so the next request reconnects."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    fake_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)

    manager._invalidate_connection(conn_key, fake_client)

    assert conn_key not in manager._connections


def test_invalidate_connection_leaves_a_replacement_alone(tmp_path: Path) -> None:
    """A late invalidation from a stale connection must not drop its replacement.

    Several requests can be in flight against the same dead transport and all
    time out. The first invalidation reconnects; the rest must be no-ops
    rather than tearing down the fresh connection.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    stale_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, stale_client)

    replacement = FakeSSHClient.create(active=True)
    with manager._lock:
        manager._connections[conn_key] = replacement

    manager._invalidate_connection(conn_key, stale_client)

    assert manager._connections[conn_key] is replacement


def test_accept_loop_serves_a_second_connection_while_an_open_is_stuck() -> None:
    """A wedged channel open must not queue every later connection behind it.

    The regression this guards: opening the channel on the accept loop itself
    meant one stuck open (an hour, at paramiko's default timeout) blocked the
    whole tunnel, so nothing got through and nothing detected it.
    """
    blocker = threading.Event()
    transport = _OpenChannelRecorder.create(
        error=paramiko.SSHException("Timeout opening channel."),
        blocker=blocker,
    )

    try:
        with _running_accept_loop(transport) as (socket_path, _stop_event, _loop):
            first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                first.connect(str(socket_path))
                second.connect(str(socket_path))
                # Both opens must be in flight at once. With the open on the
                # accept loop, the second is never reached while the first
                # is blocked.
                assert transport.wait_for_calls(2)
            finally:
                first.close()
                second.close()
    finally:
        blocker.set()


def test_accept_loop_stops_when_its_tunnel_is_invalidated() -> None:
    """Setting the per-tunnel stop event retires the loop so the next request rebuilds it."""
    transport = _OpenChannelRecorder.create()

    with _running_accept_loop(transport) as (socket_path, stop_event, loop):
        stop_event.set()
        loop.join(timeout=5.0)
        assert not loop.is_alive()
        assert not socket_path.exists()


def test_tunnel_listener_is_listening_before_it_is_returned() -> None:
    """The listener is connectable the instant it is handed back, not merely bound.

    The socket file appears at ``bind()``, but connections are only accepted
    after ``listen()``. A caller that waited for the *file* could land in
    between and be refused, which reads as an unreachable backend.

    Driven against ``_create_tunnel_listener`` directly rather than through
    ``get_tunnel_socket_path``: going through the manager puts a thread start
    and two dict writes between the listen and the assertion, which is ample
    for a background thread to have run ``listen()`` on its own. Moving the
    listen back out of this function passes that version and fails this one.
    """
    with _short_path_tmpdir() as tmpdir:
        socket_path = tmpdir / "t.sock"
        server = _create_tunnel_listener(socket_path)
        client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            assert client_sock.connect_ex(str(socket_path)) == 0
        finally:
            client_sock.close()
            server.close()


def test_tunnel_listener_queues_a_burst_of_connections_before_accepting_any() -> None:
    """A page's burst of new connections waits for the accept loop instead of being turned away.

    Nothing accepts here, so every connection must fit in the listen queue. A
    connection that finds the queue full is refused on macOS (``ECONNREFUSED``)
    and reported as ``EAGAIN`` on Linux, so a queue too small for the burst
    fails on both.
    """
    burst_size = 64
    with _short_path_tmpdir() as tmpdir:
        socket_path = tmpdir / "t.sock"
        server = _create_tunnel_listener(socket_path)
        clients: list[socket.socket] = []
        try:
            for _ in range(burst_size):
                client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                clients.append(client_sock)
                client_sock.setblocking(False)
                assert client_sock.connect_ex(str(socket_path)) == 0, f"refused after {len(clients) - 1} queued"
        finally:
            for client_sock in clients:
                client_sock.close()
            server.close()


def test_tunnel_listener_bind_failure_leaves_the_existing_socket_alone() -> None:
    """A path this call did not bind is not ours to unlink, even though a later failure would.

    ``bind`` creates the socket file and closing the socket does not remove it,
    so a listener that fails *after* binding has to unlink. One that fails at
    the bind must not: tunnel socket paths are a deterministic hash of the
    tunnel key, so the thing already bound there is another listener, and
    unlinking leaves it accepting on an inode no caller can reach.
    """
    with _short_path_tmpdir() as tmpdir:
        socket_path = tmpdir / "t.sock"
        incumbent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            incumbent.bind(str(socket_path))
            incumbent.listen(1)

            # A socket this device could not bind is raised against this
            # device's own socket table, so it carries the same phase.
            with pytest.raises(SSHTunnelError) as exc_info:
                _create_tunnel_listener(socket_path)
            assert exc_info.value.phase is SSHTunnelPhase.LOCAL_SETUP

            # Connectable, not merely present: a path that was unlinked and
            # re-created would still pass an ``exists()`` check.
            client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                assert client_sock.connect_ex(str(socket_path)) == 0
            finally:
                client_sock.close()
        finally:
            incumbent.close()


def _connect_and_read_until_closed(socket_path: Path) -> None:
    """Drive one connection through a tunnel and wait for the tunnel to close it.

    Both failing open paths close the accepted socket, so an empty read is the
    signal that the open was attempted and decided upon.
    """
    client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client_sock.connect(str(socket_path))
        client_sock.settimeout(5.0)
        assert client_sock.recv(1) == b""
    finally:
        client_sock.close()


def test_a_tunnel_over_a_dead_transport_is_rebuilt_on_the_next_request(tmp_path: Path) -> None:
    """The whole recovery, driven through the manager: refuse, retire, rebuild.

    The pieces are covered individually above; this is the wiring that turns
    them into a recovery, driven through ``get_tunnel_socket_path``: it holds
    the accept loop to the per-tunnel stop event, the failure handler to the
    cached client, and the rebuilt tunnel to the same socket path the retired
    one unlinked.
    """
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = f"{conn_key}->127.0.0.1:8000"
    dying_client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, dying_client)

    try:
        socket_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
        original_thread = manager._tunnel_threads[tunnel_key]

        # sshd is answering and refusing: a workspace whose service has not
        # come up yet. Neither the connection nor the tunnel may be retired,
        # or a normal cold boot would churn both on every request.
        _connect_and_read_until_closed(socket_path)
        assert manager._connections[conn_key] is dying_client
        assert original_thread.is_alive()

        # Now the peer goes away.
        dying_client._fake_transport.set_active(False)
        _connect_and_read_until_closed(socket_path)
        assert poll_until(lambda: conn_key not in manager._connections)
        assert poll_until(lambda: not original_thread.is_alive())

        # The next request establishes both fresh. The path is a hash of the
        # tunnel key, so the rebuilt tunnel has to reclaim the very path the
        # retired accept loop just unlinked.
        replacement_client = FakeSSHClient.create(active=True)
        with manager._lock:
            manager._connections[conn_key] = replacement_client

        rebuilt_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)

        assert rebuilt_path == socket_path
        assert manager._tunnel_threads[tunnel_key] is not original_thread
        _connect_and_read_until_closed(rebuilt_path)
        assert manager._connections[conn_key] is replacement_client
    finally:
        manager.cleanup()


class _StubDialTunnelManager(SSHTunnelManager):
    """Hands out a fresh fake connection instead of dialing the unroutable sample host."""

    _clients_handed_out: list[FakeSSHClient] = PrivateAttr(default_factory=list)

    def _get_or_create_connection(self, ticket: _HostSetupTicket) -> tuple[paramiko.SSHClient, ClockReading | None]:
        conn_key = ticket.conn_key
        with self._lock:
            existing = self._connections.get(conn_key)
            if existing is not None and not self._has_connection_outlived_a_suspension(conn_key):
                return existing, self._connection_established_at.get(conn_key)
            client = FakeSSHClient.create(active=True)
            established_at = read_clocks()
            self._connections[conn_key] = client
            self._connection_established_at[conn_key] = established_at
            self._clients_handed_out.append(client)
            return client, established_at


def _pose_a_suspension_since_the_connection(manager: SSHTunnelManager, conn_key: str, seconds: float) -> None:
    """Rewrite the stamps of the connection and of every tunnel over it, so ``seconds`` of wall clock passed unseen.

    A real suspension outlives both at once: the tunnels were built over that
    same connection, before it.
    """
    with manager._lock:
        current = read_clocks()
        before_the_sleep = ClockReading(
            wall_seconds=current.wall_seconds - seconds,
            monotonic_seconds=current.monotonic_seconds - 1.0,
        )
        manager._connection_established_at[conn_key] = before_the_sleep
        for tunnel_key in manager._tunnel_connection_established_at:
            if tunnel_key.startswith(f"{conn_key}->"):
                manager._tunnel_connection_established_at[tunnel_key] = before_the_sleep


def test_a_tunnel_whose_connection_outlived_a_suspension_is_rebuilt_before_it_is_handed_out(
    tmp_path: Path,
) -> None:
    """A live accept loop is not evidence its transport still works; it captured the dead one."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = f"{conn_key}->127.0.0.1:8000"
    manager = _StubDialTunnelManager()

    try:
        socket_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
        original_thread = manager._tunnel_threads[tunnel_key]
        assert len(manager._clients_handed_out) == 1

        # A second request while nothing has happened reuses both.
        assert manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000) == socket_path
        assert manager._tunnel_threads[tunnel_key] is original_thread
        assert len(manager._clients_handed_out) == 1

        _pose_a_suspension_since_the_connection(manager, conn_key, seconds=730.0)
        rebuilt_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)

        assert manager._tunnel_threads[tunnel_key] is not original_thread
        assert len(manager._clients_handed_out) == 2
        # Same path (a hash of the key), so the old loop must be gone before the
        # replacement binds, or its ``finally`` unlinks the new socket.
        assert rebuilt_path == socket_path
        assert not original_thread.is_alive()
        assert rebuilt_path.exists()
    finally:
        manager.cleanup()


def test_every_tunnel_sharing_the_retired_connection_is_rebuilt_not_just_the_first(tmp_path: Path) -> None:
    """One host serves a tunnel per agent and per service, and the rebuild closed the transport they all captured."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    first_key = f"{conn_key}->127.0.0.1:8000"
    second_key = f"{conn_key}->127.0.0.1:9000"
    manager = _StubDialTunnelManager()

    try:
        manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
        manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 9000)
        first_thread = manager._tunnel_threads[first_key]
        second_thread = manager._tunnel_threads[second_key]
        assert len(manager._clients_handed_out) == 1

        _pose_a_suspension_since_the_connection(manager, conn_key, seconds=730.0)
        # The first request rebuilds the connection, which restamps the host key.
        manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
        manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 9000)

        assert manager._tunnel_threads[first_key] is not first_thread
        assert manager._tunnel_threads[second_key] is not second_thread
        assert not second_thread.is_alive()
        # Both rebuilds ran over the one connection established after the wake.
        assert len(manager._clients_handed_out) == 2
    finally:
        manager.cleanup()


class _UnstoppableThread(threading.Thread):
    """An accept loop that outlasts the join, without waiting out ``_TUNNEL_RETIREMENT_TIMEOUT_SECONDS``."""

    def join(self, timeout: float | None = None) -> None:
        return

    def is_alive(self) -> bool:
        return True


def test_a_tunnel_that_outlasts_its_retirement_stays_recorded(tmp_path: Path) -> None:
    """Forgetting it would let the next request bind a second listener under the loop that still owns the path."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = f"{conn_key}->127.0.0.1:8000"
    manager = _StubDialTunnelManager()

    try:
        socket_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
        stuck_thread = _UnstoppableThread(daemon=True)
        with manager._lock:
            manager._tunnel_threads[tunnel_key] = stuck_thread

        _pose_a_suspension_since_the_connection(manager, conn_key, seconds=730.0)

        with pytest.raises(SSHTunnelError):
            manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)

        assert manager._tunnel_threads[tunnel_key] is stuck_thread
        assert manager._tunnel_socket_paths[tunnel_key] == socket_path
        assert manager._tunnel_stop_events[tunnel_key].is_set()
    finally:
        manager.cleanup()


def test_a_reverse_tunnel_whose_connection_outlived_a_suspension_reads_as_broken(tmp_path: Path) -> None:
    """A suspension leaves the same, still-active-looking client in place, so the repair loop must ask about it itself."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    tunnel_key = (conn_key, 8420)
    client = FakeSSHClient.create(active=True)
    manager = _make_manager_with_fake_connection(ssh_info, client)
    with manager._lock:
        manager._reverse_tunnel_clients[tunnel_key] = client
        manager._connection_established_at[conn_key] = read_clocks()
        assert manager._is_reverse_tunnel_transport_alive_locked(tunnel_key)

    _pose_a_suspension_since_the_connection(manager, conn_key, seconds=730.0)

    with manager._lock:
        assert not manager._is_reverse_tunnel_transport_alive_locked(tunnel_key)


def test_a_connection_with_no_recorded_stamp_is_never_called_suspension_stale(tmp_path: Path) -> None:
    """No stamp is no evidence, which is what leaves an externally seeded connection alone."""
    ssh_info = _sample_ssh_info(tmp_path)
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    manager = _make_manager_with_fake_connection(ssh_info, FakeSSHClient.create(active=True))

    with manager._lock:
        assert not manager._has_connection_outlived_a_suspension(conn_key)


def test_reading_the_refusal_count_does_not_take_the_tunnel_managers_lock(tmp_path: Path) -> None:
    """The refusal count must be readable while another thread holds ``_lock``.

    The proxy reads it on its event loop, once per request, to tell a refused
    inner port from an unreachable host, so the counter keeps a lock of its own
    rather than contending with every tunnel operation on ``_lock``.
    """
    manager = SSHTunnelManager()
    ssh_info = _sample_ssh_info(tmp_path)
    manager._record_backend_refusal(f"{ssh_info.host}:{ssh_info.port}->127.0.0.1:8000")

    with manager._lock:
        read_count: list[int] = []
        reader = threading.Thread(
            target=lambda: read_count.append(manager.get_backend_refusal_count(ssh_info, "127.0.0.1", 8000))
        )
        reader.start()
        reader.join(timeout=5.0)
        assert not reader.is_alive(), "get_backend_refusal_count blocked on the tunnel manager's _lock"

    assert read_count == [1]


# Refusal classification against a real sshd
#
# ``BACKEND_NOT_LISTENING`` rests on one judgement no fake can make for it:
# whether a real sshd refusing a ``direct-tcpip`` open leaves the transport in
# the state ``_is_transport_unusable`` reads as still usable. Every test above
# supplies that state itself, so all of them would keep passing if the real
# thing landed on the other side of the line -- and the refusal count would then
# never move, silently, with the reason simply never firing. These two run the
# real client against a real server so the judgement is made rather than
# assumed. The seam above them (a count that moved becoming the reason on the
# envelope) is covered in ``server_test.py``.

# How long the fake sshd's accept loop waits before re-checking for shutdown.
_SSHD_ACCEPT_POLL_SECONDS: Final[float] = 0.2


class _InnerPortRefusingServer(paramiko.ServerInterface):
    """An sshd that admits anyone and refuses every forward to a port behind it.

    The shape of a live container whose service has died: the host answers, its
    transport stays healthy, and nothing is listening on the inner port.
    """

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        return AUTH_SUCCESSFUL

    def check_channel_direct_tcpip_request(
        self, chanid: int, origin: tuple[str, int], destination: tuple[str, int]
    ) -> int:
        return OPEN_FAILED_CONNECT_FAILED


class _KeyRejectingServer(paramiko.ServerInterface):
    """An sshd that accepts only public keys and rejects every one it is offered: a key it no longer authorizes."""

    offered_keys: list[paramiko.PKey]

    @classmethod
    def create(cls) -> "_KeyRejectingServer":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "offered_keys", [])
        return instance

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        self.offered_keys.append(key)
        return AUTH_FAILED


class _SingleKeyAcceptingServer(paramiko.ServerInterface):
    """An sshd that accepts only public keys, and of those only the one it authorizes."""

    _authorized_key_fingerprint: str

    @classmethod
    def create(cls, authorized_key: paramiko.PKey) -> "_SingleKeyAcceptingServer":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "_authorized_key_fingerprint", authorized_key.fingerprint)
        return instance

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        return AUTH_SUCCESSFUL if key.fingerprint == self._authorized_key_fingerprint else AUTH_FAILED


@contextmanager
def _loopback_sshd(
    tmp_path: Path, server: paramiko.ServerInterface
) -> Generator[tuple[RemoteSSHInfo, list[paramiko.Transport]], None, None]:
    """Run an sshd on loopback that authenticates and serves channels as ``server`` decides.

    Yields the ``RemoteSSHInfo`` that addresses it -- real key material, and a
    known_hosts pinning this server's key, so ``_create_ssh_client`` performs a
    real handshake rather than being handed a connection -- along with the
    server-side transports it has accepted, which a caller closes to make the
    host go away mid-test.
    """
    host_key = paramiko.ECDSAKey.generate()
    # The client key mngr itself generates (Ed25519, OpenSSH container).
    key_path, _public_key_path = save_ssh_keypair(tmp_path, "id_ed25519")

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(_SSHD_ACCEPT_POLL_SECONDS)
    port = listener.getsockname()[1]
    # Pinned under OpenSSH's non-default-port spelling, which is what paramiko
    # looks the host up by. Written beside the key, the placement
    # ``_resolve_known_hosts_path`` falls back to.
    (tmp_path / "known_hosts").write_text(f"[127.0.0.1]:{port} {host_key.get_name()} {host_key.get_base64()}\n")

    served: list[paramiko.Transport] = []
    stop_event = threading.Event()

    def accept_loop() -> None:
        while not stop_event.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            transport = paramiko.Transport(connection)
            transport.add_server_key(host_key)
            # Offered the way OpenSSH's default ``Compression yes`` offers it, so
            # whether a connection is compressed is the client's choice alone.
            transport.use_compression(True)
            try:
                transport.start_server(server=server)
            except (paramiko.SSHException, EOFError, ConnectionError) as e:
                # A client that rejects this server's host key hangs up mid-handshake.
                logger.trace("Loopback sshd handshake ended early: {!r}", e)
                transport.close()
                continue
            served.append(transport)

    thread = threading.Thread(target=accept_loop, daemon=True, name="test-loopback-sshd")
    thread.start()
    try:
        yield RemoteSSHInfo(user="root", host="127.0.0.1", port=port, key_path=key_path), served
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        for transport in served:
            transport.close()
        listener.close()


@pytest.mark.timeout(60)
def test_a_real_sshd_refusing_the_inner_port_counts_a_refusal_and_keeps_the_connection(tmp_path: Path) -> None:
    """A refused ``direct-tcpip`` open must be counted, and must not retire the SSH connection.

    The two halves are one judgement. The refusal is only tellable from an
    unreachable host because the transport survives it, so a run that retired
    the connection would also have counted nothing -- and every request against
    a container with a dead service would rebuild the tunnel to learn the same
    thing again.

    The count is read straight after the failed request rather than polled for,
    because the ordering is the contract: the refusal is recorded before the
    accepted socket is closed, precisely so a caller that has observed its own
    failure is guaranteed to see it. A poll here would pass either way.
    """
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, _served):
        manager = SSHTunnelManager()
        try:
            socket_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
            tunnel_key = f"{ssh_info.host}:{ssh_info.port}->127.0.0.1:8000"
            assert manager.get_backend_refusal_count(ssh_info, "127.0.0.1", 8000) == 0

            _connect_and_read_until_closed(socket_path)

            assert manager.get_backend_refusal_count(ssh_info, "127.0.0.1", 8000) == 1
            assert f"{ssh_info.host}:{ssh_info.port}" in manager._connections
            assert manager._tunnel_threads[tunnel_key].is_alive()
        finally:
            manager.cleanup()


@pytest.mark.timeout(60)
def test_a_real_ssh_host_that_goes_away_counts_no_refusal(tmp_path: Path) -> None:
    """A host that stopped answering must not be read as a refused inner port.

    The negative half, and the reason the count cannot simply be "an open
    failed": both failures reach the proxy as nothing but the tunnel socket
    closing. Here the same server, refusing the same way, has had its transport
    taken out from under it -- and that alone has to flip the classification, or
    a vanished machine would be reported as reachable-with-a-dead-service and
    the restart that fixes it withheld.
    """
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, served):
        manager = SSHTunnelManager()
        conn_key = f"{ssh_info.host}:{ssh_info.port}"
        try:
            socket_path = manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
            assert poll_until(lambda: len(served) == 1), "the sshd never accepted the manager's connection"

            served[0].close()
            client_transport = manager._connections[conn_key].get_transport()
            assert client_transport is not None
            assert poll_until(lambda: not client_transport.is_active()), "the client never noticed the host go away"

            _connect_and_read_until_closed(socket_path)

            assert poll_until(lambda: conn_key not in manager._connections), "the dead connection was not retired"
            assert manager.get_backend_refusal_count(ssh_info, "127.0.0.1", 8000) == 0
        finally:
            manager.cleanup()


@pytest.mark.timeout(60)
def test_a_real_sshd_rejecting_the_key_logs_the_offered_key_and_reraises(tmp_path: Path) -> None:
    """A rejected key is logged with what was offered, then propagates unchanged to the caller.

    Driven against a real handshake so the warning is pinned to the exception
    paramiko actually raises for a refusal, not one built by hand -- and so the
    line is checked to survive Sentry's scrubber as actually emitted, quoting
    nothing of paramiko's own wording.
    """
    with _loopback_sshd(tmp_path, _KeyRejectingServer.create()) as (ssh_info, _served):
        offered_fingerprint = paramiko.Ed25519Key.from_private_key_file(str(ssh_info.key_path)).fingerprint
        with capture_loguru("WARNING") as log_output:
            with pytest.raises(paramiko.AuthenticationException):
                _create_ssh_client(ssh_info, is_compressed=False)

    warnings = log_output.getvalue().splitlines()
    assert len(warnings) == 1, warnings
    assert f"SSH login as root on port {ssh_info.port} failed: the server rejected the last key offered" in warnings[0]
    assert f"offered provider-wide key {offered_fingerprint} (file modified " in warnings[0]
    assert "agent key(s)" not in warnings[0]
    assert str(ssh_info.key_path) not in warnings[0]
    # The fingerprint is random base64 that can spell a scrubbed word by chance; the wording is what is pinned.
    assert find_sentry_scrubbed_substrings(warnings[0].replace(offered_fingerprint, "")) == ()


def _write_rsa_pem_key(key_path: Path) -> paramiko.PKey:
    """Write an RSA key in TraditionalOpenSSL PEM, which installs from before mngr generated Ed25519 keys still hold."""
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(str(key_path))
    return key


def _write_ecdsa_pem_key(key_path: Path) -> paramiko.PKey:
    key = paramiko.ECDSAKey.generate()
    key.write_private_key_file(str(key_path))
    return key


@pytest.mark.timeout(60)
@pytest.mark.parametrize("write_key", [_write_rsa_pem_key, _write_ecdsa_pem_key], ids=["rsa", "ecdsa"])
def test_a_real_sshd_rejecting_an_rsa_or_ecdsa_key_reports_the_rejection(
    tmp_path: Path, write_key: Callable[[Path], paramiko.PKey]
) -> None:
    """A rejected RSA or ECDSA key surfaces as paramiko's ``AuthenticationException``, logged with the key offered.

    Handed a key *file*, paramiko tries it as each key class in turn and raises
    only the last failure, which for a rejected RSA key is the Ed25519 loader's
    ``encountered RSA key, expected OPENSSH key``.
    """
    with _loopback_sshd(tmp_path, _KeyRejectingServer.create()) as (ssh_info, _served):
        offered_key = write_key(ssh_info.key_path)
        with capture_loguru("WARNING") as log_output:
            with pytest.raises(paramiko.AuthenticationException, match="Authentication failed"):
                _create_ssh_client(ssh_info, is_compressed=False)

    warnings = log_output.getvalue().splitlines()
    assert len(warnings) == 1, warnings
    assert f"offered provider-wide key {offered_key.fingerprint} (file modified " in warnings[0]
    assert find_sentry_scrubbed_substrings(warnings[0].replace(offered_key.fingerprint, "")) == ()


@pytest.mark.timeout(60)
def test_a_real_sshd_authorizing_an_rsa_pem_key_accepts_it(tmp_path: Path) -> None:
    """The RSA PEM key authenticates when the host authorizes it: its format is not what fails."""
    rsa_key = paramiko.RSAKey.generate(2048)
    with _loopback_sshd(tmp_path, _SingleKeyAcceptingServer.create(rsa_key)) as (ssh_info, _served):
        rsa_key.write_private_key_file(str(ssh_info.key_path))
        client = _create_ssh_client(ssh_info, is_compressed=False)
        try:
            transport = client.get_transport()
            assert transport is not None
            assert transport.is_authenticated()
        finally:
            client.close()


def _running_client_transports() -> set[paramiko.Transport]:
    return {
        thread for thread in threading.enumerate() if isinstance(thread, paramiko.Transport) and not thread.server_mode
    }


@pytest.mark.timeout(60)
def test_a_connection_whose_key_was_rejected_is_closed(tmp_path: Path) -> None:
    """A failed ``connect`` does not leave its transport running."""
    with _loopback_sshd(tmp_path, _KeyRejectingServer.create()) as (ssh_info, _served):
        transports_before = _running_client_transports()
        with pytest.raises(paramiko.AuthenticationException):
            _create_ssh_client(ssh_info, is_compressed=False)

        assert poll_until(lambda: not _running_client_transports() - transports_before), (
            "the failed connection was left open"
        )


@pytest.mark.timeout(60)
def test_a_connection_to_a_host_presenting_an_unpinned_host_key_is_closed(tmp_path: Path) -> None:
    """A host key that does not match the pin fails ``connect`` after the transport is running; it is closed too."""
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, _served):
        pinned_key = paramiko.ECDSAKey.generate()
        (tmp_path / "known_hosts").write_text(
            f"[127.0.0.1]:{ssh_info.port} {pinned_key.get_name()} {pinned_key.get_base64()}\n"
        )
        transports_before = _running_client_transports()
        with pytest.raises(paramiko.BadHostKeyException):
            _create_ssh_client(ssh_info, is_compressed=False)

        assert poll_until(lambda: not _running_client_transports() - transports_before), (
            "the failed connection was left open"
        )


@pytest.mark.timeout(60)
def test_a_host_with_a_key_of_its_own_is_offered_that_key_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's own keys are not offered after the host's key is rejected."""
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    save_ssh_keypair(Path.home() / ".ssh", "id_ed25519")
    server = _KeyRejectingServer.create()
    with _loopback_sshd(tmp_path, server) as (ssh_info, _served):
        configured_key_fingerprint = paramiko.PKey.from_path(ssh_info.key_path).fingerprint
        with pytest.raises(paramiko.AuthenticationException):
            _create_ssh_client(ssh_info, is_compressed=False)

    assert [key.fingerprint for key in server.offered_keys] == [configured_key_fingerprint]


@pytest.mark.timeout(60)
def test_a_credential_deferring_host_authenticates_with_the_users_own_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with no key of its own is offered the user's ``~/.ssh/id_*``, the only credentials it has."""
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    user_key_path, _public_key_path = save_ssh_keypair(Path.home() / ".ssh", "id_ed25519")
    server = _SingleKeyAcceptingServer.create(paramiko.PKey.from_path(user_key_path))
    with _loopback_sshd(tmp_path, server) as (keyed_ssh_info, _served):
        ssh_info = RemoteSSHInfo(
            user=keyed_ssh_info.user,
            host=keyed_ssh_info.host,
            port=keyed_ssh_info.port,
            key_path=Path(""),
            known_hosts_path=tmp_path / "known_hosts",
        )
        client = _create_ssh_client(ssh_info, is_compressed=False)
        try:
            transport = client.get_transport()
            assert transport is not None
            assert transport.is_authenticated()
        finally:
            client.close()


def test_authentication_failure_log_reports_the_login_methods_the_server_allows() -> None:
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=Path(""))
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(
            ssh_info, None, paramiko.BadAuthenticationType("Bad authentication type", ["password"])
        )

    warning = log_output.getvalue()
    assert "failed: the server does not accept public-key logins" in warning
    assert "offered the user's own SSH setup (a host with no key of its own)" in warning
    assert "login methods the server allows: password" in warning


def test_authentication_failure_log_names_the_fallback_for_a_key_that_needs_a_passphrase(tmp_path: Path) -> None:
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=tmp_path / "id_ed25519")
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(ssh_info, None, paramiko.AuthenticationException("Authentication failed."))

    assert "offered the user's own SSH setup (the configured key needs a passphrase): " in log_output.getvalue()


def test_authentication_failure_log_survives_a_key_file_that_has_since_gone(tmp_path: Path) -> None:
    offered_key = paramiko.ECDSAKey.generate()
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=tmp_path / "id_ecdsa")
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(ssh_info, offered_key, paramiko.AuthenticationException("Authentication timeout."))

    warning = log_output.getvalue()
    assert (
        f"offered provider-wide key {offered_key.fingerprint} (file no longer readable: FileNotFoundError)" in warning
    )
    assert "failed: the server did not answer the login in time" in warning
    assert "login methods the server allows: not reported" in warning
    assert find_sentry_scrubbed_substrings(warning.replace(offered_key.fingerprint, "")) == ()


def test_authentication_failure_log_reports_an_encrypted_key_without_tripping_the_scrubber(tmp_path: Path) -> None:
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=tmp_path / "id_rsa")
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(
            ssh_info, None, paramiko.PasswordRequiredException("Private key file is encrypted")
        )

    warning = log_output.getvalue()
    assert "failed: the last key offered is encrypted and no passphrase was given" in warning
    assert find_sentry_scrubbed_substrings(warning) == ()


@pytest.mark.parametrize(
    "relative_key_path",
    ["keys/host_keys/0123abcd/modal_ssh_key", "hosts/host-0123abcd/ssh_key"],
)
def test_authentication_failure_log_names_a_per_host_key_as_such(tmp_path: Path, relative_key_path: str) -> None:
    key_path = tmp_path / relative_key_path
    save_ssh_keypair(key_path.parent, key_path.name)
    offered_key = paramiko.PKey.from_path(key_path)
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=key_path)
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(ssh_info, offered_key, paramiko.AuthenticationException("Authentication failed."))

    assert f"offered per-host key {offered_key.fingerprint} (file modified " in log_output.getvalue()


def test_authentication_failure_log_lists_the_users_own_keys_paramiko_offers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keys behind the user's own SSH setup are listed, so a final error from one of them is not misread."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519").write_text("synthetic\n")
    (tmp_path / ".ssh" / "id_rsa").write_text("synthetic\n")
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=Path(""))
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(ssh_info, None, paramiko.AuthenticationException("Authentication failed."))

    assert (
        "offered the user's own SSH setup (a host with no key of its own): "
        "0 agent key(s), default key files [~/.ssh/id_rsa, ~/.ssh/id_ed25519];"
    ) in log_output.getvalue()


def test_authentication_failure_log_says_when_the_user_has_no_keys_to_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=22, key_path=Path(""))
    with capture_loguru("WARNING") as log_output:
        _log_authentication_failure(ssh_info, None, paramiko.AuthenticationException("Authentication failed."))

    assert "0 agent key(s), default key files [none];" in log_output.getvalue()


@contextmanager
def _loopback_server(
    serve_connection: Callable[[socket.socket], None], thread_name: str
) -> Generator[int, None, None]:
    """Accept connections on a loopback port, handing each to ``serve_connection`` on one background thread.

    Yields the port. The listener and its thread are torn down on exit.
    """
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(_SSHD_ACCEPT_POLL_SECONDS)
    stop_event = threading.Event()

    def accept_loop() -> None:
        while not stop_event.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            serve_connection(connection)

    thread = threading.Thread(target=accept_loop, daemon=True, name=thread_name)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        listener.close()


@contextmanager
def _refusing_sshd(tmp_path: Path) -> Generator[tuple[RemoteSSHInfo, list[paramiko.Transport]], None, None]:
    """Run an sshd on loopback that refuses every ``direct-tcpip`` open.

    Yields the ``RemoteSSHInfo`` that addresses it -- real key material, and a
    known_hosts pinning this server's key, so ``_create_ssh_client`` performs a
    real handshake rather than being handed a connection -- along with the
    server-side transports it has accepted, which a caller closes to make the
    host go away mid-test.
    """
    host_key = paramiko.ECDSAKey.generate()
    key_path = tmp_path / "id_ecdsa"
    paramiko.ECDSAKey.generate().write_private_key_file(str(key_path))
    served: list[paramiko.Transport] = []

    def serve(connection: socket.socket) -> None:
        transport = paramiko.Transport(connection)
        transport.add_server_key(host_key)
        transport.start_server(server=_InnerPortRefusingServer())
        served.append(transport)

    try:
        with _loopback_server(serve, "test-refusing-sshd") as port:
            # Pinned under OpenSSH's non-default-port spelling, which is what paramiko
            # looks the host up by. Written beside the key, the placement
            # ``_resolve_known_hosts_path`` falls back to.
            (tmp_path / "known_hosts").write_text(
                f"[127.0.0.1]:{port} {host_key.get_name()} {host_key.get_base64()}\n"
            )
            yield RemoteSSHInfo(user="root", host="127.0.0.1", port=port, key_path=key_path), served
    finally:
        for transport in served:
            transport.close()


_HANGUP_DRAIN_TIMEOUT_SECONDS: Final[float] = 10.0


def _write_client_key_for_dialing(tmp_path: Path) -> Path:
    """Write a client key and an empty known_hosts beside it, so ``_create_ssh_client`` gets as far as dialing.

    Returns the key's path. For fake hosts that never finish a handshake, so no host key is pinned.
    """
    key_path = tmp_path / "id_ecdsa"
    paramiko.ECDSAKey.generate().write_private_key_file(str(key_path))
    (tmp_path / "known_hosts").write_text("")
    return key_path


@contextmanager
def _sshd_that_hangs_up_after_the_banner(tmp_path: Path) -> Generator[RemoteSSHInfo, None, None]:
    """Run a loopback "sshd" that announces itself and then closes every connection.

    Yields the ``RemoteSSHInfo`` that addresses it.
    """
    key_path = _write_client_key_for_dialing(tmp_path)

    def serve(connection: socket.socket) -> None:
        with connection:
            connection.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
            # Half-close, then read until the client hangs up too: closing
            # with the client's bytes still unread sends an RST rather than a
            # FIN, which paramiko reports as ``ConnectionResetError`` instead
            # of the ``EOFError`` under test.
            connection.shutdown(socket.SHUT_WR)
            connection.settimeout(_HANGUP_DRAIN_TIMEOUT_SECONDS)
            while connection.recv(4096):
                continue

    with _loopback_server(serve, "test-hangup-sshd") as port:
        yield RemoteSSHInfo(user="root", host="127.0.0.1", port=port, key_path=key_path)


@pytest.mark.timeout(60)
def test_create_ssh_client_reports_a_host_that_hangs_up_as_a_host_connect_failure(tmp_path: Path) -> None:
    """A bare ``EOFError`` from paramiko must leave ``_create_ssh_client`` as ``SSHTunnelError``.

    Every caller of the tunnel layer catches ``SSHTunnelError``, ``SSHException``
    and ``OSError``; an ``EOFError`` is none of them, so letting it out would
    kill whichever thread is dialing. ``HOST_CONNECT`` because the host answered and
    then hung up, which is evidence about the host.
    """
    with _sshd_that_hangs_up_after_the_banner(tmp_path) as ssh_info:
        with pytest.raises(SSHTunnelError) as exc_info:
            _create_ssh_client(ssh_info, is_compressed=False)
    assert exc_info.value.phase is SSHTunnelPhase.HOST_CONNECT
    assert isinstance(exc_info.value.__cause__, EOFError)


@pytest.mark.timeout(60)
def test_repairing_against_a_host_that_hangs_up_records_a_failure_instead_of_raising(tmp_path: Path) -> None:
    """The health-check tick must survive a host that hangs up during the handshake.

    The tick runs on the ``reverse-tunnel-health-check`` thread, which has no
    handler of its own: an exception escaping it ends that thread, and with it
    every later repair in the process.
    """
    with _sshd_that_hangs_up_after_the_banner(tmp_path) as ssh_info:
        manager = SSHTunnelManager()
        conn_key = f"{ssh_info.host}:{ssh_info.port}"
        tunnel_key = (conn_key, 8420)
        with manager._lock:
            manager._reverse_tunnels[tunnel_key] = ReverseTunnelInfo(
                ssh_info=ssh_info, local_port=8420, remote_port=5000, requested_remote_port=5000
            )
        try:
            manager._check_and_repair_tunnels()

            with manager._lock:
                assert tunnel_key in manager._failure_state
        finally:
            manager.cleanup()


class _HungUpPortForwardTransport(FakeSSHTransport):
    """A transport still reporting active whose peer hung up under the forward request.

    paramiko raises a bare ``EOFError`` from the write in that window.
    """

    def request_port_forward(self, address: str, port: int, handler: object | None = None) -> int:
        raise EOFError()


def test_setup_reverse_tunnel_reports_a_host_that_hangs_up_mid_request_as_a_host_connect_failure(
    tmp_path: Path,
) -> None:
    """An ``EOFError`` from ``request_port_forward`` must leave as ``SSHTunnelError``, not bare."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create()
    object.__setattr__(fake_client, "_fake_transport", _HungUpPortForwardTransport.create())
    manager = _make_manager_with_fake_connection(ssh_info, fake_client)
    try:
        with pytest.raises(SSHTunnelError) as exc_info:
            manager.setup_reverse_tunnel(ssh_info, local_port=8420)
        assert exc_info.value.phase is SSHTunnelPhase.HOST_CONNECT
        assert isinstance(exc_info.value.__cause__, EOFError)
        assert manager._reverse_tunnels == {}
    finally:
        manager.cleanup()


class _HungUpCancelTransport(FakeSSHTransport):
    """A transport still reporting active whose peer hung up under the cancel request."""

    def global_request(self, kind: str, data: tuple[str, int] | None = None, wait: bool = True) -> None:
        raise EOFError()


def _manager_with_a_tunnel_whose_cancel_hits_eof(tmp_path: Path) -> tuple[SSHTunnelManager, RemoteSSHInfo]:
    """A manager holding one reverse tunnel (local 8420) on a transport whose cancel raises ``EOFError``."""
    ssh_info = _sample_ssh_info(tmp_path)
    fake_client = FakeSSHClient.create()
    object.__setattr__(fake_client, "_fake_transport", _HungUpCancelTransport.create())
    manager = SSHTunnelManager()
    conn_key = f"{ssh_info.host}:{ssh_info.port}"
    _register_reverse_tunnel(
        manager, (conn_key, 8420), ReverseTunnelInfo(ssh_info=ssh_info, local_port=8420, remote_port=5000), fake_client
    )
    return manager, ssh_info


def test_removing_a_reverse_tunnel_whose_host_hung_up_does_not_raise(tmp_path: Path) -> None:
    """Removal is best-effort: a bare ``EOFError`` from the cancel must not escape to the caller.

    Latchkey discovery removes tunnels with no handler around the call, so an
    escaping ``EOFError`` would abort the discovery cycle.
    """
    manager, ssh_info = _manager_with_a_tunnel_whose_cancel_hits_eof(tmp_path)
    try:
        assert manager.remove_reverse_tunnel(ssh_info, 8420)
    finally:
        manager.cleanup()


def test_cleanup_survives_a_host_that_hung_up_under_the_cancel(tmp_path: Path) -> None:
    """A bare ``EOFError`` from the cancel must not stop ``cleanup`` before it closes the connections."""
    manager, _ssh_info = _manager_with_a_tunnel_whose_cancel_hits_eof(tmp_path)

    manager.cleanup()

    assert manager._connections == {}


@pytest.mark.parametrize(
    "host, expected",
    [
        ("localhost", False),
        ("LocalHost", False),
        ("127.0.0.1", False),
        ("127.0.0.2", False),
        ("::1", False),
        ("135.148.168.234", True),
        ("10.0.0.5", True),
        ("2001:db8::1", True),
        ("remote.example.com", True),
    ],
)
def test_compression_is_requested_for_every_host_but_a_loopback_one(host: str, expected: bool) -> None:
    assert _is_compression_worthwhile_for_host(host) is expected


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "is_compressed, expected_algorithm",
    [(True, "zlib@openssh.com"), (False, "none")],
)
def test_create_ssh_client_compresses_the_connection_only_when_asked(
    tmp_path: Path, is_compressed: bool, expected_algorithm: str
) -> None:
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, served):
        client = _create_ssh_client(ssh_info, is_compressed=is_compressed)
        try:
            transport = client.get_transport()
            assert transport is not None
            assert poll_until(lambda: len(served) == 1), "the sshd never accepted the connection"
            # Each side's outgoing direction: requests from the client, responses from the server.
            assert (transport.local_compression, served[0].local_compression) == (
                expected_algorithm,
                expected_algorithm,
            )
        finally:
            client.close()


@pytest.mark.timeout(60)
def test_the_manager_leaves_a_connection_to_a_loopback_host_uncompressed(tmp_path: Path) -> None:
    """The wiring of the host check: the server offers compression, and a loopback connection still declines it."""
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, _served):
        manager = SSHTunnelManager()
        try:
            manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
            transport = manager._connections[f"{ssh_info.host}:{ssh_info.port}"].get_transport()
            assert transport is not None
            assert transport.local_compression == "none"
        finally:
            manager.cleanup()


class _DirectTcpipForwardingServer(paramiko.ServerInterface):
    """An sshd that admits anyone and accepts every ``direct-tcpip`` open, remembering where each one goes."""

    destination_by_channel_id: dict[int, tuple[str, int]]

    @classmethod
    def create(cls) -> "_DirectTcpipForwardingServer":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "destination_by_channel_id", {})
        return instance

    def get_allowed_auths(self, username: str) -> str:
        return "publickey"

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        return AUTH_SUCCESSFUL

    def check_channel_direct_tcpip_request(
        self, chanid: int, origin: tuple[str, int], destination: tuple[str, int]
    ) -> int:
        self.destination_by_channel_id[chanid] = destination
        return OPEN_SUCCEEDED


@contextmanager
def _forwarding_loopback_sshd(tmp_path: Path) -> Generator[RemoteSSHInfo, None, None]:
    """Run a loopback sshd that connects each ``direct-tcpip`` channel to the loopback port it names."""
    server = _DirectTcpipForwardingServer.create()
    stop_event = threading.Event()
    with _loopback_sshd(tmp_path, server) as (ssh_info, served):

        def connect_channels_to_their_destinations() -> None:
            while not stop_event.is_set():
                if not served:
                    stop_event.wait(_SSHD_ACCEPT_POLL_SECONDS)
                    continue
                for transport in tuple(served):
                    channel = transport.accept(timeout=_SSHD_ACCEPT_POLL_SECONDS)
                    if channel is None:
                        continue
                    backend = socket.create_connection(server.destination_by_channel_id[channel.get_id()])
                    threading.Thread(target=relay_data, args=(backend, channel), daemon=True).start()

        thread = threading.Thread(target=connect_channels_to_their_destinations, daemon=True, name="test-sshd-fwd")
        thread.start()
        try:
            yield ssh_info
        finally:
            stop_event.set()
            thread.join(timeout=5.0)


@contextmanager
def _padded_backend(body: bytes) -> Generator[int, None, None]:
    """A loopback backend that answers each connection's request with ``body``, then closes it. Yields its port."""

    def answer(connection: socket.socket) -> None:
        with connection:
            connection.settimeout(_BLOCKED_OPEN_HOLD_SECONDS)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = connection.recv(4096)
                if not chunk:
                    return
                request += chunk
            connection.sendall(b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\n" + body)

    def accept(connection: socket.socket) -> None:
        threading.Thread(target=answer, args=(connection,), daemon=True).start()

    with _loopback_server(accept, "test-backend") as port:
        yield port


@pytest.mark.timeout(60)
def test_a_compressed_connection_carries_a_response_intact(tmp_path: Path) -> None:
    body = b"const padding = 'compressible';\n" * 6000
    with _padded_backend(body) as backend_port, _forwarding_loopback_sshd(tmp_path) as ssh_info:
        client = _create_ssh_client(ssh_info, is_compressed=True)
        try:
            transport = client.get_transport()
            assert transport is not None
            channel = transport.open_channel("direct-tcpip", ("127.0.0.1", backend_port), ("127.0.0.1", 0))
            channel.settimeout(10.0)
            channel.sendall(b"GET / HTTP/1.0\r\n\r\n")
            response = b""
            while chunk := channel.recv(65536):
                response += chunk
            channel.close()

            assert transport.local_compression == "zlib@openssh.com"
            assert response.partition(b"\r\n\r\n")[2] == body
        finally:
            client.close()


# How long a tunnel to an answering host may take while another host's connect
# hangs. Must stay well under paramiko's 15s banner timeout, which is when a
# connect to a host that accepts and never answers finally gives up: a manager
# that set the second tunnel up behind the first would deliver it just then.
_UNBLOCKED_TUNNEL_SETUP_BUDGET_SECONDS: Final[float] = 5.0

# How long a test host holds a connection (or a login) before letting it go on
# its own, in case a test never releases it. Above the banner timeout, so the
# release is the test's doing rather than the host's.
_TEST_HOST_HOLD_SECONDS: Final[float] = 30.0


@contextmanager
def _ssh_host_that_never_answers(
    tmp_path: Path,
) -> Generator[tuple[RemoteSSHInfo, list[socket.socket], threading.Event], None, None]:
    """Run a loopback "sshd" that accepts each connection and sends nothing, the way a firewalled or wedged host stalls.

    Yields the ``RemoteSSHInfo`` that addresses it, the dials it has accepted
    so far, and an event that hangs up on every held connection when set.
    """
    key_path = _write_client_key_for_dialing(tmp_path)
    dials: list[socket.socket] = []
    hang_up = threading.Event()

    def hold(connection: socket.socket) -> None:
        with connection:
            dials.append(connection)
            hang_up.wait(timeout=_TEST_HOST_HOLD_SECONDS)

    with _loopback_server(hold, "test-silent-sshd") as port:
        try:
            yield RemoteSSHInfo(user="root", host="127.0.0.1", port=port, key_path=key_path), dials, hang_up
        finally:
            hang_up.set()


@pytest.mark.timeout(60)
@_FORWARD_AND_REVERSE_TUNNEL_BUILDS
def test_a_host_whose_ssh_connect_hangs_does_not_hold_up_a_tunnel_to_another_host(
    tmp_path: Path, build_tunnel: Callable[[SSHTunnelManager, RemoteSSHInfo], object]
) -> None:
    """One workspace whose host never answers must not stall the tunnels to every other workspace."""
    (tmp_path / "silent").mkdir()
    (tmp_path / "answering").mkdir()
    with (
        _ssh_host_that_never_answers(tmp_path / "silent") as (silent_info, silent_dials, hang_up),
        _loopback_sshd(tmp_path / "answering", _InnerPortRefusingServer()) as (answering_info, _served),
    ):
        manager = SSHTunnelManager()
        silent_failures: list[Exception] = []

        def request_the_silent_host() -> None:
            try:
                build_tunnel(manager, silent_info)
            except (SSHTunnelError, paramiko.SSHException, OSError) as e:
                silent_failures.append(e)

        silent_request = threading.Thread(target=request_the_silent_host, daemon=True)
        answering_paths: list[Path] = []
        answering_request = threading.Thread(
            target=lambda: answering_paths.append(manager.get_tunnel_socket_path(answering_info, "127.0.0.1", 8000)),
            daemon=True,
        )
        try:
            silent_request.start()
            assert poll_until(lambda: len(silent_dials) == 1, timeout=10.0), "the request never dialed the silent host"

            answering_request.start()
            answering_request.join(timeout=_UNBLOCKED_TUNNEL_SETUP_BUDGET_SECONDS)

            assert not answering_request.is_alive(), "the tunnel to the answering host waited on the silent one"
            assert silent_request.is_alive(), "the silent host's connect ended before the check, so it proved nothing"
            assert len(answering_paths) == 1 and answering_paths[0].exists()
        finally:
            hang_up.set()
            silent_request.join(timeout=10.0)
            manager.cleanup()
        assert len(silent_failures) == 1


@pytest.mark.timeout(60)
def test_requests_queued_behind_a_host_that_never_answers_share_its_one_failed_connect(tmp_path: Path) -> None:
    """Each request waiting on a dead host's connect fails with it, rather than dialing again one timeout after another."""
    with _ssh_host_that_never_answers(tmp_path) as (ssh_info, dials, hang_up):
        manager = SSHTunnelManager()
        conn_key = f"{ssh_info.host}:{ssh_info.port}"
        failures: list[Exception] = []

        def request_a_tunnel(remote_port: int) -> None:
            try:
                manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", remote_port)
            except (SSHTunnelError, paramiko.SSHException, OSError) as e:
                failures.append(e)

        requests = [
            threading.Thread(target=request_a_tunnel, args=(remote_port,), daemon=True)
            for remote_port in (8000, 9000, 9001)
        ]
        try:
            requests[0].start()
            assert poll_until(lambda: len(dials) == 1, timeout=10.0), "the first request never dialed the host"
            for request in requests[1:]:
                request.start()

            def are_all_requests_waiting_on_the_host() -> bool:
                with manager._lock:
                    slot = manager._host_setup_slots.get(conn_key)
                    return slot is not None and slot.occupant_count == len(requests)

            assert poll_until(are_all_requests_waiting_on_the_host, timeout=10.0)

            hang_up.set()
            for request in requests:
                request.join(timeout=10.0)
                assert not request.is_alive()

            assert len(failures) == len(requests)
            assert len(dials) == 1, "a queued request dialed the host again instead of sharing the failed connect"
            # Callers classify a failure by its type and phase, so the requests
            # that waited must see what the one that dialed saw.
            assert all(failure is failures[0] for failure in failures)
        finally:
            hang_up.set()
            manager.cleanup()


@pytest.mark.timeout(60)
def test_a_request_that_waited_through_a_failed_then_a_successful_connect_dials_rather_than_failing(
    tmp_path: Path,
) -> None:
    """A failed connect stops being handed to queued requests once a later connect to the host succeeds."""
    with _loopback_sshd(tmp_path, _InnerPortRefusingServer()) as (ssh_info, served):
        manager = SSHTunnelManager()
        slot = _HostSetupSlot()
        # Tickets made by hand, since which of several waiting threads takes the
        # host's turn next is up to the lock: this one arrived first and is
        # served last.
        queued_ticket = _HostSetupTicket(ssh_info=ssh_info, slot=slot, failed_connect_count_on_arrival=0)
        keyless_info = RemoteSSHInfo(
            user=ssh_info.user, host=ssh_info.host, port=ssh_info.port, key_path=tmp_path / "absent_key"
        )
        try:
            with pytest.raises(SSHTunnelError):
                manager._get_or_create_connection(
                    _HostSetupTicket(ssh_info=keyless_info, slot=slot, failed_connect_count_on_arrival=0)
                )
            later_ticket = _HostSetupTicket(
                ssh_info=ssh_info, slot=slot, failed_connect_count_on_arrival=slot.failed_connect_count
            )
            later_client, _established_at = manager._get_or_create_connection(later_ticket)
            later_client.close()

            client, _established_at = manager._get_or_create_connection(queued_ticket)

            assert client is not later_client
            transport = client.get_transport()
            assert transport is not None and transport.is_active()
            assert len(served) == 2
        finally:
            manager.cleanup()


class _ConnectHoldingTunnelManager(SSHTunnelManager):
    """Hands the first request the cached connection, then holds every later connect until released."""

    _connects_started: int = PrivateAttr(default=0)
    _held_connect_arrived: threading.Event = PrivateAttr(default_factory=threading.Event)
    _release_held_connects: threading.Event = PrivateAttr(default_factory=threading.Event)

    def _get_or_create_connection(self, ticket: _HostSetupTicket) -> tuple[paramiko.SSHClient, ClockReading | None]:
        with self._lock:
            self._connects_started += 1
            is_held = self._connects_started > 1
        if is_held:
            self._held_connect_arrived.set()
            self._release_held_connects.wait(timeout=_TEST_HOST_HOLD_SECONDS)
        return super()._get_or_create_connection(ticket)


@_FORWARD_AND_REVERSE_TUNNEL_BUILDS
def test_a_tunnel_that_is_up_is_handed_out_while_another_tunnel_to_its_host_is_being_set_up(
    tmp_path: Path, build_tunnel: Callable[[SSHTunnelManager, RemoteSSHInfo], object]
) -> None:
    """A request for a working tunnel must not wait behind a slow setup of a different endpoint on the same host."""
    ssh_info = _sample_ssh_info(tmp_path)
    manager = _ConnectHoldingTunnelManager()
    with manager._lock:
        manager._connections[f"{ssh_info.host}:{ssh_info.port}"] = FakeSSHClient.create(active=True)
    other_endpoint_request = threading.Thread(
        target=lambda: manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 9000), daemon=True
    )
    try:
        built = build_tunnel(manager, ssh_info)
        other_endpoint_request.start()
        assert manager._held_connect_arrived.wait(timeout=10.0), "the other endpoint's setup never reached its connect"

        reused: list[object] = []
        reuse_request = threading.Thread(target=lambda: reused.append(build_tunnel(manager, ssh_info)), daemon=True)
        reuse_request.start()
        reuse_request.join(timeout=_UNBLOCKED_TUNNEL_SETUP_BUDGET_SECONDS)

        assert not reuse_request.is_alive(), "the working tunnel waited on the other endpoint's setup"
        assert reused == [built]
    finally:
        manager._release_held_connects.set()
        other_endpoint_request.join(timeout=10.0)
        manager.cleanup()


class _LoginHoldingServer(_InnerPortRefusingServer):
    """An ``_InnerPortRefusingServer`` that holds every login until released, counting each one."""

    login_count: int
    release_logins: threading.Event

    @classmethod
    def create(cls) -> "_LoginHoldingServer":
        instance = cls.__new__(cls)
        object.__setattr__(instance, "login_count", 0)
        object.__setattr__(instance, "release_logins", threading.Event())
        return instance

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        object.__setattr__(self, "login_count", self.login_count + 1)
        self.release_logins.wait(timeout=_TEST_HOST_HOLD_SECONDS)
        return super().check_auth_publickey(username, key)


# How long a second request gets to dial a connection of its own while the
# first request's login is held. A manager that shares the connection never
# dials, so this only bounds how quickly a wrong one is caught.
_SECOND_DIAL_WINDOW_SECONDS: Final[float] = 2.0


@pytest.mark.timeout(60)
@pytest.mark.parametrize("second_remote_port", [8000, 9000], ids=["same-endpoint", "other-endpoint"])
def test_concurrent_tunnel_requests_to_one_host_share_one_connection_and_one_listener_per_endpoint(
    tmp_path: Path, second_remote_port: int
) -> None:
    """Requests that arrive while the host's connection is still being made wait for it rather than dialing their own."""
    server = _LoginHoldingServer.create()
    with _loopback_sshd(tmp_path, server) as (ssh_info, served):
        manager = SSHTunnelManager()
        socket_paths: list[Path] = []
        requests = [
            threading.Thread(
                target=lambda port=remote_port: socket_paths.append(
                    manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", port)
                ),
                daemon=True,
            )
            for remote_port in (8000, second_remote_port)
        ]
        try:
            requests[0].start()
            assert poll_until(lambda: server.login_count == 1, timeout=10.0), "the first request never logged in"
            requests[1].start()
            assert not poll_until(lambda: server.login_count > 1, timeout=_SECOND_DIAL_WINDOW_SECONDS), (
                "the second request dialed a connection of its own"
            )

            server.release_logins.set()
            for request in requests:
                request.join(timeout=10.0)
                assert not request.is_alive()

            assert len(socket_paths) == 2
            assert len(served) == 1
            running_accept_loops = [
                thread
                for thread in threading.enumerate()
                if thread.name.startswith(f"ssh-tunnel-{ssh_info.host}:{ssh_info.port}->")
            ]
            assert len(running_accept_loops) == len({8000, second_remote_port})
        finally:
            server.release_logins.set()
            manager.cleanup()


@pytest.mark.timeout(60)
def test_a_connection_finished_after_cleanup_is_closed_rather_than_kept(tmp_path: Path) -> None:
    """Cleanup does not wait on a connect in flight, so the connection that connect makes must not outlive it."""
    server = _LoginHoldingServer.create()
    with _loopback_sshd(tmp_path, server) as (ssh_info, served):
        manager = SSHTunnelManager()
        failures: list[SSHTunnelError] = []

        def request_a_tunnel() -> None:
            try:
                manager.get_tunnel_socket_path(ssh_info, "127.0.0.1", 8000)
            except SSHTunnelError as e:
                failures.append(e)

        request = threading.Thread(target=request_a_tunnel, daemon=True)
        try:
            request.start()
            assert poll_until(lambda: server.login_count == 1, timeout=10.0), "the request never logged in"
            manager.cleanup()

            server.release_logins.set()
            request.join(timeout=10.0)
            assert not request.is_alive()

            assert len(failures) == 1 and failures[0].phase == SSHTunnelPhase.LOCAL_SETUP
            with manager._lock:
                assert manager._connections == {}
            assert poll_until(lambda: not served[0].is_active(), timeout=10.0), "the connection was left open"
        finally:
            server.release_logins.set()
            manager.cleanup()


class _CleanedUpMidSetupManager(SSHTunnelManager):
    """Runs :meth:`cleanup` the moment a tunnel being set up has been handed its connection."""

    def _get_or_create_connection(self, ticket: _HostSetupTicket) -> tuple[paramiko.SSHClient, ClockReading | None]:
        connection = super()._get_or_create_connection(ticket)
        self.cleanup()
        return connection


@_FORWARD_AND_REVERSE_TUNNEL_BUILDS
def test_a_tunnel_whose_setup_outlives_cleanup_raises_and_leaves_nothing_behind(
    tmp_path: Path, build_tunnel: Callable[[SSHTunnelManager, RemoteSSHInfo], object]
) -> None:
    """Cleanup does not wait for a setup over a connection it found cached, so that setup must not record a tunnel after it."""
    ssh_info = _sample_ssh_info(tmp_path)
    manager = _CleanedUpMidSetupManager()
    fake_client = FakeSSHClient.create(active=True)
    with manager._lock:
        manager._connections[f"{ssh_info.host}:{ssh_info.port}"] = fake_client
    try:
        with pytest.raises(SSHTunnelError) as exc_info:
            build_tunnel(manager, ssh_info)

        assert exc_info.value.phase == SSHTunnelPhase.LOCAL_SETUP
        with manager._lock:
            assert manager._tunnel_socket_paths == {}
            assert manager._reverse_tunnels == {}
            assert manager._reverse_forward_dispatchers == {}
            assert manager._tmpdir is None
        assert fake_client.get_transport()._port_forward_calls == []
    finally:
        manager.cleanup()


@_FORWARD_AND_REVERSE_TUNNEL_BUILDS
def test_a_tunnel_requested_after_cleanup_never_dials_the_host(
    tmp_path: Path, build_tunnel: Callable[[SSHTunnelManager, RemoteSSHInfo], object]
) -> None:
    """A setup that reaches the host's turn once cleanup has started fails at once, rather than waiting on a dial."""
    with _ssh_host_that_never_answers(tmp_path) as (ssh_info, dials, _hang_up):
        manager = SSHTunnelManager()
        manager.cleanup()

        with pytest.raises(SSHTunnelError) as exc_info:
            build_tunnel(manager, ssh_info)

        assert exc_info.value.phase == SSHTunnelPhase.LOCAL_SETUP
        assert dials == []


class _CleanedUpDuringRepairManager(_FakeReverseTunnelManager):
    """Runs :meth:`cleanup` from inside each repair, as a repair still connecting when cleanup stops waiting on it sees."""

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        self.cleanup()
        return super().setup_reverse_tunnel(ssh_info, local_port, remote_port, agent_id)


def test_a_repair_pass_stops_and_records_nothing_once_cleanup_has_started(tmp_path: Path) -> None:
    """The repair pass outliving cleanup's wait on it must not go on to dial the other broken tunnels' hosts."""
    manager = _CleanedUpDuringRepairManager()
    manager._setup_raise = SSHTunnelError("simulated failure", SSHTunnelPhase.HOST_CONNECT)
    ssh_info = _sample_ssh_info(tmp_path)
    with manager._lock:
        for local_port in (8420, 8421):
            manager._reverse_tunnels[("192.0.2.1:22", local_port)] = ReverseTunnelInfo(
                ssh_info=ssh_info, local_port=local_port, remote_port=5000
            )

    manager._check_and_repair_tunnels()

    assert len(manager._setup_calls) == 1
    with manager._lock:
        assert manager._failure_state == {}
