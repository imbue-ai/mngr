"""Unit tests for OuterHost and the outer-host accessors."""

import errno
import os
import shlex
import stat
import subprocess
import threading
import time
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any
from typing import Final
from typing import cast

import pytest
from paramiko import AuthenticationException
from paramiko import BadAuthenticationType
from paramiko import ChannelException
from paramiko import SFTPAttributes
from paramiko import SFTPClient
from paramiko import SFTPError
from paramiko import SSHException
from paramiko import Transport
from paramiko.ssh_exception import NoValidConnectionsError
from pydantic import Field
from pyinfra.api.command import StringCommand
from pyinfra.api.exceptions import ConnectError
from pyinfra.api.host import Host as PyinfraHost
from pyinfra.connectors.ssh_util import raise_connect_error
from pyinfra.connectors.util import CommandOutput

from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.imbue_common.profiling import drain_events
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import CommandStartError
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectAbandonedError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import LocalFileDescriptorsExhaustedError
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.outer_host import OuterHost
from imbue.mngr.hosts.outer_host import _build_exec_write_command
from imbue.mngr.hosts.outer_host import _connect_pyinfra_host_retrying_transient_handshake_failures
from imbue.mngr.hosts.outer_host import _is_remote_directory
from imbue.mngr.hosts.outer_host import _is_transient_ssh_connect_error
from imbue.mngr.hosts.outer_host import _prepend_env_exports
from imbue.mngr.hosts.outer_host import _sftp_walk
from imbue.mngr.hosts.outer_host import create_local_pyinfra_host
from imbue.mngr.hosts.outer_host import create_ssh_pyinfra_host_using_user_config
from imbue.mngr.hosts.outer_host import is_ssh_auth_timeout
from imbue.mngr.hosts.outer_host import is_transient_ssh_error
from imbue.mngr.hosts.outer_host import is_unreachable_peer_connect_error
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import PyinfraConnector
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.providers.ssh_utils import create_pyinfra_host
from imbue.mngr.utils.command_logging import commands_kept_out_of_logs
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_loguru


def test_outer_host_satisfies_outer_host_interface(local_outer_host: OuterHost) -> None:
    """A constructed OuterHost is an instance of OuterHostInterface."""
    assert isinstance(local_outer_host, OuterHostInterface)


def test_ensure_connected_wraps_paramiko_value_error(temp_mngr_ctx: MngrContext) -> None:
    """paramiko's bare ValueError on connect is surfaced as a structured HostConnectionError.

    A malformed or half-written ``.pub`` next to the private key makes paramiko's
    per-connection certificate probe raise ``ValueError: Not enough fields for
    public blob``. It must become a ``MngrError`` so best-effort callers (e.g.
    host discovery) treat it as a per-host connection failure rather than letting
    it abort the whole operation.
    """

    class _ConnectFailingHost:
        name = "fake-host"
        connector_cls = PyinfraHost
        connected = False

        def connect(self, raise_exceptions: bool = False) -> None:
            raise ValueError("Not enough fields for public blob")

    connector = PyinfraConnector(cast(PyinfraHost, _ConnectFailingHost()))
    outer = OuterHost(id=HostId.generate(), connector=connector, mngr_ctx=temp_mngr_ctx)

    with pytest.raises(HostConnectionError, match="Not enough fields for public blob"):
        outer._ensure_connected()


def test_prepend_env_exports_none_or_empty_is_unchanged() -> None:
    """No env vars -> the command is returned untouched."""
    assert _prepend_env_exports("docker build .", None) == "docker build ."
    assert _prepend_env_exports("docker build .", {}) == "docker build ."


def test_prepend_env_exports_uses_export_so_var_survives_compound_command() -> None:
    """Env vars must be ``export``ed, not bare ``KEY=VAL`` prefixed.

    A bare ``KEY=VAL command`` prefix only applies to the single simple command
    it precedes, so for a compound command like ``install && depot build`` the
    var would be gone by the time ``depot build`` runs. ``export KEY=VAL &&``
    sets it in the shell environment for the whole chain.
    """
    compound = "test -x /root/.depot/bin/depot || curl x | sh && /root/.depot/bin/depot build"
    result = _prepend_env_exports(compound, {"DEPOT_TOKEN": "depot_secret"})
    # The export must come first and chain into the whole command with &&, so
    # the var is in scope for the trailing ``depot build`` after the ``&&``/``||``.
    # (shlex.quote leaves the safe KEY=VAL unquoted.)
    assert result == "export DEPOT_TOKEN=depot_secret && " + compound
    # Must not use a bare ``KEY=VAL`` assignment prefix.
    assert not result.startswith("DEPOT_TOKEN=")


def test_prepend_env_exports_quotes_values_with_shell_metacharacters() -> None:
    """Values containing shell metacharacters are shlex-quoted so they can't break out."""
    result = _prepend_env_exports("run", {"TOK": "a b;rm -rf /"})
    assert result == "export 'TOK=a b;rm -rf /' && run"


def test_outer_host_local_is_local(local_outer_host: OuterHost) -> None:
    """An OuterHost wrapping a local pyinfra connector reports is_local=True."""
    assert local_outer_host.is_local is True


def test_outer_host_local_get_ssh_connection_info_is_none(local_outer_host: OuterHost) -> None:
    """Local OuterHost has no SSH connection info."""
    assert local_outer_host.get_ssh_connection_info() is None


def test_outer_host_local_get_ssh_known_hosts_path_is_none(local_outer_host: OuterHost) -> None:
    """Local OuterHost has no host key to pin."""
    assert local_outer_host.get_ssh_known_hosts_path() is None


def test_outer_host_remote_get_ssh_known_hosts_path_reads_the_connector_host_data(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """A remote OuterHost surfaces the known_hosts file its connector was provisioned with."""
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    known_hosts_path = tmp_path / "known_hosts"
    known_hosts_path.write_text("[203.0.113.5]:22 ssh-ed25519 AAAA-irrelevant")
    pyinfra_host = create_pyinfra_host(
        hostname="203.0.113.5",
        port=22,
        private_key_path=key_path,
        known_hosts_path=known_hosts_path,
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(pyinfra_host),
        mngr_ctx=temp_mngr_ctx,
    )
    assert outer.get_ssh_known_hosts_path() == known_hosts_path


def test_outer_host_remote_get_ssh_known_hosts_path_treats_dev_null_as_unpinned(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """/dev/null means host-key checking was explicitly disabled, so no pin file is reported."""
    key_path = tmp_path / "ssh_key"
    key_path.write_text("irrelevant-key-material")
    pyinfra_host = create_pyinfra_host(
        hostname="203.0.113.5",
        port=22,
        private_key_path=key_path,
        known_hosts_path=Path("/dev/null"),
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(pyinfra_host),
        mngr_ctx=temp_mngr_ctx,
    )
    assert outer.get_ssh_known_hosts_path() is None


def test_outer_host_local_executes_command(local_outer_host: OuterHost) -> None:
    """A local OuterHost can run a shell command and capture stdout."""
    result = local_outer_host.execute_idempotent_command("echo hello-from-outer")
    assert result.success
    assert "hello-from-outer" in result.stdout


def test_outer_host_logs_the_command_it_runs(local_outer_host: OuterHost) -> None:
    """Ordinarily the command text is traced in full -- the control for the suppression test."""
    with capture_loguru(level="TRACE") as log_output:
        local_outer_host.execute_idempotent_command("echo marker-51803")
    assert "marker-51803" in log_output.getvalue()


def test_outer_host_keeps_a_secret_bearing_command_out_of_the_logs(local_outer_host: OuterHost) -> None:
    secret_command = "echo marker-84416"
    with capture_loguru(level="TRACE") as log_output:
        with commands_kept_out_of_logs("a script carrying a key"):
            result = local_outer_host.execute_idempotent_command(secret_command)
    assert result.success
    logged = log_output.getvalue()
    assert "marker-84416" not in logged
    assert f"<a script carrying a key, {len(secret_command)} bytes, not logged>" in logged


def test_outer_host_list_directory_local(local_outer_host: OuterHost, tmp_path: Path) -> None:
    """list_directory on a local OuterHost reports entries with absolute paths and types."""
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "nested.txt").write_text("n")
    (root / "top.txt").write_text("t")

    # Non-recursive: only the immediate children.
    shallow = {entry.path: entry.file_type for entry in local_outer_host.list_directory(root)}
    assert shallow == {
        str(root / "sub"): FileType.DIRECTORY,
        str(root / "top.txt"): FileType.FILE,
    }

    # Recursive: descends into subdirectories and reports the full tree with types.
    deep = {entry.path: entry.file_type for entry in local_outer_host.list_directory(root, recursive=True)}
    assert deep == {
        str(root / "sub"): FileType.DIRECTORY,
        str(root / "sub" / "nested.txt"): FileType.FILE,
        str(root / "top.txt"): FileType.FILE,
    }

    # A local host surfaces a mode string for each entry.
    perms_by_path = {entry.path: entry.permissions for entry in local_outer_host.list_directory(root)}
    top_perms = perms_by_path[str(root / "top.txt")]
    sub_perms = perms_by_path[str(root / "sub")]
    assert top_perms is not None and top_perms.startswith("-")
    assert sub_perms is not None and sub_perms.startswith("d")

    # A missing directory yields an empty list rather than raising.
    assert local_outer_host.list_directory(root / "does-not-exist") == []


def test_outer_host_list_directory_local_symlink_classified_as_symlink(
    local_outer_host: OuterHost, tmp_path: Path
) -> None:
    """A symlink is classified as SYMLINK (lstat semantics) and not descended into.

    The classifier reports the link's own type rather than its target's, so a
    symlink to a directory is SYMLINK -- matching the remote SFTP path, which
    also reads symlink attributes rather than following them.
    """
    root = tmp_path / "tree"
    (root / "real_dir").mkdir(parents=True)
    (root / "link").symlink_to(root / "real_dir")

    entries = {entry.path: entry for entry in local_outer_host.list_directory(root)}
    assert entries[str(root / "real_dir")].file_type == FileType.DIRECTORY
    assert entries[str(root / "link")].file_type == FileType.SYMLINK
    # The symlink's mode string starts with 'l'.
    link_perms = entries[str(root / "link")].permissions
    assert link_perms is not None and link_perms.startswith("l")

    # Recursing does not follow the symlink (no entries appear under it).
    deep_paths = {entry.path for entry in local_outer_host.list_directory(root, recursive=True)}
    assert not any(p.startswith(str(root / "link") + "/") for p in deep_paths)


class _FakeSftpAttr:
    """Minimal stand-in for a paramiko SFTPAttributes entry."""

    def __init__(self, filename: str, st_mode: int | None, st_mtime: int = 0, st_size: int = 0) -> None:
        self.filename = filename
        self.st_mode = st_mode
        self.st_mtime = st_mtime
        self.st_size = st_size


class _FakeSftp:
    """A fake SFTP client whose ``listdir_attr`` serves a fixed directory tree.

    Lets ``_sftp_walk`` be tested without a network: a directory not present in
    the map raises ``IOError`` (as paramiko does for a missing dir).
    """

    def __init__(self, entries_by_dir: dict[str, list[_FakeSftpAttr]]) -> None:
        self._entries_by_dir = entries_by_dir

    def listdir_attr(self, path: str) -> list[_FakeSftpAttr]:
        if path not in self._entries_by_dir:
            raise IOError(f"No such directory: {path}")
        return self._entries_by_dir[path]


def test_sftp_walk_classifies_types_permissions_and_recurses() -> None:
    """_sftp_walk classifies the full type set from st_mode, fills permissions, and
    recurses into directories but not symlinks -- matching the local listing."""
    sftp = _FakeSftp(
        {
            "/base": [
                _FakeSftpAttr("sub", stat.S_IFDIR | 0o755),
                _FakeSftpAttr("f.txt", stat.S_IFREG | 0o644, st_size=5),
                _FakeSftpAttr("link", stat.S_IFLNK | 0o777),
                _FakeSftpAttr("pipe", stat.S_IFIFO | 0o644),
            ],
            "/base/sub": [
                _FakeSftpAttr("nested.txt", stat.S_IFREG | 0o600, st_size=3),
            ],
            # Present but must never be listed: a symlink is not descended into.
            "/base/link": [_FakeSftpAttr("should_not_appear", stat.S_IFREG | 0o644)],
        }
    )

    entries = {e.path: e for e in _sftp_walk(cast(Any, sftp), "/base", recursive=True)}

    assert entries["/base/sub"].file_type == FileType.DIRECTORY
    assert entries["/base/f.txt"].file_type == FileType.FILE
    assert entries["/base/link"].file_type == FileType.SYMLINK
    assert entries["/base/pipe"].file_type == FileType.PIPE
    # Permissions are the stat.filemode string.
    assert entries["/base/f.txt"].permissions == "-rw-r--r--"
    assert entries["/base/sub"].permissions is not None
    assert entries["/base/sub"].permissions.startswith("d")
    assert entries["/base/link"].permissions is not None
    assert entries["/base/link"].permissions.startswith("l")
    # Recursion descended into the directory...
    assert entries["/base/sub/nested.txt"].file_type == FileType.FILE
    # ...but not into the symlink.
    assert not any(p.startswith("/base/link/") for p in entries)


def test_sftp_walk_missing_dir_returns_empty() -> None:
    """A directory that cannot be listed yields no entries rather than raising."""
    assert _sftp_walk(cast(Any, _FakeSftp({})), "/nope", recursive=True) == []


def test_sftp_walk_without_st_mode_falls_back_to_file() -> None:
    """When SFTP omits st_mode, the entry classifies as FILE with no permissions."""
    sftp = _FakeSftp({"/base": [_FakeSftpAttr("x", None)]})
    [entry] = _sftp_walk(cast(Any, sftp), "/base", recursive=False)
    assert entry.file_type == FileType.FILE
    assert entry.permissions is None


def test_host_is_outer_host_interface() -> None:
    """A regular Host is also an OuterHostInterface (so providers can return Host as outer)."""
    assert issubclass(Host, OuterHostInterface)


def test_outer_host_get_name_strips_at_prefix(local_outer_host: OuterHost) -> None:
    """OuterHost.get_name strips the leading '@' that pyinfra uses for local connectors."""
    name = local_outer_host.get_name()
    assert not str(name).startswith("@")
    assert str(name) == "local"


def test_create_ssh_pyinfra_host_carries_user_and_port() -> None:
    """The SSH-pyinfra-host helper sets ssh_user and ssh_port on host data."""
    pyinfra_host = create_ssh_pyinfra_host_using_user_config(
        hostname="example.com",
        port=2222,
        user="alice",
    )
    assert pyinfra_host.data.get("ssh_user") == "alice"
    assert pyinfra_host.data.get("ssh_port") == 2222


def test_create_ssh_pyinfra_host_no_key_set() -> None:
    """The SSH-pyinfra-host helper does NOT set ssh_key (deferred to user's ~/.ssh)."""
    pyinfra_host = create_ssh_pyinfra_host_using_user_config(hostname="example.com")
    assert pyinfra_host.data.get("ssh_key") is None


def test_outer_host_streaming_local_calls_on_line_per_line(local_outer_host: OuterHost) -> None:
    """execute_streaming_command on a local OuterHost calls on_line for each output line."""
    received: list[str] = []
    result = local_outer_host.execute_streaming_command(
        "printf 'one\\ntwo\\nthree\\n'",
        received.append,
    )
    assert result.success
    assert received == ["one", "two", "three"]
    # The full stdout should also be captured in the result.
    assert "one" in result.stdout
    assert "three" in result.stdout


def test_outer_host_streaming_local_captures_failure(local_outer_host: OuterHost) -> None:
    """execute_streaming_command surfaces non-zero exit codes via CommandResult.success."""
    received: list[str] = []
    result = local_outer_host.execute_streaming_command(
        "echo before-fail; exit 7",
        received.append,
    )
    assert not result.success
    assert "before-fail" in received


def test_outer_host_streaming_local_streams_stderr(local_outer_host: OuterHost) -> None:
    """stderr lines also reach on_line and end up on the result.stderr field."""
    received: list[str] = []
    result = local_outer_host.execute_streaming_command(
        "echo to-stdout; echo to-stderr 1>&2",
        received.append,
    )
    assert result.success
    assert "to-stdout" in received
    assert "to-stderr" in received
    assert "to-stdout" in result.stdout
    assert "to-stderr" in result.stderr


def test_outer_host_stateful_streaming_calls_on_output_per_line(local_outer_host: OuterHost) -> None:
    """execute_stateful_command with on_output streams each stdout line (is_stdout=True) live."""
    received: list[tuple[str, bool]] = []
    result = local_outer_host.execute_stateful_command(
        "printf 'one\\ntwo\\nthree\\n'",
        on_output=lambda line, is_stdout: received.append((line, is_stdout)),
    )
    assert result.success
    assert received == [("one", True), ("two", True), ("three", True)]
    # The full stdout is still returned in the result for callers that parse it.
    assert "one" in result.stdout
    assert "three" in result.stdout


def test_outer_host_stateful_streaming_distinguishes_stdout_and_stderr(local_outer_host: OuterHost) -> None:
    """The on_output is_stdout flag separates the two streams (defeated by the old buffered path)."""
    received: list[tuple[str, bool]] = []
    result = local_outer_host.execute_stateful_command(
        "echo to-stdout; echo to-stderr 1>&2",
        on_output=lambda line, is_stdout: received.append((line, is_stdout)),
    )
    assert result.success
    assert ("to-stdout", True) in received
    assert ("to-stderr", False) in received
    assert "to-stdout" in result.stdout
    assert "to-stderr" in result.stderr


def test_outer_host_stateful_streaming_honors_cwd(local_outer_host: OuterHost, tmp_path: Path) -> None:
    """The streaming stateful path runs in the requested cwd."""
    received: list[str] = []
    result = local_outer_host.execute_stateful_command(
        "pwd",
        cwd=tmp_path,
        on_output=lambda line, _is_stdout: received.append(line),
    )
    assert result.success
    # Resolve both sides: macOS /tmp is a symlink to /private/tmp, so the shell's
    # pwd may differ textually from tmp_path without resolving.
    assert Path(received[0]).resolve() == tmp_path.resolve()


def test_outer_host_stateful_streaming_surfaces_failure(local_outer_host: OuterHost) -> None:
    """A non-zero exit is reported via CommandResult.success on the streaming path."""
    received: list[str] = []
    result = local_outer_host.execute_stateful_command(
        "echo before-fail; exit 7",
        on_output=lambda line, _is_stdout: received.append(line),
    )
    assert not result.success
    assert "before-fail" in received


def test_outer_host_stateful_without_on_output_still_returns_result(local_outer_host: OuterHost) -> None:
    """Without on_output the stateful path keeps its non-streaming behavior (delegates to idempotent)."""
    result = local_outer_host.execute_stateful_command("echo hello-buffered")
    assert result.success
    assert "hello-buffered" in result.stdout


@pytest.mark.parametrize("is_streamed", [False, True], ids=["buffered", "streamed"])
def test_outer_host_raises_command_start_error_for_a_local_command_that_cannot_start(
    local_outer_host: OuterHost, is_streamed: bool
) -> None:
    """A NUL byte cannot be passed in a process's arguments, so the shell is never spawned."""
    command = "echo before-61027\0after"
    with pytest.raises(CommandStartError, match="embedded null byte"):
        if is_streamed:
            local_outer_host.execute_streaming_command(command, lambda _line: None)
        else:
            local_outer_host.execute_idempotent_command(command)


def test_outer_host_stateful_command_runs_inside_a_host_exec_span(
    local_outer_host: OuterHost, collecting_profiler: None
) -> None:
    """An outer host belongs to no provider, so its span names the host alone."""
    result = local_outer_host.execute_stateful_command("echo before-fail; exit 7")

    [span] = [event for event in drain_events() if event["ph"] == "X" and event["name"] == "host.exec"]
    assert not result.success
    assert span["args"] == {"host_id": str(local_outer_host.id), "is_success": False}


class _FakePyinfraHostRaisingOnConnect:
    """Minimal pyinfra-host stand-in whose ``connect()`` raises a configured ConnectError.

    Just enough surface for ``OuterHost._ensure_connected`` to exercise its
    ``ConnectError`` -> ``HostAuthenticationError`` / ``HostConnectionError``
    classifier without touching the network or paramiko.
    """

    def __init__(self, message: str) -> None:
        self.connected = False
        self.name = "fake-ssh-host"
        self.connector_cls = type("SSHConnector", (), {})
        self._message = message

    def connect(self, raise_exceptions: bool = False) -> None:
        raise ConnectError(self._message)


@pytest.mark.parametrize(
    "message",
    [
        # Exact wording produced by pyinfra's StrictPolicy when known_hosts has no
        # entry for the target. The lower() in _ensure_connected normalises the
        # capitalised "No host key" to "no host key".
        "SSH error: StrictPolicy: No host key for [example.com]:2222 found in known_hosts",
        # Wording produced by pyinfra's ssh connector when paramiko reports an
        # AuthenticationException; covers the pre-existing branch of the
        # discriminator alongside the new "no host key for" branch.
        "Authentication error (username=alice): bad password",
    ],
    ids=["missing-host-key", "auth-failure"],
)
def test_ensure_connected_classifies_trust_failures_as_auth_error(
    temp_mngr_ctx: MngrContext,
    message: str,
) -> None:
    """Trust failures (missing host key, bad credentials) raise HostAuthenticationError.

    Regression test for ``mngr gc`` crashing on hosts whose SSH host key is
    missing from ``known_hosts``: pyinfra wraps that as ``ConnectError("SSH
    error: StrictPolicy: No host key for ...")``, and ``_ensure_connected``
    must classify it as ``HostAuthenticationError`` so callers that only catch
    that subclass (e.g. ``_gc_single_host_work_dir``) skip the host with a
    warning instead of letting the bare ``HostConnectionError`` propagate.
    """
    fake = _FakePyinfraHostRaisingOnConnect(message)
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(HostAuthenticationError):
        outer._ensure_connected()


def test_ensure_connected_classifies_unrelated_connect_errors_as_connection_error(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Non-trust ConnectErrors stay as the generic HostConnectionError, not auth."""
    fake = _FakePyinfraHostRaisingOnConnect(
        "Could not resolve hostname: example.invalid",
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(HostConnectionError) as excinfo:
        outer._ensure_connected()
    # HostAuthenticationError subclasses HostConnectionError, so we must check
    # the concrete type to confirm we did NOT promote a generic connectivity
    # failure to a trust failure.
    assert not isinstance(excinfo.value, HostAuthenticationError)


class _FakePyinfraHostRecoveringOnConnect:
    """Pyinfra-host stand-in whose ``connect()`` fails a configured number of times, then succeeds.

    Just enough surface for ``OuterHost._ensure_connected`` to exercise its
    transient-connect-failure retry without touching the network or paramiko.
    """

    def __init__(self, failure_count: int, message: str, underlying: Exception | None = None) -> None:
        # With ``underlying`` set, pyinfra's own helper builds the message from it instead.
        self.connected = False
        self.name = "fake-ssh-host"
        self.connector_cls = type("SSHConnector", (), {})
        self.connect_call_count = 0
        self._failure_count = failure_count
        self._message = message
        self._underlying = underlying

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connect_call_count += 1
        if self.connect_call_count <= self._failure_count:
            if self._underlying is None:
                raise ConnectError(self._message)
            # Raised the way pyinfra's SSH connector raises it: by its own helper,
            # while handling paramiko's exception, so that is only the implicit context.
            try:
                raise self._underlying
            except type(self._underlying) as e:
                raise_connect_error(cast(PyinfraHost, self), "SSH error", e)
        self.connected = True


class _FakePyinfraHostFailingThenRefusing(_FakePyinfraHostRecoveringOnConnect):
    """Pyinfra-host stand-in whose handshake fails transiently once, then whose connection is refused."""

    def __init__(self) -> None:
        super().__init__(failure_count=0, message="")

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connect_call_count += 1
        if self.connect_call_count == 1:
            raise ConnectError("SSH error (No existing session)")
        raise ConnectError("Could not connect (Connection refused)")


class _FakePyinfraHostUnderShutdownEvent(_FakePyinfraHostRecoveringOnConnect):
    """Pyinfra-host stand-in whose connect can set the shutdown event its retries run under."""

    def __init__(self, shutdown_event: ShutdownEvent) -> None:
        super().__init__(failure_count=0, message="")
        self._shutdown_event = shutdown_event


class _FakePyinfraHostShuttingDownOnSecondAttempt(_FakePyinfraHostUnderShutdownEvent):
    """Pyinfra-host stand-in whose handshake keeps failing transiently, with shutdown requested during its second attempt."""

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connect_call_count += 1
        if self.connect_call_count == 2:
            self._shutdown_event.set()
        raise ConnectError("SSH error (No existing session)")


class _FakePyinfraHostShuttingDownDuringBackoff(_FakePyinfraHostUnderShutdownEvent):
    """Pyinfra-host stand-in whose handshake fails transiently, with shutdown requested shortly after its first attempt."""

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connect_call_count += 1
        if self.connect_call_count == 1:
            threading.Timer(0.1, self._shutdown_event.set).start()
        raise ConnectError("SSH error (No existing session)")


class _FakePyinfraHostFailingOnCommand:
    """Pyinfra-host stand-in whose first ``run_shell_command`` raises a given error.

    The shape a dead-but-believed-in transport presents: the failure arrives
    from the command rather than from the connect.
    """

    def __init__(self, failure_count: int, error: OSError) -> None:
        self.connected = True
        self.name = "fake-ssh-host"
        self.connector_cls = type("SSHConnector", (), {})
        self.command_call_count = 0
        self.disconnect_call_count = 0
        self._failure_count = failure_count
        self._error = error

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.disconnect_call_count += 1
        self.connected = False

    def run_shell_command(self, command: Any, **kwargs: Any) -> tuple[bool, Any]:
        self.command_call_count += 1
        if self.command_call_count <= self._failure_count:
            raise self._error
        return True, CommandOutput([])


_DEAD_CONNECTION_ERRORS: Final[tuple[Any, ...]] = (
    pytest.param(ConnectionResetError(54, "Connection reset by peer"), id="connection-reset"),
    pytest.param(OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"), id="local-address-lost"),
)


@pytest.mark.parametrize("error", _DEAD_CONNECTION_ERRORS)
def test_run_shell_command_reconnects_after_the_connection_dies(temp_mngr_ctx: MngrContext, error: OSError) -> None:
    """A connection that dies mid-command is rebuilt and the command retried, rather than surfacing.

    The death arrives as ``ConnectionResetError`` (the peer reset it) or as a
    bare ``OSError(EADDRNOTAVAIL)`` (this machine's address for it vanished);
    the message of each is the errno text rather than "Socket is closed", so
    neither is caught by a message match.
    """
    fake = _FakePyinfraHostFailingOnCommand(failure_count=1, error=error)
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    success, _output = outer._run_shell_command_with_transient_retry(StringCommand("true"), {})

    assert success is True
    assert fake.command_call_count == 2
    # The retry must not reuse the connection the peer just dropped.
    assert fake.disconnect_call_count == 1


@pytest.mark.parametrize("error", _DEAD_CONNECTION_ERRORS)
def test_a_dead_connection_that_outlives_the_retries_is_translated_not_raw(
    local_outer_host: OuterHost, error: OSError
) -> None:
    """A dead connection that survives the retry budget leaves as a domain error, not a paramiko traceback.

    Exercised at the translation boundary rather than through the retry, which
    would spend its real ~10s backoff to reach the same assertion.
    """
    with pytest.raises(HostConnectionError, match="closed"):
        with local_outer_host._translate_ssh_errors(failed="failed", closed="closed", timed_out="timed out"):
            raise error


def test_an_sftp_desync_that_outlives_the_retries_is_translated_not_raw(local_outer_host: OuterHost) -> None:
    """A desynced SFTP stream that survives the retry budget leaves as a domain error.

    ``SFTPError`` subclasses bare ``Exception``, so untranslated it slips past every
    caller that handles connection failures as ``MngrError``/``OSError``.
    """
    with pytest.raises(HostConnectionError, match="failed"):
        with local_outer_host._translate_ssh_errors(failed="failed", closed="closed", timed_out="timed out"):
            raise SFTPError("Garbage packet received")


def test_ensure_connected_retries_banner_read_connect_failures(temp_mngr_ctx: MngrContext) -> None:
    """A banner-read ConnectError is retried, and the connect succeeds on the next attempt.

    Regression test for ``mngr create`` failing on freshly booted Modal
    sandboxes/VPSs: the host accepts TCP before sshd answers the SSH
    handshake, paramiko gives up with "Error reading SSH protocol banner",
    and treating that first failed connect as fatal surfaced a spurious
    "Create agent failed" (and a flaky ``test_snapshot_create_then_list_on_modal``).
    """
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=1,
        message="SSH error (Error reading SSH protocol banner)",
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    outer._ensure_connected()

    assert fake.connected is True
    assert fake.connect_call_count == 2


def test_ensure_connected_retries_no_existing_session_connect_failures(temp_mngr_ctx: MngrContext) -> None:
    """A "No existing session" ConnectError is ridden out just like a banner-read failure.

    Regression test for the MIND-209 Modal bring-up flake: a tunnel blip during the
    connect's key exchange makes paramiko raise "No existing session" even on a sandbox
    whose sshd is already answering, and treating that first failed connect as fatal
    aborted ``mngr create``/``start_host`` on fresh sandboxes.
    """
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=1,
        message="SSH error (No existing session)",
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    outer._ensure_connected()

    assert fake.connected is True
    assert fake.connect_call_count == 2


def test_banner_read_retry_recovers_after_more_than_three_consecutive_failures() -> None:
    """The connect retry rides out more than three consecutive banner-read failures.

    The MIND-202 pin: a fresh Modal sandbox can reset several fresh connections
    in a row before its sshd answers the banner, and the connect retry must keep
    trying until the host answers rather than giving up after a fixed count. A
    zero backoff keeps the test instant while still exercising the deadline loop.
    """
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=5,
        message="SSH error (Error reading SSH protocol banner)",
    )

    _connect_pyinfra_host_retrying_transient_handshake_failures(
        cast(PyinfraHost, fake),
        deadline_seconds=5.0,
        backoff_seconds=0.0,
        shutdown_event=ShutdownEvent.build_root(),
    )

    assert fake.connected is True
    assert fake.connect_call_count == 6


@pytest.mark.allow_warnings(match=r"^Gave up connecting to the host")
def test_banner_read_retry_gives_up_after_the_deadline_elapses() -> None:
    """A host that never answers the banner is retried until the deadline, then the failure surfaces.

    The retry is bounded by a wall-clock deadline rather than a fixed attempt
    count, so it makes many well-spaced attempts before reraising the last
    banner-read ConnectError (which the caller maps to HostConnectionError).
    """
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=1_000_000,
        message="SSH error (Error reading SSH protocol banner)",
    )

    with pytest.raises(ConnectError):
        _connect_pyinfra_host_retrying_transient_handshake_failures(
            cast(PyinfraHost, fake),
            deadline_seconds=0.2,
            backoff_seconds=0.01,
            shutdown_event=ShutdownEvent.build_root(),
        )

    # The deadline, not a fixed attempt count, bounds the retry, so it makes many attempts.
    assert fake.connect_call_count > 3


def test_banner_read_retry_logs_how_long_it_rode_out_the_failure_when_it_gives_up() -> None:
    """A retried connect that still fails says how many attempts it made, over how long, and what paramiko raised.

    That record is what tells a handshake that kept failing transiently until
    the deadline apart from a host that refused the connection outright.
    """
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=1_000_000,
        message="SSH error (No existing session)",
        underlying=SSHException("No existing session"),
    )

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(ConnectError, match=r"^SSH error \(No existing session\)$"):
            _connect_pyinfra_host_retrying_transient_handshake_failures(
                cast(PyinfraHost, fake),
                deadline_seconds=0.2,
                backoff_seconds=0.01,
                shutdown_event=ShutdownEvent.build_root(),
            )

    logged = log_output.getvalue()
    assert f"Gave up connecting to the host after {fake.connect_call_count} attempts over " in logged
    assert (
        "(deadline 0.2s, stopped because the deadline passed); the last attempt's underlying error was SSHException"
        in logged
    )


def test_the_give_up_warning_says_when_a_non_retried_failure_ended_the_retry() -> None:
    """A transient failure followed by a refusal stops before the deadline, and the warning says so."""
    fake = _FakePyinfraHostFailingThenRefusing()

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(ConnectError, match="Connection refused"):
            _connect_pyinfra_host_retrying_transient_handshake_failures(
                cast(PyinfraHost, fake),
                deadline_seconds=5.0,
                backoff_seconds=0.0,
                shutdown_event=ShutdownEvent.build_root(),
            )

    assert "Gave up connecting to the host after 2 attempts" in log_output.getvalue()
    assert "stopped because the last failure is not retried" in log_output.getvalue()


def test_a_connect_failure_that_was_never_retried_logs_nothing() -> None:
    """A refusal fails on its first attempt and is reported by the caller alone, with no give-up warning."""
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=5,
        message="Could not connect (Connection refused)",
    )

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(ConnectError):
            _connect_pyinfra_host_retrying_transient_handshake_failures(
                cast(PyinfraHost, fake),
                deadline_seconds=5.0,
                backoff_seconds=0.0,
                shutdown_event=ShutdownEvent.build_root(),
            )

    assert fake.connect_call_count == 1
    assert "Gave up connecting" not in log_output.getvalue()


def test_a_connect_under_a_group_already_shutting_down_is_never_attempted() -> None:
    fake = _FakePyinfraHostRecoveringOnConnect(failure_count=0, message="")
    shutdown_event = ShutdownEvent.build_root()
    shutdown_event.set()

    with pytest.raises(HostConnectAbandonedError, match="shutting down"):
        _connect_pyinfra_host_retrying_transient_handshake_failures(
            cast(PyinfraHost, fake), deadline_seconds=5.0, backoff_seconds=0.0, shutdown_event=shutdown_event
        )

    assert fake.connect_call_count == 0


def test_shutdown_during_handshake_retries_ends_them_as_an_abandoned_connect() -> None:
    """A shutdown stops the retries at the attempt it lands in, well before the deadline, with no give-up warning."""
    shutdown_event = ShutdownEvent.build_root()
    fake = _FakePyinfraHostShuttingDownOnSecondAttempt(shutdown_event)

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(HostConnectAbandonedError, match="shutting down"):
            _connect_pyinfra_host_retrying_transient_handshake_failures(
                cast(PyinfraHost, fake), deadline_seconds=5.0, backoff_seconds=0.0, shutdown_event=shutdown_event
            )

    assert fake.connect_call_count == 2
    assert "Gave up connecting" not in log_output.getvalue()


def test_shutdown_during_the_backoff_between_attempts_starts_no_further_attempt() -> None:
    shutdown_event = ShutdownEvent.build_root()
    fake = _FakePyinfraHostShuttingDownDuringBackoff(shutdown_event)
    started_at = time.monotonic()

    with pytest.raises(HostConnectAbandonedError, match="shutting down"):
        _connect_pyinfra_host_retrying_transient_handshake_failures(
            cast(PyinfraHost, fake), deadline_seconds=30.0, backoff_seconds=10.0, shutdown_event=shutdown_event
        )

    assert fake.connect_call_count == 1
    assert time.monotonic() - started_at < 5.0


def test_ensure_connected_does_not_retry_non_transient_connect_failures(temp_mngr_ctx: MngrContext) -> None:
    """A refused connection is not retried: genuinely-down hosts must keep failing fast."""
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=5,
        message="Could not connect (Connection refused)",
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(HostConnectionError):
        outer._ensure_connected()

    assert fake.connect_call_count == 1


def test_a_connect_that_hit_the_descriptor_limit_fails_as_descriptor_exhaustion(temp_mngr_ctx: MngrContext) -> None:
    """A connect whose socket or ProxyCommand pipes could not be opened (``EMFILE``) names the cause and is not retried."""
    fake = _FakePyinfraHostRecoveringOnConnect(
        failure_count=5, message="", underlying=OSError(errno.EMFILE, os.strerror(errno.EMFILE))
    )
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(LocalFileDescriptorsExhaustedError, match="run out of file descriptors"):
        outer.connect()

    assert fake.connect_call_count == 1


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (ConnectError("SSH error (Error reading SSH protocol banner)"), True),
        (ConnectError("SSH error (No existing session)"), True),
        (ConnectError("Could not connect (timed out)"), True),
        (ConnectError("Could not connect (Connection refused)"), False),
        (ConnectError("Authentication error (username=alice): bad password"), False),
        (SSHException("Error reading SSH protocol banner"), False),
        (SSHException("No existing session"), False),
    ],
    ids=[
        "banner-read",
        "no-existing-session",
        "connect-timed-out",
        "refused",
        "auth",
        "raw-banner-ssh-exception",
        "raw-no-session-ssh-exception",
    ],
)
def test_is_transient_ssh_connect_error_matches_transient_handshake_connect_errors(
    exception: BaseException, expected: bool
) -> None:
    """Only pyinfra ``ConnectError``s wrapping a transient SSH handshake failure are transient.

    The raw ``SSHException`` cases must stay False: at connect time pyinfra always
    wraps such errors in ``ConnectError``, and mid-command handshake problems are
    handled by the separate ``is_transient_ssh_error`` classifier. The timed-out and
    refused cases share a message prefix and must still split apart, so a tunnel that
    answers nothing is ridden out while a host that answers "no" fails at once.
    """
    assert _is_transient_ssh_connect_error(exception) is expected


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (OSError("Socket is closed"), True),
        (OSError("No such file or directory"), False),
        (ValueError("Socket is closed"), False),
        (SSHException("SSH session not active"), True),
        (ChannelException(2, "open failed"), True),
        (EOFError(), True),
        (TimeoutError("Timed out reading output"), True),
        (ConnectionResetError(54, "Connection reset by peer"), True),
        (OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"), True),
        (SFTPError("Garbage packet received"), True),
        (ValueError("not transient"), False),
    ],
    ids=[
        "socket-closed",
        "other-os-error",
        "non-os-value-error",
        "ssh-exception",
        "channel-exception",
        "eof-error",
        "timeout-error",
        "connection-reset",
        "local-address-lost",
        "sftp-stream-desync",
        "non-os-error",
    ],
)
def test_is_transient_ssh_error(exception: BaseException, expected: bool) -> None:
    """The classifier accepts each transient SSH error kind and rejects everything else.

    The TimeoutError case is a regression guard: pyinfra raises a bare
    ``TimeoutError`` (Python builtin) when an SSH
    command's response doesn't arrive within the per-command read
    timeout -- for example, when the remote sshd is reloaded mid-read
    during cloud-init. Without TimeoutError in the transient set, the
    retry loop didn't fire and the exception propagated all the way out
    of host creation. ``TimeoutError`` is an ``OSError`` subclass on
    Python 3, but the classifier's OSError branch only matches on the
    "Socket is closed" message, so bare timeouts need their own branch.

    ``ConnectionResetError`` is the same shape of gap, and was reaching users:
    a transport cached across a laptop sleep is reset by the peer when it is
    next used, and the errno text ("[Errno 54] Connection reset by peer")
    slips past the "Socket is closed" match -- so `mngr start` on a machine
    that was fine died with a raw paramiko traceback instead of reconnecting.

    ``EADDRNOTAVAIL`` is a third: a network switch or sleep/wake removes the
    local address an established connection was bound to, the kernel drops it
    with that errno, and paramiko re-raises it bare from the next channel open.
    """
    assert is_transient_ssh_error(exception) is expected


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (NoValidConnectionsError({("203.0.113.9", 22): ConnectionRefusedError()}), True),
        (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), True),
        (ConnectionRefusedError(), True),
        (OSError(errno.EHOSTUNREACH, "No route to host"), True),
        (OSError(errno.ENETUNREACH, "Network is unreachable"), True),
        (OSError(errno.EHOSTDOWN, "Host is down"), True),
        (ConnectionResetError(54, "Connection reset by peer"), False),
        (OSError("Socket is closed"), False),
        (OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"), False),
        (OSError(errno.EACCES, "Permission denied"), False),
    ],
    ids=[
        "no-valid-connections",
        "connection-refused",
        "connection-refused-without-errno",
        "host-unreachable",
        "network-unreachable",
        "host-down",
        "connection-reset",
        "socket-closed",
        "local-address-lost",
        "permission-denied",
    ],
)
def test_is_unreachable_peer_connect_error(exception: OSError, expected: bool) -> None:
    """Only a connect that never reached a listening peer is matched.

    A connection that was established and then died is a different condition
    (``is_dead_ssh_connection_error``) and must not match.
    """
    assert is_unreachable_peer_connect_error(exception) is expected


def _connect_error_raised_while_handling(handled: BaseException) -> ConnectError:
    """A pyinfra ``ConnectError`` chained the way pyinfra raises it: inside the ``except`` block that caught ``handled``."""
    error = ConnectError(f"Authentication error (username=root) ({handled})")
    error.__context__ = handled
    return error


def _connect_error_raised_from_none(handled: BaseException) -> ConnectError:
    """Like ``_connect_error_raised_while_handling``, but with the context suppressed as ``raise ... from None`` does."""
    error = _connect_error_raised_while_handling(handled)
    error.__suppress_context__ = True
    return error


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        pytest.param(AuthenticationException("Authentication timeout."), True, id="bare-timeout"),
        pytest.param(
            _connect_error_raised_while_handling(AuthenticationException("Authentication timeout.")),
            True,
            id="timeout-behind-implicit-context",
        ),
        pytest.param(AuthenticationException("Authentication failed."), False, id="bare-rejection"),
        pytest.param(
            _connect_error_raised_while_handling(AuthenticationException("Authentication failed.")),
            False,
            id="rejection-behind-implicit-context",
        ),
        pytest.param(
            _connect_error_raised_while_handling(BadAuthenticationType("Bad authentication type", ["password"])),
            False,
            id="bad-auth-type",
        ),
        pytest.param(
            _connect_error_raised_from_none(AuthenticationException("Authentication timeout.")),
            False,
            id="timeout-behind-suppressed-context",
        ),
        pytest.param(
            ConnectError("Authentication error (username=root) (Authentication timeout.)"), False, id="text-only"
        ),
    ],
)
def test_is_ssh_auth_timeout(exception: BaseException, expected: bool) -> None:
    """Only paramiko's own timeout exception counts, found through the links Python's traceback would show.

    A refusal is the same paramiko class with a different message, a subclass is
    always a refusal, and a message that merely mentions the timeout without
    paramiko's exception behind it is not evidence of one.
    """
    assert is_ssh_auth_timeout(exception) is expected


class _FakeSftpSetupChannel:
    """Channel whose SFTP subsystem request fails, recording whether it was closed."""

    def __init__(self) -> None:
        self.is_closed = False
        self.timeout: float | None = None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def invoke_subsystem(self, subsystem: str) -> None:
        raise SSHException("channel request failed")

    def close(self) -> None:
        self.is_closed = True


class _FakeSftpSetupTransport:
    """Transport handing out a single fake channel for SFTP setup."""

    def __init__(self, channel: _FakeSftpSetupChannel) -> None:
        self.channel = channel

    def open_session(self, timeout: float | None = None) -> _FakeSftpSetupChannel:
        return self.channel


def test_create_sftp_client_closes_the_channel_when_setup_fails(local_outer_host: OuterHost) -> None:
    """A channel whose SFTP setup fails after the open is closed, not leaked.

    The setup steps after ``open_session`` (the subsystem request, version
    negotiation) can raise; without the cleanup the opened channel would linger
    on the shared transport across every transient retry.
    """
    channel = _FakeSftpSetupChannel()
    transport = _FakeSftpSetupTransport(channel)

    with pytest.raises(SSHException, match="channel request failed"):
        local_outer_host._create_sftp_client(cast(Any, transport))

    assert channel.is_closed is True


def test_atomic_write_file_replaces_the_destination_and_leaves_no_staged_file(
    local_outer_host: OuterHost, tmp_path: Path
) -> None:
    """An atomic write lands the new content and cleans up after itself."""
    config_dir = tmp_path / "latchkey"
    config_dir.mkdir()
    destination = config_dir / "config.json"
    destination.write_bytes(b"stale")

    local_outer_host.write_file(destination, b"fresh", is_atomic=True)

    assert destination.read_bytes() == b"fresh"
    assert [entry.name for entry in config_dir.iterdir()] == [destination.name]


@pytest.mark.parametrize("is_atomic", [True, False], ids=["atomic", "in-place"])
def test_durable_write_file_creates_a_file_in_a_new_directory_with_its_content_and_mode(
    local_outer_host: OuterHost, tmp_path: Path, is_atomic: bool
) -> None:
    agent_dir = tmp_path / "agents" / "agent-durable"
    destination = agent_dir / "data.json"

    local_outer_host.write_file(destination, b'{"id": "durable"}', mode="0640", is_atomic=is_atomic, is_durable=True)

    assert destination.read_bytes() == b'{"id": "durable"}'
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640
    assert [entry.name for entry in agent_dir.iterdir()] == [destination.name]


def test_atomic_write_file_applies_the_mode_to_the_file_it_publishes(
    local_outer_host: OuterHost, tmp_path: Path
) -> None:
    """The mode goes on the staged file, so it has to survive the rename onto the destination."""
    destination = tmp_path / "secret.json"

    local_outer_host.write_file(destination, b"secret", mode="0600", is_atomic=True)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_atomic_write_file_onto_a_directory_fails_without_leaving_the_staged_file_behind(
    local_outer_host: OuterHost, tmp_path: Path
) -> None:
    """The local half matches the remote command: a rename that cannot land removes what it staged."""
    destination = tmp_path / "config.json"
    destination.mkdir()

    with pytest.raises(IsADirectoryError):
        local_outer_host.write_file(destination, b"fresh")

    assert destination.is_dir()
    assert list(tmp_path.glob(".config.json.*")) == []


def test_in_place_write_text_file_keeps_a_symlinked_destination_where_the_atomic_default_replaces_it(
    local_outer_host: OuterHost, tmp_path: Path
) -> None:
    """``is_atomic=False`` is the opt-out for a config that is a symlink into the user's dotfiles."""
    target = tmp_path / "dotfiles" / "config.toml"
    target.parent.mkdir()
    target.write_text("stale")
    link = tmp_path / "config.toml"
    link.symlink_to(target)

    local_outer_host.write_text_file(link, "in place", is_atomic=False)
    assert link.is_symlink()
    assert target.read_text() == "in place"

    local_outer_host.write_text_file(link, "replaced")
    assert not link.is_symlink()
    assert link.read_text() == "replaced"
    assert target.read_text() == "in place"


def test_write_file_refuses_a_mode_that_is_not_an_octal_number(local_outer_host: OuterHost, tmp_path: Path) -> None:
    """``mode`` reaches chmod as a number, so a string trying to carry a command along cannot be one.

    ``mngr file put --mode`` is an unvalidated user string. It is parsed before the
    write touches the filesystem or the connection, on every kind of host alike.
    """
    destination = tmp_path / "secret.json"
    smuggled = tmp_path / "smuggled"

    with pytest.raises(MngrError, match="octal"):
        local_outer_host.write_file(destination, b"secret", mode=f"0600 {destination}; touch {smuggled}")

    assert not smuggled.exists()
    assert not destination.exists()
    assert list(tmp_path.glob(".secret.json.*")) == []


@pytest.mark.parametrize("mode", ["-1", "+755", " 755", "7_5_5", "0o755", "77777", "75", "u+x", ""])
def test_write_file_refuses_a_mode_that_int_would_parse_but_chmod_should_never_get(
    local_outer_host: OuterHost, tmp_path: Path, mode: str
) -> None:
    """``int(mode, 8)`` alone is too lenient: a negative or oversized value ends up applied as ``07777``."""
    destination = tmp_path / "secret.json"

    with pytest.raises(MngrError, match="octal"):
        local_outer_host.write_file(destination, b"secret", mode=mode)

    assert not destination.exists()


def test_write_file_accepts_a_mode_without_a_leading_zero(local_outer_host: OuterHost, tmp_path: Path) -> None:
    destination = tmp_path / "script.sh"

    local_outer_host.write_file(destination, b"#!/bin/sh\n", mode="755")

    assert stat.S_IMODE(destination.stat().st_mode) == 0o755


class _FakeStatSftp:
    """A fake SFTP client whose ``stat`` serves a fixed mode per path.

    Lets the directory classification behind a failed read be tested without a
    network: a path not present in the map raises ``IOError``, as paramiko does.
    """

    def __init__(self, mode_by_path: dict[str, int | None]) -> None:
        self._mode_by_path = mode_by_path

    def stat(self, path: str) -> _FakeSftpAttr:
        if path not in self._mode_by_path:
            raise IOError(f"No such file: {path}")
        return _FakeSftpAttr(path.rsplit("/", 1)[-1], self._mode_by_path[path])


def test_is_remote_directory_true_for_a_directory() -> None:
    sftp = _FakeStatSftp({"/base/sub": stat.S_IFDIR | 0o755})
    assert _is_remote_directory(cast(Any, sftp), "/base/sub") is True


def test_is_remote_directory_false_for_a_regular_file() -> None:
    sftp = _FakeStatSftp({"/base/f.txt": stat.S_IFREG | 0o644})
    assert _is_remote_directory(cast(Any, sftp), "/base/f.txt") is False


def test_is_remote_directory_false_when_the_path_cannot_be_stat_ed() -> None:
    """A stat that fails must not be reported as a directory; the original error stands."""
    assert _is_remote_directory(cast(Any, _FakeStatSftp({})), "/gone") is False


def test_is_remote_directory_false_without_st_mode() -> None:
    """SFTP may omit st_mode; without it the path cannot be classified as a directory."""
    sftp = _FakeStatSftp({"/base/x": None})
    assert _is_remote_directory(cast(Any, sftp), "/base/x") is False


def test_exec_write_command_chains_every_step_of_an_atomic_write_with_quoted_paths() -> None:
    """One ``sh -c`` command carries the mkdir, the upload, the mode and the guarded rename, each path shell-quoted.

    The chain runs under ``sh`` explicitly because an exec request otherwise lands
    in the remote user's login shell, which may not understand POSIX grouping.
    """
    command = _build_exec_write_command("/etc/app dir/.con'fig.tmp", 0o600, "/etc/app dir/con'fig")

    assert shlex.split(command) == [
        "sh",
        "-c",
        "mkdir -p '/etc/app dir' && "
        "(umask 077 && cat > '/etc/app dir/.con'\"'\"'fig.tmp') && "
        "chmod 0600 '/etc/app dir/.con'\"'\"'fig.tmp' && "
        "{ [ ! -d '/etc/app dir/con'\"'\"'fig' ] || "
        "{ echo '/etc/app dir/con'\"'\"'fig: Is a directory' >&2; rm -f '/etc/app dir/.con'\"'\"'fig.tmp'; exit 1; }; } && "
        "mv -f '/etc/app dir/.con'\"'\"'fig.tmp' '/etc/app dir/con'\"'\"'fig'",
    ]


def test_exec_write_command_for_a_plain_write_is_just_mkdir_and_cat() -> None:
    """Without a mode or a rename there is nothing to chain beyond landing the bytes."""
    assert shlex.split(_build_exec_write_command("/tmp/out.bin", None, None)) == [
        "sh",
        "-c",
        "mkdir -p /tmp && cat > /tmp/out.bin",
    ]


def test_exec_write_command_refuses_to_publish_onto_an_existing_directory(tmp_path: Path) -> None:
    """``mv`` would move the staged file into a directory and exit 0; the guard turns that into a failure."""
    destination = tmp_path / "config.json"
    destination.mkdir()
    staged = tmp_path / ".config.json.tmp"
    command = _build_exec_write_command(str(staged), None, str(destination))

    result = subprocess.run(["sh", "-c", command], input=b"fresh", capture_output=True)

    assert result.returncode == 1
    assert result.stderr.decode() == f"{destination}: Is a directory\n"
    assert destination.is_dir()
    assert not staged.exists()


def test_exec_write_command_lands_binary_bytes_with_their_mode_and_name(tmp_path: Path) -> None:
    """Run by a real shell: the bytes arrive untouched and chmod-ed under a new directory, despite the metacharacters."""
    destination = tmp_path / "dir with space" / "con'fig.bin"
    staged = destination.parent / ".con'fig.bin.tmp"
    content = bytes(range(256)) * 4
    command = _build_exec_write_command(str(staged), 0o600, str(destination))

    result = subprocess.run(["sh", "-c", command], input=content, capture_output=True)

    assert result.returncode == 0, result.stderr
    assert destination.read_bytes() == content
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert [entry.name for entry in destination.parent.iterdir()] == [destination.name]


def test_durable_exec_write_command_syncs_the_staged_file_then_its_directory_falling_back_to_a_full_sync(
    tmp_path: Path,
) -> None:
    """A ``sync`` that rejects operands, as one without file support may, still gets a full sync and the write lands."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    sync_log = tmp_path / "sync.log"
    stub_sync = stub_bin / "sync"
    stub_sync.write_text(f'#!/bin/sh\necho "sync:$*" >> {shlex.quote(str(sync_log))}\n[ $# -eq 0 ]\n')
    stub_sync.chmod(0o755)
    destination = tmp_path / "agents" / "data.json"
    staged = destination.parent / ".data.json.tmp"
    command = _build_exec_write_command(str(staged), None, str(destination), is_durable=True)

    result = subprocess.run(
        ["sh", "-c", command],
        input=b'{"id": "agent-1"}',
        capture_output=True,
        env={**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0, result.stderr
    assert destination.read_bytes() == b'{"id": "agent-1"}'
    assert sync_log.read_text().splitlines() == [f"sync:{staged}", "sync:", f"sync:{destination.parent}", "sync:"]


def test_exec_write_command_keeps_a_file_that_names_a_mode_to_its_owner_while_its_bytes_arrive(tmp_path: Path) -> None:
    """The staged file is created 0600, whatever the umask, and gets the named mode once its bytes are in."""
    staged = tmp_path / ".token.json.tmp"
    command = _build_exec_write_command(str(staged), 0o640, None)

    with subprocess.Popen(["sh", "-c", f"umask 022 && {command}"], stdin=subprocess.PIPE) as process:
        assert process.stdin is not None
        wait_for(staged.exists, timeout=10.0, error_message="The staged file was never created")
        mode_while_arriving = stat.S_IMODE(staged.stat().st_mode)
        process.stdin.write(b"secret")
        process.stdin.close()
        assert process.wait(timeout=10.0) == 0

    assert mode_while_arriving == 0o600
    assert staged.read_bytes() == b"secret"
    assert stat.S_IMODE(staged.stat().st_mode) == 0o640


def test_paramiko_is_pinned_to_the_version_whose_private_transport_method_the_remote_write_uses() -> None:
    """The remote write sends its exec request through paramiko's private ``Transport._send_user_message``.

    That is not public API: a paramiko release can rename it or change what it
    does without notice, and nothing else would catch that before a remote write
    hangs or fails in the field. So ``libs/mngr/pyproject.toml`` pins paramiko to
    an exact version, and this test repeats the pin, deliberately outside
    inline-snapshot's reach, so that a bump cannot happen without reading this.
    Whoever bumps it must first run the tests that drive the write through a real
    SSH transport (in ``test_host.py``: the in-process paramiko server tests, and
    the local sshd acceptance test) against the new version, then move the pin
    in ``pyproject.toml`` and here together.
    """
    assert importlib_metadata.version("paramiko") == "5.0.1"


def test_read_file_tail_from_offset_local_returns_delta_and_size(local_outer_host: OuterHost, tmp_path: Path) -> None:
    """The tail read returns only the bytes past the offset, plus the size the call saw.

    This is the follow-mode poll primitive: the offset walk (grow, poll at
    EOF, shrink after rotation) is exactly the sequence the events tailer
    drives once a second.
    """
    target_file = tmp_path / "events.jsonl"
    target_file.write_bytes(b"first line\n")

    from_start = local_outer_host.read_file_tail_from_offset(target_file, 0)
    assert from_start.file_size == 11
    assert from_start.content == b"first line\n"

    # Appending and polling from the previous offset yields only the delta.
    target_file.write_bytes(b"first line\nsecond line\n")
    delta = local_outer_host.read_file_tail_from_offset(target_file, 11)
    assert delta.file_size == 23
    assert delta.content == b"second line\n"

    # Polling at EOF transfers nothing but still reports the size.
    at_eof = local_outer_host.read_file_tail_from_offset(target_file, 23)
    assert at_eof.file_size == 23
    assert at_eof.content == b""

    # After rotation (file shrank), the size falls below the saved offset --
    # the caller's rotation signal.
    target_file.write_bytes(b"new\n")
    after_rotation = local_outer_host.read_file_tail_from_offset(target_file, 23)
    assert after_rotation.file_size == 4
    assert after_rotation.content == b""


def test_read_file_tail_from_offset_local_missing_file_raises(local_outer_host: OuterHost, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        local_outer_host.read_file_tail_from_offset(tmp_path / "missing-1c9e4b.jsonl", 0)


class _FakeSshClientWithTransport:
    """Paramiko-client stand-in handing out one transport."""

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    def get_transport(self) -> Any:
        return self._transport

    def close(self) -> None:
        pass


class _FakeConnectorWithClient:
    """Pyinfra-connector stand-in exposing the paramiko client OuterHost reaches for."""

    def __init__(self, client: _FakeSshClientWithTransport) -> None:
        self.client = client


class _FakeTransportFailingSftpOpen:
    """Transport whose SFTP channel open reports a dead connection, then a distinct failure."""

    def __init__(self) -> None:
        self.open_call_count = 0
        self.sock: object = object()

    def set_keepalive(self, interval: int) -> None:
        pass

    def open_session(self, timeout: float | None = None) -> Any:
        self.open_call_count += 1
        if self.open_call_count == 1:
            raise EOFError("Server connection dropped")
        raise HostConnectionError("second attempt on a rebuilt connection")


class _FakePyinfraHostWithDeadSftpTransport:
    """Pyinfra-host stand-in believing it is connected while its transport is gone.

    The shape a long-lived tail connection presents after a sleep or a NAT drop:
    ``connected`` is still True, so nothing reconnects until something disconnects.
    """

    def __init__(self, transport: _FakeTransportFailingSftpOpen) -> None:
        self.connected = True
        self.name = "fake-ssh-host"
        self.connector_cls = type("SSHConnector", (), {})
        self.connector = _FakeConnectorWithClient(_FakeSshClientWithTransport(transport))
        self.disconnect_call_count = 0

    def connect(self, raise_exceptions: bool = False) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.disconnect_call_count += 1
        self.connected = False


def test_read_file_tail_from_offset_disconnects_a_dead_transport_before_retrying(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A tail read that hits a dead transport must rebuild the connection, not retry onto the corpse.

    ``_ensure_connected`` only reconnects when pyinfra's ``connected`` flag is
    False, and only ``disconnect()`` clears it -- so without this, the once-a-second
    events-follow poll would fail against the same dead transport for the rest of the
    session, with the tail thread swallowing each failure at trace level.
    """
    transport = _FakeTransportFailingSftpOpen()
    fake = _FakePyinfraHostWithDeadSftpTransport(transport)
    outer = OuterHost(
        id=HostId.generate(),
        connector=PyinfraConnector(cast(PyinfraHost, fake)),
        mngr_ctx=temp_mngr_ctx,
    )

    with pytest.raises(HostConnectionError, match="second attempt"):
        outer._read_file_tail_from_offset_with_transient_retry("/agent/events/events.jsonl", 0, None, None)

    assert transport.open_call_count == 2
    assert fake.disconnect_call_count == 1


class _FakeSftpFile:
    """paramiko ``SFTPFile`` stand-in that records whether the read was pipelined."""

    MAX_REQUEST_SIZE = 32768

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.position = 0
        self.prefetched_file_sizes: list[int | None] = []
        self.requested_read_sizes: list[int | None] = []

    def __enter__(self) -> "_FakeSftpFile":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def seek(self, offset: int, whence: int = 0) -> None:
        self.position = offset

    def prefetch(self, file_size: int | None = None) -> None:
        self.prefetched_file_sizes.append(file_size)

    def read(self, size: int | None = None) -> bytes:
        self.requested_read_sizes.append(size)
        available = self.content[self.position :]
        data = available if size is None else available[:size]
        self.position += len(data)
        return data


class _FakeSftpChannel:
    """The channel under a fake SFTP client: whether it is closed, and its last timeout."""

    def __init__(self) -> None:
        self.closed = False
        self.timeout: float | None = None

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout


class _FakeSftpClient:
    """SFTP channel stand-in serving one in-memory file."""

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.opened_files: list[_FakeSftpFile] = []
        self.channel = _FakeSftpChannel()

    def get_channel(self) -> _FakeSftpChannel:
        return self.channel

    def stat(self, path: str) -> SFTPAttributes:
        attributes = SFTPAttributes()
        attributes.st_size = len(self.content)
        return attributes

    def open(self, path: str, mode: str = "r") -> _FakeSftpFile:
        opened = _FakeSftpFile(self.content)
        self.opened_files.append(opened)
        return opened

    def close(self) -> None:
        self.channel.closed = True


class _GrowingFakeSftpClient(_FakeSftpClient):
    """Serves a file that gains bytes between the ``stat`` and the ``open``.

    The shape a live ``events.jsonl`` takes under an appending writer, and the
    only thing that can tell a bounded read from an unbounded one.
    """

    def __init__(self, content: bytes, appended_after_stat: bytes) -> None:
        super().__init__(content)
        self.appended_after_stat = appended_after_stat
        self.stat_size: int | None = None

    def stat(self, path: str) -> SFTPAttributes:
        attributes = super().stat(path)
        self.stat_size = attributes.st_size
        # The writer appends between the two calls.
        self.content = self.content + self.appended_after_stat
        return attributes


class _OuterHostWithFakeSftp(OuterHost):
    """OuterHost whose SFTP channel is a fake, so the ranged read runs without a server."""

    fake_sftp: Any = None
    created_sftp_clients: list[Any] = Field(default_factory=list)

    def _get_paramiko_transport(self) -> Transport:
        return cast(Transport, None)

    def _create_sftp_client(self, transport: Transport) -> SFTPClient | None:
        # A closed fake is replaced by a fresh one serving the same file, as a reopened channel would be.
        if self.fake_sftp.channel.closed:
            self.fake_sftp.channel = _FakeSftpChannel()
        self.created_sftp_clients.append(self.fake_sftp)
        return cast(SFTPClient, self.fake_sftp)


def _make_outer_host_with_fake_sftp(mngr_ctx: MngrContext, fake_sftp: _FakeSftpClient) -> _OuterHostWithFakeSftp:
    return _OuterHostWithFakeSftp(
        id=HostId.generate(),
        connector=PyinfraConnector(create_local_pyinfra_host()),
        mngr_ctx=mngr_ctx,
        fake_sftp=fake_sftp,
    )


def test_read_file_tail_from_offset_pipelines_a_whole_file_in_request_sized_reads(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A large range is prefetched and read one request's worth at a time; a poll-sized delta is one read.

    paramiko serves a sized read larger than one request by growing a bytes buffer through
    concatenation, copying the whole buffer per chunk. Reading at most MAX_REQUEST_SIZE per call,
    as ``SFTPClient.getfo`` does, never enters that path. A delta that fits in one request needs
    neither prefetch nor a loop.
    """
    content = b"x" * 200_000
    fake_sftp = _FakeSftpClient(content)
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, fake_sftp)

    whole_file = outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)
    assert whole_file.content == content
    whole_file_reader = fake_sftp.opened_files[-1]
    assert whole_file_reader.prefetched_file_sizes == [len(content)]
    assert all(
        size is not None and size <= _FakeSftpFile.MAX_REQUEST_SIZE for size in whole_file_reader.requested_read_sizes
    )

    delta_size = 100
    delta = outer._read_file_tail_from_offset_via_paramiko(
        "/agent/events/events.jsonl", len(content) - delta_size, None, None
    )
    assert delta.content == content[-delta_size:]
    assert fake_sftp.opened_files[-1].prefetched_file_sizes == []
    # Unsized, paramiko would fill an 8 KiB buffer per synchronous request.
    assert fake_sftp.opened_files[-1].requested_read_sizes == [delta_size]


def test_read_file_tail_from_offset_reads_and_prefetches_no_more_than_the_byte_cap(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A capped read returns the requested range only, and prefetches no further, so a huge file can be read in pieces."""
    content = bytes(range(256)) * 1_000
    fake_sftp = _FakeSftpClient(content)
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, fake_sftp)
    start_byte = 1_000
    max_byte_count = 100_000

    piece = outer._read_file_tail_from_offset_via_paramiko(
        "/agent/events/events.jsonl", start_byte, max_byte_count, None
    )

    assert piece.file_size == len(content)
    assert piece.content == content[start_byte : start_byte + max_byte_count]
    assert fake_sftp.opened_files[-1].prefetched_file_sizes == [start_byte + max_byte_count]


def test_a_local_read_is_capped_at_the_byte_cap(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"0123456789")
    outer = OuterHost(
        id=HostId.generate(), connector=PyinfraConnector(create_local_pyinfra_host()), mngr_ctx=temp_mngr_ctx
    )

    piece = outer.read_file_tail_from_offset(path, 2, max_byte_count=3)

    assert piece.file_size == 10
    assert piece.content == b"234"


def test_read_file_tail_from_offset_stops_at_the_size_it_reported(temp_mngr_ctx: MngrContext) -> None:
    """Content must not run past ``file_size``, even while the file is being appended to.

    The stat happens before the read, so a live ``events.jsonl`` can gain bytes in
    between. The interface promises the two agree, and callers rely on it: the poll's
    rotation test compares its saved offset against ``file_size``, so content reaching
    past that size could push the offset beyond the last size the caller ever saw.
    """
    content = b"x" * 5_000
    appended = b"y" * 900
    fake_sftp = _GrowingFakeSftpClient(content, appended)
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, fake_sftp)

    tail = outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    assert fake_sftp.stat_size == len(content)
    assert tail.file_size == len(content)
    # The bytes appended after the stat wait for the next poll rather than
    # arriving with a size that does not account for them.
    assert len(tail.content) == len(content)
    assert tail.content == content


def test_local_read_file_tail_from_offset_stops_at_the_size_it_reported(
    tmp_path: Path, local_outer_host: OuterHost
) -> None:
    """The local path owes the same guarantee as the remote one.

    Bounding it is invisible on a static file, so without a file that grows between
    the stat and the read the bound could be deleted and every other test would
    still pass.
    """

    class _GrowingPath(Path):
        """A path that gains bytes at the moment it is stat'd, as a live log does."""

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            result = super().stat(follow_symlinks=follow_symlinks)
            with open(self, "ab") as appended:
                appended.write(b"y" * 900)
            return result

    content = b"x" * 5_000
    events_path = _GrowingPath(tmp_path / "events.jsonl")
    events_path.write_bytes(content)

    tail = local_outer_host.read_file_tail_from_offset(events_path, 0)

    assert tail.file_size == len(content)
    assert len(tail.content) == len(content)
    assert tail.content == content


class _FakeSftpClientVanishingOnOpen(_FakeSftpClient):
    """SFTP channel whose file is unlinked between the stat and the open."""

    def open(self, path: str, mode: str = "r") -> _FakeSftpFile:
        raise IOError("No such file")


def test_read_file_tail_from_offset_raises_file_not_found_when_the_file_vanishes_after_the_stat(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A file rotated away between the stat and the open must still surface as FileNotFoundError.

    That race is the ordinary case here -- this primitive polls an events.jsonl that rotates --
    and the interface documents FileNotFoundError for a missing file, so callers can tell it
    apart from a read that failed.
    """
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClientVanishingOnOpen(b"first line\n"))

    with pytest.raises(FileNotFoundError):
        outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)


def test_tail_reads_on_a_remote_host_reuse_one_sftp_channel(temp_mngr_ctx: MngrContext) -> None:
    """Every new SFTP channel makes sshd start an sftp-server process, so a follow polling once a second must not open one per read."""
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClient(b"first line\n"))

    for _ in range(3):
        tail = outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, 5.0)
        assert tail.content == b"first line\n"

    assert len(outer.created_sftp_clients) == 1
    assert outer.fake_sftp.channel.closed is False
    assert outer.fake_sftp.channel.timeout == 5.0


def test_a_tail_read_opens_a_new_sftp_channel_once_the_kept_one_has_closed(temp_mngr_ctx: MngrContext) -> None:
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClient(b"first line\n"))
    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    outer.fake_sftp.channel.closed = True
    tail = outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    assert tail.content == b"first line\n"
    assert len(outer.created_sftp_clients) == 2


def test_a_failed_tail_read_closes_the_kept_sftp_channel(temp_mngr_ctx: MngrContext) -> None:
    """A read that fails part way can leave the channel's framing out of step, so the next read must not reuse it."""
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClient(b"first line\n"))
    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)
    failing_channel = outer.fake_sftp.channel

    with pytest.raises(EOFError):
        with outer._kept_sftp_channel(None):
            raise EOFError("stream ended mid-packet")

    assert failing_channel.closed is True
    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)
    assert len(outer.created_sftp_clients) == 2


def test_a_missing_file_keeps_the_sftp_channel(temp_mngr_ctx: MngrContext) -> None:
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClientVanishingOnOpen(b"first line\n"))

    for _ in range(2):
        with pytest.raises(FileNotFoundError):
            outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    assert len(outer.created_sftp_clients) == 1
    assert outer.fake_sftp.channel.closed is False


def test_disconnect_closes_the_kept_sftp_channel(temp_mngr_ctx: MngrContext) -> None:
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClient(b"first line\n"))
    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    outer.disconnect()

    assert outer.fake_sftp.channel.closed is True


class _FakeSftpClientWithEmptyDirectory(_FakeSftpClient):
    """Also lists every directory as empty."""

    def listdir_attr(self, path: str) -> list[SFTPAttributes]:
        return []


def test_directory_listings_and_tail_reads_share_the_kept_sftp_channel(temp_mngr_ctx: MngrContext) -> None:
    """A follow rescans its sources between tail reads; the rescans must not open channels of their own."""
    outer = _make_outer_host_with_fake_sftp(temp_mngr_ctx, _FakeSftpClientWithEmptyDirectory(b"first line\n"))
    outer.connector.host.connected = True

    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)
    assert outer._list_directory_remote_with_retry(Path("/agent/events"), True) == []
    outer._read_file_tail_from_offset_via_paramiko("/agent/events/events.jsonl", 0, None, None)

    assert len(outer.created_sftp_clients) == 1
