"""End-to-end release test for the minds Latchkey remote-workspace auth flow.

Exercises the full ``mngr_latchkey`` remote-workspace lifecycle that minds
drives for VPS-backed workspaces -- against a **fake VPS** that is really this
very machine reached as ``root`` over SSH, so the test needs no cloud
credentials at all:

1. A throwaway root sshd is started on a random loopback port (via
   ``sudo``), and a ``[providers.docker]`` block pointing at
   ``ssh://root@127.0.0.1:<port>`` makes mngr treat this machine's own Docker
   daemon as a *remote* outer host. Latchkey's remote-vs-local decision is
   purely connector-based (``OuterHost.is_local``), so every genuinely-remote
   code path runs: VPS gateway provisioning and the credential/permission
   remote-state sync. The workspace container is created with the
   ``host.docker.internal`` mapping the VPS provider adds to every container
   (passed as a start arg here, since the docker provider does not), so it
   reaches the gateway over its docker bridge exactly as a VPS workspace does.
2. A workspace (Docker host + agent) is created through the same CLI flow
   minds' agent creator uses: ``mngr latchkey create-agent-env`` ->
   ``mngr create --host-env ...`` -> ``mngr latchkey link-permissions``.
3. ``mngr latchkey forward`` (the supervisor minds spawns), started without
   the doorway's installer so that it moves no machine, discovers the
   agent, provisions the VPS-resident gateway on the VPS's docker bridge
   address (the workspace's one fixed gateway URL names it), tunnels the
   desktop gateway onto the VPS for extension forwarding, and seeds the
   machine's own permissions file. The VPS starts out holding a stand-in for
   the owner-exec daemon an earlier build installed there, which the pass
   removes.

Asserted end-to-end, from *inside* the workspace via ``mngr exec``:

a. ``GET /permissions/self`` naming the desktops succeeds on
   ``$LATCHKEY_GATEWAY`` with the injected password (a remote workspace gets
   no permissions override), through the VPS gateway's desktop-forwarding
   extension, and naming none is answered by the VPS gateway itself with the
   permissions file it enforces.
b. A native ``/gateway/...`` request is served by that same VPS gateway and
   its listen password is wired to the desktop-derived value. Nothing listens
   on the retired port 1990, nothing is tunneled onto the container's own
   loopback port, no VPS->container reverse tunnel is registered, and the
   nftables policy keeping the gateway's port on the docker bridge is loaded
   on the VPS. That policy drops the owner-exec daemon's port everywhere, and
   nothing of the stand-in daemon is left.
c. Pushing the workspace's state to its machine the way the desktop app does
   -- open the workspace's outer host through its provider and hand the
   machine a grant (the ``slack-api`` scope granted in the local canonical
   file, riding the slack credentials seeded into the host's machine store) --
   lands both on the VPS synchronously: the permissions at
   ``/root/.latchkey/permissions.json`` and the credentials at
   ``/root/.latchkey/credentials.json.enc``. Reading the machine back then
   answers with what it now holds.
d. The installed package recorded its generation on the VPS. With that file
   rewritten to a newer generation, a provisioning pass and a read of the
   machine both stop at it: the installed package is the same build
   afterwards and the gateway is still running. With the file put back, a
   pass provisions the machine as before and nothing it held is lost.
e. A forward that holds the doorway's installer moves the machine to
   generation 2 by itself, on its own pass. The machine then runs the doorway
   (``libs/doorway``) in the gateway's place: the ``mngr-latchkey`` package is
   gone, supervisord is masked, and the doorway's unit is active. The doorway
   answers its status on
   its owner socket and the workspace's requests on the port the gateway
   served. It keeps the machine's policy as the machine's own, in a format the
   old package does not read: a policy a desktop pushes is refused where the
   push is made, and so is a move back to generation 1, which leaves the
   doorway running.

Gating: this test is deliberately invasive on the machine that runs it (it
needs passwordless ``sudo`` to run a root sshd, apt-installs ``supervisor``
and ``nftables`` on the "VPS" = this machine, dpkg-installs the
``mngr-latchkey`` package (which lays its files down system-wide --
``/usr/lib/mngr-latchkey``, the supervisord drop-ins under
``/etc/supervisor/conf.d/``, the curl shims under ``/usr/local/bin``, and the
nftables policy plus the ``mngr-bridge-services-firewall`` systemd unit that
drop the gateway's port off ``docker0``/loopback, port 8794 everywhere, and
every other new connection any container on this machine opens into it over
``docker0`` -- and npm-installs the latchkey CLI globally as root), later
has the doorway's installer apt-install the ``imbue-doorway`` package in its
place (``/usr/lib/imbue-doorway`` and the ``imbue-doorway`` systemd units, with
``supervisor.service`` masked; where apt can read Imbue's repository of
development builds, the installer also points apt at it, with a sources entry
and a keyring the test removes again), installs
and enables a stand-in ``owner-exec-vm`` systemd unit for the pass to remove,
and writes under ``/root/.latchkey`` + ``/run/mngr-latchkey``), so it is
opt-in via ``MNGR_LATCHKEY_E2E_TESTS=1``. CI sets the variable in the
``test-minds-release`` job (the ``run_minds_release_tests`` manual dispatch),
which runs on a throwaway GitHub ubuntu runner. Once opted in, missing
prerequisites are hard *failures*, not skips, so a broken CI environment can
never silently hollow the test out. One of them is the doorway's machine
package for this machine's architecture, built into ``libs/doorway/dist-package``
by ``just doorway-package`` (which builds for ``amd64`` unless it is given
another): the test installs this checkout's doorway, and nothing from the
repository.

Run manually (on a disposable Linux machine!):

    just doorway-package
    MNGR_LATCHKEY_E2E_TESTS=1 just test apps/minds/test_latchkey_e2e.py
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest
from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.latchkey.machine_access import _load_provider_context
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.main import reset_plugin_manager
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.registry import reset_backend_registry
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.ssh import quote_ssh_option_value
from imbue.mngr.utils.testing import build_test_known_hosts_file
from imbue.mngr.utils.testing import find_free_port
from imbue.mngr.utils.testing import generate_ssh_keypair
from imbue.mngr.utils.testing import is_port_open
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY_PASSWORD
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE
from imbue.mngr_latchkey.core import AGENT_SIDE_LATCHKEY_PORT
from imbue.mngr_latchkey.core import AGENT_SIDE_SIGNED_LISTENER_PORT
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.docker_bridge import BRIDGE_SERVICES_NFT_TABLE
from imbue.mngr_latchkey.docker_bridge import DOCKER_BRIDGE_INTERFACE_NAME
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.doorway_source import doorway_channel_word
from imbue.mngr_latchkey.doorway_source import doorway_repository_word
from imbue.mngr_latchkey.encryption_key import encryption_key_path
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import NEWEST_DRIVEN_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import stored_machine_encryption_key
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import send_doorway_owner_request
from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.doorway_package import DoorwayMachinePackage
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachineOperationOwnedError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.errors import is_caused_by_newer_machine
from imbue.mngr_latchkey.remote.package import DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.package import RETIRED_OWNER_EXEC_PORT
from imbue.mngr_latchkey.remote.package import RETIRED_OWNER_EXEC_UNIT_NAME
from imbue.mngr_latchkey.remote.package import remote_package_context
from imbue.mngr_latchkey.remote.provisioning import CONTAINER_TUNNEL_KEY_FILENAME
from imbue.mngr_latchkey.remote.provisioning import GATEWAY_PROGRAM_NAME
from imbue.mngr_latchkey.remote.provisioning import LATCHKEY_VERSION
from imbue.mngr_latchkey.remote.provisioning import TUNNEL_CONF_FILENAME
from imbue.mngr_latchkey.remote.provisioning import provision_remote_gateway
from imbue.mngr_latchkey.remote.provisioning import set_machine_generation
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import forward_events_log_path
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import save_permissions
from imbue.mngr_latchkey.testing import MIGRATION_CONTEXT
from imbue.mngr_vps.container_setup import OUTER_HOST_ADD_HOST_ARGS

# Opt-in gate; see the module docstring for why this is not enabled by default.
_OPT_IN_ENV_VAR: Final[str] = "MNGR_LATCHKEY_E2E_TESTS"

# NOTE: the ``rsync`` mark is for mngr's host provisioning, not the source
# transfer or the latchkey state sync: the source checkout handed to
# ``mngr create`` is a *git repo*, so the work-dir transfer resolves to
# GIT_MIRROR (git push), and the state sync ships the latchkey state to the
# VPS over SFTP (``write_file``) -- but creating the workspace's *new remote
# docker host* uploads the collected deploy files (the isolated profile's
# config/settings) with one rsync (``on_host_created`` ->
# ``provision_mngr_on_host`` -> ``upload_files_in_bulk``), which the
# resource guard observes on every run.
pytestmark = [
    pytest.mark.release,
    pytest.mark.docker,
    # Step (c) opens the workspace's outer host in-process through the docker
    # provider, which talks to the daemon with the docker SDK.
    pytest.mark.docker_sdk,
    pytest.mark.rsync,
    pytest.mark.timeout(1800),
    pytest.mark.skipif(
        os.environ.get(_OPT_IN_ENV_VAR) != "1",
        reason=f"{_OPT_IN_ENV_VAR}=1 not set (this test runs a root sshd and installs packages on this machine)",
    ),
]

# The fake VPS is this machine's loopback, reached as root over the throwaway sshd.
_VPS_SSH_HOST: Final[str] = "127.0.0.1"

# The one fixed gateway URL a VPS workspace carries: its outer host, by docker's
# conventional name for it, on the fixed agent-side port.
_WORKSPACE_GATEWAY_URL: Final[str] = f"http://{OUTER_HOST_HOSTNAME_IN_CONTAINER}:{AGENT_SIDE_LATCHKEY_PORT}"

# The ``docker run`` mapping that makes the container resolve that name, as a
# single start arg. The VPS provider adds it to every container it creates; the
# docker provider this test stands in a VPS with does not, so the create passes
# it explicitly.
_OUTER_HOST_START_ARG: Final[str] = "=".join(OUTER_HOST_ADD_HOST_ARGS)

# Paths the remote-gateway provisioning writes on the "VPS" (= this machine,
# as root). Mirrors mngr_latchkey.remote.package's remote layout: the remote
# LATCHKEY_DIRECTORY is ``$HOME/.latchkey`` for the root ssh user, and the
# gateway itself (its supervisord programs, scripts and extension) is the
# ``mngr-latchkey`` Debian package.
_VPS_LATCHKEY_DIR: Final[str] = "/root/.latchkey"
_VPS_PERMISSIONS_PATH: Final[str] = f"{_VPS_LATCHKEY_DIR}/permissions.json"
_VPS_CREDENTIALS_PATH: Final[str] = f"{_VPS_LATCHKEY_DIR}/credentials.json.enc"
_VPS_PACKAGE_NAME: Final[str] = "mngr-latchkey"
_VPS_DOORWAY_PACKAGE_NAME: Final[str] = "imbue-doorway"
_VPS_DOORWAY_UNIT_NAME: Final[str] = "imbue-doorway"
# Where ``just doorway-package`` leaves the doorway's installer and machine package.
_DOORWAY_PACKAGE_DIRECTORY: Final[Path] = Path(__file__).resolve().parents[2] / "libs" / "doorway" / "dist-package"
# What the machine is set up to follow. The test installs the package built in this checkout, so nothing is taken
# from the repository; it is the one of development builds so that this machine never trusts the release key.
_DOORWAY_SOURCE: Final[DoorwaySource] = DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.STABLE)
# What the doorway's installer and its updater may leave on a machine that no package owns: apt's sources entry
# and the keyring of the repository of development builds, where apt could read it, and the updater's state.
_VPS_DOORWAY_INSTALLER_LEFTOVERS: Final[tuple[str, ...]] = (
    "/etc/apt/sources.list.d/imbue-doorway.sources",
    "/etc/apt/keyrings/imbue-doorway-dev.asc",
    "/var/lib/imbue-doorway",
    "/run/imbue-doorway-update",
)
# The reverse tunnel's target and keypair, which provisioning writes only for a
# container that cannot resolve the outer host; this test's container can, so
# neither may exist.
_VPS_TUNNEL_CONF_PATH: Final[str] = f"{_VPS_LATCHKEY_DIR}/{TUNNEL_CONF_FILENAME}"
_VPS_TUNNEL_KEY_PATH: Final[str] = f"{_VPS_LATCHKEY_DIR}/{CONTAINER_TUNNEL_KEY_FILENAME}"

# Latchkey scope granted in step (c). Must be a scope the bundled
# services.json catalog maps back to the ``slack`` service, so the
# credential sync ships the seeded slack credentials.
_GRANTED_SCOPE: Final[str] = "slack-api"
_GRANTED_SERVICE: Final[str] = "slack"
# A second rule of the same scope, in the policy whose push a machine that runs the doorway refuses.
_PERMISSION_OF_REFUSED_PUSH: Final[str] = "slack-read-all"

# Subprocess budgets. The docker host-image build (debian-slim + a handful of
# apt packages) plus container start dominates the create; VPS provisioning
# (apt-get install nftables + supervisor, npm install -g latchkey, as root over
# ssh) dominates the forward-driven phase.
_NPM_INSTALL_TIMEOUT_SECONDS: Final[float] = 300.0
_CREATE_TIMEOUT_SECONDS: Final[int] = 900
_QUICK_MNGR_TIMEOUT_SECONDS: Final[int] = 120
_DESKTOP_GATEWAY_REACHABLE_TIMEOUT_SECONDS: Final[float] = 300.0
_VPS_GATEWAY_REACHABLE_TIMEOUT_SECONDS: Final[float] = 480.0
_PERMISSIONS_SEED_TIMEOUT_SECONDS: Final[float] = 180.0
# A forward's own pass uploads the doorway's package and has apt install it, after the forward has started
# its gateway and discovered the agent.
_MACHINE_MOVE_TIMEOUT_SECONDS: Final[float] = 600.0
# What is left of that pass once the doorway's unit is up: a read of the machine, and the update that hands the
# doorway the address its listeners bind.
_DOORWAY_SERVING_TIMEOUT_SECONDS: Final[float] = 180.0
_FORWARD_STOP_TIMEOUT_SECONDS: Final[float] = 30.0
_POLL_INTERVAL_SECONDS: Final[float] = 3.0

# Marker prefixing the HTTP status code in the secondary-gateway probes, so
# the status is extractable from ``mngr exec`` output even if mngr adds its
# own lines around the remote command's stdout. The pattern deliberately
# excludes ``000``: that is curl's ``%{http_code}`` placeholder for "no HTTP
# transaction completed" (e.g. connection refused while the VPS gateway is
# still being provisioned), which the pollers must treat as not-yet-reachable
# rather than as a response. The probes cannot key off exit codes instead:
# ``mngr exec`` does not reliably propagate the remote command's exit status.
_HTTP_STATUS_MARKER: Final[str] = "LK_E2E_HTTP_STATUS:"
_HTTP_STATUS_PATTERN: Final[re.Pattern[str]] = re.compile(re.escape(_HTTP_STATUS_MARKER) + r"([1-9]\d{2})")
# What a probe of a port nothing listens on prints: the marker (so the probe
# is known to have run) followed by curl's no-transaction placeholder.
_CLOSED_PORT_STATUS: Final[str] = f"{_HTTP_STATUS_MARKER}000"


def _require(condition: bool, message: str) -> None:
    """Fail (not skip) when an opted-in run is missing a prerequisite.

    The opt-in env var is the only skip condition; everything after it must
    hold, otherwise a misconfigured CI runner would silently skip the test.
    """
    if not condition:
        pytest.fail(f"{_OPT_IN_ENV_VAR}=1 is set but a prerequisite is missing: {message}")


def _find_sshd_binary() -> Path | None:
    """Locate the sshd binary (PATH first, then the standard Debian location)."""
    which_result = shutil.which("sshd")
    if which_result is not None:
        return Path(which_result)
    debian_sshd = Path("/usr/sbin/sshd")
    return debian_sshd if debian_sshd.is_file() else None


def _sftp_server_path() -> Path:
    """Platform-appropriate sftp-server path (the outer-host SFTP writes need it)."""
    macos_path = Path("/usr/libexec/sftp-server")
    return macos_path if macos_path.is_file() else Path("/usr/lib/openssh/sftp-server")


def _install_latchkey_cli(prefix_dir: Path) -> Path:
    """npm-install the pinned upstream latchkey CLI into ``prefix_dir`` and return its binary path.

    Uses the same version pin the VPS provisioning installs remotely
    (:data:`LATCHKEY_VERSION`), so both gateways run identical latchkey builds.
    """
    prefix_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "npm",
            "install",
            "--prefix",
            str(prefix_dir),
            "--no-fund",
            "--no-audit",
            "--loglevel=error",
            f"latchkey@{LATCHKEY_VERSION}",
        ],
        capture_output=True,
        text=True,
        timeout=_NPM_INSTALL_TIMEOUT_SECONDS,
    )
    _require(result.returncode == 0, f"npm install latchkey@{LATCHKEY_VERSION} failed:\n{result.stderr}")
    binary = prefix_dir / "node_modules" / ".bin" / "latchkey"
    _require(binary.is_file(), f"latchkey binary missing after npm install at {binary}")
    return binary


@contextmanager
def _root_sshd(scratch: Path, authorized_public_key: str) -> Generator[tuple[int, Path], None, None]:
    """Run a throwaway root sshd on a random loopback port; yield ``(port, host_key_path)``.

    The daemon runs as root (via ``sudo``) so the SSH login lands as ``root``
    -- the user the remote-gateway provisioning requires (it apt-installs
    packages, writes supervisord drop-ins, and uses a root-owned tmpfs
    runtime dir). ``StrictModes no`` lets sshd accept the test-user-owned
    key/config files without any chown dance. ``PidFile none`` keeps sshd
    from dropping a root-owned file into the pytest tmp tree (which would
    break tmp_path cleanup).
    """
    sshd_binary = _find_sshd_binary()
    _require(sshd_binary is not None, "sshd not found (install openssh-server)")
    # Narrow for the type checker; _require already failed the test when None.
    assert sshd_binary is not None

    sshd_dir = scratch / "root-sshd"
    sshd_dir.mkdir()
    host_key_path = sshd_dir / "ssh_host_ed25519_key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(host_key_path), "-N", "", "-q"],
        check=True,
        timeout=30,
    )
    authorized_keys_path = sshd_dir / "authorized_keys"
    authorized_keys_path.write_text(authorized_public_key)

    port = find_free_port()
    sshd_config_path = sshd_dir / "sshd_config"
    sshd_config_path.write_text(
        f"""
Port {port}
ListenAddress {_VPS_SSH_HOST}
HostKey {host_key_path}
AuthorizedKeysFile {authorized_keys_path}
PermitRootLogin prohibit-password
PasswordAuthentication no
ChallengeResponseAuthentication no
UsePAM no
StrictModes no
PidFile none
AllowUsers root
Subsystem sftp {_sftp_server_path()}
"""
    )

    # sshd's privilege-separation directory must exist before it will start.
    subprocess.run(["sudo", "-n", "mkdir", "-p", "/run/sshd"], check=True, timeout=30)
    process = subprocess.Popen(
        ["sudo", "-n", str(sshd_binary), "-D", "-e", "-f", str(sshd_config_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    try:
        is_up = poll_until(lambda: is_port_open(port), timeout=30.0, poll_interval=0.2)
        _require(is_up, f"root sshd failed to start listening on {_VPS_SSH_HOST}:{port}")
        yield port, host_key_path
    finally:
        # The spawned pair (sudo + sshd) runs as root, so a plain
        # ``process.terminate()`` from this non-root test process would fail
        # with EPERM. Deliver SIGTERM through sudo instead; sudo forwards it
        # to the sshd it runs. If that fails to bring it down, locate the
        # surviving sshd by its unique per-test config path and kill those
        # exact PIDs (never a broad pattern).
        subprocess.run(["sudo", "-n", "kill", str(process.pid)], capture_output=True, text=True, timeout=30)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            surviving = subprocess.run(
                ["pgrep", "-f", str(sshd_config_path)], capture_output=True, text=True, timeout=30
            )
            for pid in surviving.stdout.split():
                subprocess.run(["sudo", "-n", "kill", "-9", pid], capture_output=True, text=True, timeout=30)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Best-effort teardown must not raise (it would mask the
                # test's own failure); a lingering loopback-only sshd on a
                # throwaway machine is tolerable, but say so loudly.
                logger.warning("root sshd (pid {}) could not be torn down; it may linger until reboot", process.pid)


def _write_ssh_client_setup(home: Path, private_key: Path, host_key_path: Path, port: int) -> Path:
    """Materialize the SSH client config for the fake VPS; return the config path.

    Written into the isolated ``home``'s ``.ssh/`` so paramiko-based consumers
    (pyinfra's outer-host connector, docker-py's ssh transport -- both resolve
    ``~`` via ``$HOME``) pick up the key, the config, and the pre-populated
    known_hosts. The OpenSSH *binary* ignores ``$HOME`` (it resolves ``~``
    from the passwd entry), so CLI consumers -- notably the ``docker`` CLI's
    ssh transport for ``DOCKER_HOST=ssh://...`` -- are covered separately by
    the PATH shim from :func:`_write_ssh_binary_shim`, which forces this
    config file via ``ssh -F``.
    """
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    identity_path = ssh_dir / "id_ed25519"
    identity_path.write_bytes(private_key.read_bytes())
    identity_path.chmod(0o600)
    known_hosts_path = build_test_known_hosts_file(host_key_path, port, ssh_dir / "known_hosts")
    config_path = ssh_dir / "config"
    # Scoped to the fake-VPS loopback host. mngr's own ssh invocations against
    # *containers* also target 127.0.0.1 but pass explicit -p/-i/-o flags,
    # which take precedence over everything configured here.
    config_path.write_text(
        f"""
Host {_VPS_SSH_HOST}
  User root
  Port {port}
  IdentityFile {quote_ssh_option_value(identity_path)}
  UserKnownHostsFile {quote_ssh_option_value(known_hosts_path)}
  StrictHostKeyChecking accept-new
"""
    )
    config_path.chmod(0o600)
    return config_path


def _write_ssh_binary_shim(shim_dir: Path, ssh_config_path: Path) -> None:
    """Drop an ``ssh`` shim into ``shim_dir`` that forces our client config via ``-F``.

    The OpenSSH binary resolves its default config from the passwd home, not
    ``$HOME``, so the isolated-home config alone never reaches CLI consumers.
    Prepending this shim to ``PATH`` covers them (the ``docker`` CLI's
    ``ssh://`` transport, git-over-ssh pushes into the container, rsync's ssh
    transport) without touching the real user's ``~/.ssh``.
    """
    real_ssh = shutil.which("ssh")
    _require(real_ssh is not None, "ssh client binary not found")
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim_path = shim_dir / "ssh"
    shim_path.write_text(f'#!/bin/sh\nexec {shlex.quote(str(real_ssh))} -F {shlex.quote(str(ssh_config_path))} "$@"\n')
    shim_path.chmod(0o755)


def _make_temp_git_repo(tmp_path: Path) -> Path:
    """A throwaway git repo used as ``mngr create``'s source checkout (cwd)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("latchkey e2e release test source\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)
    return repo


def _build_release_env(
    tmp_path: Path, home: Path, shim_dir: Path, vps_ssh_port: int, latchkey_binary: Path
) -> dict[str, str]:
    """Build the subprocess env + opted-in mngr config for the release test.

    Writes a self-contained project ``settings.toml`` (pointed at via
    ``MNGR_PROJECT_CONFIG_DIR``) whose docker provider targets the fake VPS's
    daemon over SSH -- the one configuration that makes the workspace's outer
    host *remote* from latchkey's perspective. ``MNGR_HOST_DIR`` and ``HOME``
    are isolated to tmp so no developer mngr profile / config is loaded.
    """
    settings_dir = tmp_path / "config"
    settings_dir.mkdir()
    settings_dir.joinpath("settings.toml").write_text(
        "is_allowed_in_pytest = true\n"
        "\n[providers.docker]\n"
        'backend = "docker"\n'
        f'host = "ssh://root@{_VPS_SSH_HOST}:{vps_ssh_port}"\n'
        "\n[providers.modal]\nis_enabled = false\n"
        "\n[providers.vultr]\nis_enabled = false\n"
        "\n[providers.ovh]\nis_enabled = false\n"
        "\n[providers.imbue_cloud]\nis_enabled = false\n"
    )
    env = dict(os.environ)
    env["MNGR_PROJECT_CONFIG_DIR"] = str(settings_dir)
    env["MNGR_HOST_DIR"] = str(tmp_path / "mngr_home")
    env["HOME"] = str(home)
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir(parents=True, exist_ok=True)
    env["MNGR_LATCHKEY_DIRECTORY"] = str(latchkey_directory)
    env["MNGR_LATCHKEY_BINARY"] = str(latchkey_binary)
    env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
    return env


def _run_mngr(
    env: dict[str, str], cwd: Path, *args: str, timeout: int = _QUICK_MNGR_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Run the monorepo's ``mngr`` (the dev shim / venv entry point on PATH).

    stdout and stderr are streamed to separate files (outside ``cwd``, so the
    source git repo stays clean for ``mngr create``) and returned in the
    CompletedProcess, so JSON/JSONL stdout stays parseable and a stuck command
    is still diagnosable on timeout.
    """
    command_label = args[0] if args else "cmd"
    stdout_path = cwd.parent / f"mngr-{command_label}-{uuid.uuid4().hex}.out"
    stderr_path = stdout_path.with_suffix(".err")
    with stdout_path.open("w") as stdout_file, stderr_path.open("w") as stderr_file:
        process = subprocess.Popen(
            ["mngr", *args],
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
            cwd=str(cwd),
            env=env,
        )
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            returncode = 124
    return subprocess.CompletedProcess(
        args=list(args), returncode=returncode, stdout=stdout_path.read_text(), stderr=stderr_path.read_text()
    )


def _run_on_vps(ssh_config_path: Path, command: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    """Execute ``command`` on the fake VPS (this machine, as root over the throwaway sshd)."""
    return subprocess.run(
        ["ssh", "-F", str(ssh_config_path), f"root@{_VPS_SSH_HOST}", command],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse_created_event(create_stdout: str) -> tuple[str, str]:
    """Extract ``(agent_id, host_id)`` from ``mngr create --format jsonl`` output."""
    for line in create_stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "created":
            agent_id = event.get("agent_id")
            host_id = event.get("host_id")
            assert isinstance(agent_id, str) and agent_id, f"created event missing agent_id: {event}"
            assert isinstance(host_id, str) and host_id, f"created event missing host_id: {event}"
            return agent_id, host_id
    pytest.fail(f"no 'created' event found in mngr create output:\n{create_stdout}")


def _first_json_object(text: str) -> dict[str, object] | None:
    """The first JSON object in ``text``, or None (``mngr exec`` appends a status line).

    The object may be on one line or indented over several: a machine's
    gateway writes the first and its doorway the second.
    """
    decoder = json.JSONDecoder()
    line_start = 0
    for line in text.splitlines(keepends=True):
        object_start = line_start + len(line) - len(line.lstrip())
        line_start += len(line)
        if not text.startswith("{", object_start):
            continue
        try:
            parsed, _ = decoder.raw_decode(text, object_start)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _read_vps_permissions(ssh_config_path: Path) -> dict[str, object] | None:
    """The permissions file the VPS gateway enforces, or None while it is absent or unreadable."""
    result = _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}")
    if result.returncode != 0:
        return None
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _assert_bridge_firewall_fences_the_gateway(ssh_config_path: Path) -> str:
    """Assert the policy that keeps the gateway's port on the docker bridge is loaded, and return its listing.

    What holds whichever package loaded it: the port is dropped on every other
    interface, nothing else is accepted from the bridge but the port of the
    doorway's signed listener, and the container's other new connections into
    the VPS are dropped.
    """
    bridge_firewall = _run_on_vps(ssh_config_path, f"nft list table inet {BRIDGE_SERVICES_NFT_TABLE}")
    assert bridge_firewall.returncode == 0, (
        f"the nftables table {BRIDGE_SERVICES_NFT_TABLE} is not loaded on the VPS:\n"
        f"stdout:\n{bridge_firewall.stdout}\nstderr:\n{bridge_firewall.stderr}"
    )
    assert f'iifname != "{DOCKER_BRIDGE_INTERFACE_NAME}"' in bridge_firewall.stdout, (
        f"the loaded {BRIDGE_SERVICES_NFT_TABLE} table carries no docker-bridge rule:\n{bridge_firewall.stdout}"
    )
    # nft lists a set of one port either as the set or as the bare port. The
    # doorway's package accepts its signed listener's port beside the gateway's.
    accepted_from_the_bridge = [
        line.strip()
        for line in bridge_firewall.stdout.splitlines()
        if f'iifname "{DOCKER_BRIDGE_INTERFACE_NAME}"' in line and line.strip().endswith("accept")
    ]
    assert len(accepted_from_the_bridge) == 1 and re.search(
        rf"tcp dport (?:\{{ )?{AGENT_SIDE_LATCHKEY_PORT}(?:, {AGENT_SIDE_SIGNED_LISTENER_PORT})?(?: \}})? accept$",
        accepted_from_the_bridge[0],
    ), (
        f"the loaded {BRIDGE_SERVICES_NFT_TABLE} table does not accept the gateway port, and beside it at most "
        f"the signed listener's, from the docker bridge:\n{bridge_firewall.stdout}"
    )
    bridge_new_connection_drop = rf'iifname "{DOCKER_BRIDGE_INTERFACE_NAME}" ct state new counter .*\bdrop\b'
    assert re.search(bridge_new_connection_drop, bridge_firewall.stdout), (
        f"the loaded {BRIDGE_SERVICES_NFT_TABLE} table does not drop the container's other new connections "
        f"into the VPS:\n{bridge_firewall.stdout}"
    )
    return bridge_firewall.stdout


def _assert_owner_exec_port_dropped(bridge_firewall_listing: str) -> None:
    """Assert the ``mngr-latchkey`` package's policy drops the retired owner-exec daemon's port on every interface."""
    assert re.search(
        rf"^\s*tcp dport (?:\{{ )?{RETIRED_OWNER_EXEC_PORT}(?: \}})? counter .*\bdrop$",
        bridge_firewall_listing,
        re.MULTILINE,
    ), (
        f"the loaded {BRIDGE_SERVICES_NFT_TABLE} table does not drop the owner-exec daemon's port on every "
        f"interface:\n{bridge_firewall_listing}"
    )


def _seed_machine_store_slack_credentials(latchkey_binary: Path, latchkey_directory: Path, host_id: str) -> None:
    """Store fake slack credentials in the *machine store* of ``host_id``.

    This is where a sign-in for a remote workspace lands in production (the
    machine store is the desktop's cache of that machine's own credentials),
    and what a queued connect update hands over to the machine. Uses ``latchkey
    auth set`` with an explicit ``LATCHKEY_ENCRYPTION_KEY`` -- the desktop's
    per-directory key, which the machine store shares by symlink.
    """
    key_file = encryption_key_path(latchkey_directory)
    assert key_file.is_file(), f"latchkey encryption key missing at {key_file} (create-agent-env should create it)"
    store_dir = materialize_machine_store(latchkey_directory, plugin_data_dir(latchkey_directory), HostId(host_id))
    env = dict(os.environ)
    env["LATCHKEY_DIRECTORY"] = str(store_dir)
    env["LATCHKEY_ENCRYPTION_KEY"] = key_file.read_text().strip()
    result = subprocess.run(
        [
            str(latchkey_binary),
            "auth",
            "set",
            _GRANTED_SERVICE,
            "-H",
            f"Authorization: Bearer xoxc-latchkey-e2e-fake-{uuid.uuid4().hex}",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"latchkey auth set {_GRANTED_SERVICE} failed:\n{result.stderr}\n{result.stdout}"


def _grant_scope_in_host_permissions(latchkey_directory: Path, host_id: str, permission: str = "any") -> Path:
    """Append an ``{_GRANTED_SCOPE}: [<permission>]`` rule to the host's canonical permissions file.

    Uses the plugin's own load/save helpers, the way every desktop-side edit
    does. Pushing it to the machine is the caller's next step. Returns the
    canonical permissions path.
    """
    data_dir = plugin_data_dir(latchkey_directory)
    permissions_path = permissions_path_for_host(data_dir, HostId(host_id))
    assert permissions_path.is_file(), (
        f"canonical host permissions file missing at {permissions_path}; link-permissions should have created it"
    )
    config = load_permissions(permissions_path)
    updated = LatchkeyPermissionsConfig(
        rules=config.rules + ({_GRANTED_SCOPE: [permission]},),
        schemas=config.schemas,
    )
    save_permissions(permissions_path, updated)
    assert stored_machine_encryption_key(data_dir, HostId(host_id)) is not None, (
        "the host's machine encryption key has not been recorded yet, so nothing can be pushed to its machine"
    )
    return permissions_path


@contextmanager
def _machine_of(
    env: dict[str, str], latchkey_directory: Path, latchkey_binary: Path, host_id: str
) -> Generator[MachineCredentials, None, None]:
    """Open the workspace's machine exactly as the desktop app does, under this test's mngr config.

    The app loads mngr's settings in-process and opens the workspace's outer
    host through its provider; here that config lives in ``env``, so it is
    applied to this process for the duration.
    """
    with _environment(env), ConcurrencyGroup(name="latchkey-e2e-providers") as concurrency_group:
        # The autouse plugin_manager fixture loads the backend registry in
        # local-only mode (no docker), and that load is sticky: the singleton
        # created below would otherwise find the registry already loaded and
        # never register the docker backend this provider block names. Start
        # from a clean registry so the singleton's own load includes it.
        reset_backend_registry()
        reset_plugin_manager()
        mngr_ctx = _load_provider_context(concurrency_group)
        provider = get_provider_instance(ProviderInstanceName("docker"), mngr_ctx)
        with provider.outer_host_for(HostId(host_id)) as outer:
            assert outer is not None and not outer.is_local, "the fake VPS did not resolve as a remote outer host"
            yield MachineCredentials(
                host=outer,
                latchkey=Latchkey(latchkey_directory=latchkey_directory, latchkey_binary=str(latchkey_binary)),
                host_id=HostId(host_id),
            )


def _run_provisioning_pass(machine: MachineCredentials) -> None:
    """Run one provisioning pass against an opened machine from this process, as the forward's discovery does."""
    provision_remote_gateway(
        machine.host,
        host_id=machine.host_id,
        # Read only for a container that needs the reverse tunnel, which the workspace's does not.
        container_ssh_user="root",
        container_ssh_port=22,
        latchkey=machine.latchkey,
        desktop_gateway_password=machine.latchkey.derive_gateway_password(),
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=None,
        doorway_source=_DOORWAY_SOURCE,
    )


def _move_machine(machine: MachineCredentials, target_generation: int, doorway_package: DoorwayMachinePackage) -> None:
    """Move an opened machine to ``target_generation``, as ``mngr latchkey set-machine-generation`` does."""
    set_machine_generation(
        machine.host,
        machine.host_id,
        target_generation,
        latchkey=machine.latchkey,
        desktop_gateway_password=machine.latchkey.derive_gateway_password(),
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=MIGRATION_CONTEXT,
        doorway_package=doorway_package,
        doorway_source=_DOORWAY_SOURCE,
    )


@contextmanager
def _environment(env: dict[str, str]) -> Generator[None, None, None]:
    """Run the block with ``env`` as this process's environment, then restore it."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _start_forward(
    repo: Path,
    env: dict[str, str],
    latchkey_flags: tuple[str, ...],
    forward_log_path: Path,
    events_log_path: Path,
    # A forward that holds the installer moves every generation 1 machine it provisions to the doorway.
    is_doorway_installer_held: bool,
) -> subprocess.Popen[bytes]:
    """Start ``mngr latchkey forward``, the supervisor minds spawns, with its console appended to the log."""
    doorway_installer_flags = (
        ("--doorway-package-directory", str(_DOORWAY_PACKAGE_DIRECTORY)) if is_doorway_installer_held else ()
    )
    with forward_log_path.open("ab") as forward_log:
        return subprocess.Popen(
            [
                "mngr",
                "latchkey",
                "forward",
                *latchkey_flags,
                *doorway_installer_flags,
                "--doorway-repository",
                doorway_repository_word(_DOORWAY_SOURCE.repository),
                "--doorway-channel",
                doorway_channel_word(_DOORWAY_SOURCE.channel),
                "--log-file",
                str(events_log_path),
            ],
            stdout=forward_log,
            stderr=subprocess.STDOUT,
            cwd=str(repo),
            env=env,
        )


def _stop_forward(forward_process: subprocess.Popen[bytes]) -> None:
    """Stop a forward and wait for it: its SIGTERM handler shuts its gateway down with it."""
    forward_process.terminate()
    try:
        forward_process.wait(timeout=_FORWARD_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        forward_process.kill()
        forward_process.wait()


def _is_doorway_serving_agents(host: OuterHostInterface, status_request: DoorwayOwnerRequest) -> bool:
    """Whether the doorway on ``host`` answers a status request by saying that its agent listener is serving."""
    try:
        answer = send_doorway_owner_request(host, status_request)
    except DoorwayOwnerRequestError as e:
        # systemd calls the doorway's unit active once its process is started, which is before the doorway has
        # opened the socket it answers its owner on.
        logger.debug("The doorway did not answer a status request: {}", e)
        return False
    try:
        status = json.loads(answer.body)
    except json.JSONDecodeError:
        return False
    return isinstance(status, dict) and status.get("agent_listener") == {"state": "SERVING", "reason": None}


def _forward_diagnostics(latchkey_directory: Path, forward_log_path: Path) -> str:
    """Assemble the forward supervisor's console log plus its structured error records.

    The console capture only carries bare "Unhandled exception in thread"
    lines: the forward's console sink does not render exception text. The
    structured ``events.jsonl`` in the plugin data dir records each error's
    exception *type and message* (``exception.value`` -- e.g. a
    ``RemoteGatewayError`` embeds the failing remote command's stderr), which
    names the failing provisioning step even though the full traceback is not
    persisted. Surface both so a provisioning failure is diagnosable straight
    from the assertion message.
    """
    sections = [f"forward console log:\n{forward_log_path.read_text()}"]
    events_path = forward_events_log_path(plugin_data_dir(latchkey_directory))
    if events_path.is_file():
        error_lines: list[str] = []
        for line in events_path.read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("level") not in ("ERROR", "CRITICAL"):
                continue
            error_lines.append(
                f"{record.get('timestamp')} [{record.get('function')}:{record.get('line')}] "
                f"{record.get('message')}  EXC: {json.dumps(record.get('exception'))}"
            )
        if error_lines:
            # The provisioning retry loop repeats the same failure every
            # discovery cycle; the most recent records carry the story.
            sections.append(
                "forward structured ERROR records (events.jsonl, most recent last):\n" + "\n".join(error_lines[-30:])
            )
    return "\n\n".join(sections)


def _exec_in_workspace(
    env: dict[str, str], cwd: Path, agent_address: str, command: str
) -> subprocess.CompletedProcess[str]:
    """Run a shell command inside the workspace container via ``mngr exec``."""
    return _run_mngr(env, cwd, "exec", agent_address, command, timeout=_QUICK_MNGR_TIMEOUT_SECONDS)


def _poll_workspace_probe(
    env: dict[str, str],
    cwd: Path,
    agent_address: str,
    command: str,
    is_success: Callable[[subprocess.CompletedProcess[str]], bool],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """Re-run an in-workspace probe until ``is_success`` or ``timeout``; return the last result."""
    last_result: list[subprocess.CompletedProcess[str]] = []

    def _attempt() -> bool:
        result = _exec_in_workspace(env, cwd, agent_address, command)
        last_result.append(result)
        return is_success(result)

    poll_until(_attempt, timeout=timeout, poll_interval=_POLL_INTERVAL_SECONDS)
    assert last_result, "probe never ran"
    return last_result[-1]


def _curl_gateway_command(gateway_url: str, headers: dict[str, str], request_path: str) -> str:
    """Build an in-container curl command against a gateway URL.

    ``-f`` makes 4xx/5xx exit non-zero so pollers can key off the exit code;
    the body is printed on success.
    """
    header_args = " ".join(f"-H {shlex.quote(f'{name}: {value}')}" for name, value in headers.items())
    return f"curl -fsS -m 10 {header_args} {gateway_url}{request_path}"


def _poll_enforced_policy_from_workspace(
    env: dict[str, str], cwd: Path, agent_address: str, password: str, ssh_config_path: Path
) -> subprocess.CompletedProcess[str]:
    """Ask the machine's gateway for ``/permissions/self`` from the workspace until it answers the policy it enforces.

    Naming no desktop, whichever software serves agents on the machine answers
    with its own permissions file. Returns the last probe, answered or not.
    """
    return _poll_workspace_probe(
        env,
        cwd,
        agent_address,
        _curl_gateway_command(_WORKSPACE_GATEWAY_URL, {"X-Latchkey-Gateway-Password": password}, "/permissions/self"),
        is_success=lambda result: (
            (answer := _first_json_object(result.stdout)) is not None
            and answer == _read_vps_permissions(ssh_config_path)
        ),
        timeout=_VPS_GATEWAY_REACHABLE_TIMEOUT_SECONDS,
    )


def _closed_port_probe_command(port: int) -> str:
    """Build an in-container curl command whose output says whether anything answers on the container's loopback ``port``.

    Prints ``_CLOSED_PORT_STATUS`` when nothing listens there (curl still prints
    its ``-w`` line on a refused connection) and a real status behind the
    marker when something does, so the caller reads the output rather than the
    exit status ``mngr exec`` does not reliably propagate.
    """
    return f"curl -sS -m 2 -o /dev/null -w '{_HTTP_STATUS_MARKER}%{{http_code}}' http://127.0.0.1:{port}/"


def _owner_exec_stand_in_paths() -> tuple[Path, Path, Path, Path]:
    """Where an earlier build's owner-exec daemon lives on a machine: its unit, binary, version stamp and config dir."""
    context = remote_package_context(DEFAULT_REMOTE_PACKAGE_LAYOUT)
    return (
        context.retired_owner_exec_unit_path,
        context.retired_owner_exec_binary_path,
        context.retired_owner_exec_version_stamp_path,
        DEFAULT_REMOTE_PACKAGE_LAYOUT.retired_owner_exec_config_dir,
    )


def _install_owner_exec_stand_in_command() -> str:
    """A script that leaves the VPS as an earlier build left it: the daemon's four paths, with its unit enabled and running.

    The stand-in binary only sleeps: what is under test is that the pass
    removes whatever occupies those paths, not the daemon itself.
    """
    unit_path, binary_path, version_stamp_path, config_dir = _owner_exec_stand_in_paths()
    unit = "\n".join(
        (
            "[Unit]",
            "Description=stand-in for the owner-exec daemon",
            "[Service]",
            f"ExecStart={binary_path}",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        )
    )
    return " && ".join(
        (
            f"mkdir -p {config_dir}",
            f"printf '%s\\n' 'role = \"vm\"' > {config_dir}/config.toml",
            f"printf '%s\\n' '#!/bin/sh' 'exec sleep 86427' > {binary_path}",
            f"chmod 755 {binary_path}",
            f"printf '%s\\n' v0.0.0-stand-in > {version_stamp_path}",
            f"printf '%s' {shlex.quote(unit)} > {unit_path}",
            "systemctl daemon-reload",
            f"systemctl enable --now {RETIRED_OWNER_EXEC_UNIT_NAME}",
        )
    )


def _remove_owner_exec_stand_in_command() -> str:
    unit_path, binary_path, version_stamp_path, config_dir = _owner_exec_stand_in_paths()
    return (
        f"systemctl disable --now {RETIRED_OWNER_EXEC_UNIT_NAME} >/dev/null 2>&1; "
        f"rm -rf {unit_path} {binary_path} {version_stamp_path} {config_dir}; systemctl daemon-reload"
    )


def test_latchkey_remote_workspace_gateways_and_state_sync_end_to_end(tmp_path: Path) -> None:
    """Remote workspace uses one VPS gateway; desktop routes and local state sync still work."""
    # Prerequisites (hard failures once opted in; see _require)
    _require(shutil.which("docker") is not None, "docker CLI not found")
    docker_probe = subprocess.run(["docker", "version"], capture_output=True, text=True, timeout=60)
    _require(docker_probe.returncode == 0, f"docker daemon not reachable:\n{docker_probe.stderr}")
    sudo_probe = subprocess.run(["sudo", "-n", "true"], capture_output=True, text=True, timeout=30)
    _require(sudo_probe.returncode == 0, "passwordless sudo unavailable (needed to run the root sshd)")
    _require(shutil.which("npm") is not None, "npm not found (needed to install the latchkey CLI)")
    _require(
        (_DOORWAY_PACKAGE_DIRECTORY / DOORWAY_PACKAGE_MANIFEST_FILENAME).is_file(),
        f"the doorway's machine package is not built at {_DOORWAY_PACKAGE_DIRECTORY} (run `just doorway-package`)",
    )
    doorway_package = load_doorway_machine_package(_DOORWAY_PACKAGE_DIRECTORY)
    architecture_probe = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True, timeout=30)
    _require(
        architecture_probe.returncode == 0,
        f"dpkg did not name this machine's architecture:\n{architecture_probe.stderr}",
    )
    machine_architecture = architecture_probe.stdout.strip()
    _require(
        machine_architecture in doorway_package.local_package_by_architecture,
        f"{_DOORWAY_PACKAGE_DIRECTORY} holds no doorway package for {machine_architecture} "
        f"(run `just doorway-package {machine_architecture}`)",
    )

    latchkey_binary = _install_latchkey_cli(tmp_path / "latchkey-cli")
    private_key, public_key = generate_ssh_keypair(tmp_path)

    with _root_sshd(tmp_path, public_key.read_text()) as (vps_ssh_port, host_key_path):
        home = tmp_path / "home"
        home.mkdir()
        ssh_config_path = _write_ssh_client_setup(home, private_key, host_key_path, vps_ssh_port)
        shim_dir = tmp_path / "shim-bin"
        _write_ssh_binary_shim(shim_dir, ssh_config_path)
        env = _build_release_env(tmp_path, home, shim_dir, vps_ssh_port, latchkey_binary)
        latchkey_directory = Path(env["MNGR_LATCHKEY_DIRECTORY"])
        repo = _make_temp_git_repo(tmp_path)
        latchkey_flags = ("--latchkey-directory", str(latchkey_directory), "--latchkey-binary", str(latchkey_binary))

        # Sanity: the fake VPS is reachable as root before anything heavier runs.
        vps_probe = _run_on_vps(ssh_config_path, "id -u && echo vps-ok")
        _require(vps_probe.returncode == 0, f"cannot ssh into the fake VPS as root:\n{vps_probe.stderr}")
        assert vps_probe.stdout.splitlines()[0].strip() == "0", f"VPS ssh login is not root:\n{vps_probe.stdout}"

        forward_process: subprocess.Popen[bytes] | None = None
        agent_address: str | None = None
        try:
            # Step 1: latchkey env for the new workspace (minds' create flow)
            agent_env_result = _run_mngr(
                env,
                repo,
                "latchkey",
                "create-agent-env",
                "--gateway-location",
                "VPS",
                *latchkey_flags,
            )
            assert agent_env_result.returncode == 0, f"create-agent-env failed:\n{agent_env_result.stderr}"
            agent_env_payload = json.loads(agent_env_result.stdout.strip().splitlines()[-1])
            latchkey_env: dict[str, str] = agent_env_payload["env"]
            opaque_path = agent_env_payload["opaque_permissions_path"]
            assert latchkey_env[ENV_LATCHKEY_GATEWAY] == _WORKSPACE_GATEWAY_URL
            assert "LATCHKEY_GATEWAY_SECONDARY" not in latchkey_env
            assert ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE not in latchkey_env

            # Step 2: create the remote workspace with the latchkey env
            host_name = f"lk-e2e-{uuid.uuid4().hex}"
            agent_address = f"svc@{host_name}.docker"
            host_env_args: list[str] = []
            for key, value in latchkey_env.items():
                host_env_args.extend(["--host-env", f"{key}={value}"])
            create_result = _run_mngr(
                env,
                repo,
                "create",
                agent_address,
                "--new-host",
                "--type",
                "command",
                "--no-connect",
                "--format",
                "jsonl",
                "--start-arg",
                _OUTER_HOST_START_ARG,
                *host_env_args,
                "--",
                "sleep",
                "86413",
                timeout=_CREATE_TIMEOUT_SECONDS,
            )
            assert create_result.returncode == 0, (
                f"mngr create failed:\nstdout:\n{create_result.stdout}\nstderr:\n{create_result.stderr}"
            )
            _agent_id, host_id = _parse_created_event(create_result.stdout)

            # Step 3: swing the opaque permissions handle to the canonical host path
            link_result = _run_mngr(
                env,
                repo,
                "latchkey",
                "link-permissions",
                "--host-id",
                host_id,
                "--opaque-path",
                opaque_path,
                *latchkey_flags,
            )
            assert link_result.returncode == 0, f"link-permissions failed:\n{link_result.stderr}"

            # The workspace really carries the latchkey wiring in its host env.
            env_probe = _exec_in_workspace(env, repo, agent_address, f"printenv {ENV_LATCHKEY_GATEWAY}")
            assert env_probe.returncode == 0, f"printenv probe failed:\n{env_probe.stderr}"
            # mngr exec appends a "Command succeeded on agent ..." status line
            # to stdout, so the env value is the first line only.
            assert env_probe.stdout.splitlines()[0].strip() == _WORKSPACE_GATEWAY_URL, (
                f"unexpected {ENV_LATCHKEY_GATEWAY} value:\n{env_probe.stdout}"
            )

            # The VPS as an earlier build left it: running the owner-exec daemon.
            stand_in = _run_on_vps(ssh_config_path, _install_owner_exec_stand_in_command())
            assert stand_in.returncode == 0, (
                f"could not put the owner-exec stand-in in place:\nstdout:\n{stand_in.stdout}\nstderr:\n{stand_in.stderr}"
            )
            stand_in_state = _run_on_vps(ssh_config_path, f"systemctl is-active {RETIRED_OWNER_EXEC_UNIT_NAME}")
            assert stand_in_state.stdout.strip() == "active", (
                f"the owner-exec stand-in is not running before the pass:\n{stand_in_state.stdout}"
            )

            # Step 4: run the forward supervisor (gateway + discovery + provisioning + sync)
            forward_log_path = tmp_path / "latchkey-forward.log"
            # ``--log-file`` mirrors how the production supervisor spawns the
            # forward process: it routes the structured JSONL log (the only
            # place provisioning exceptions carry their type+message) to the
            # plugin data dir, where _forward_diagnostics reads it back on
            # failure. Without it the structured log lands in the host-dir
            # default location instead.
            events_log_path = forward_events_log_path(plugin_data_dir(latchkey_directory))
            # Without the doorway's installer, so this forward provisions the machine on generation 1 and leaves
            # it there for (a) to (d). A forward that holds the installer moves the machine, which (e) checks.
            forward_process = _start_forward(
                repo, env, latchkey_flags, forward_log_path, events_log_path, is_doorway_installer_held=False
            )

            password = latchkey_env[ENV_LATCHKEY_GATEWAY_PASSWORD]

            # (a) the VPS gateway forwards desktop-owned extension routes. A
            # /permissions/self read naming no desktop is answered by the VPS
            # gateway itself, so naming every desktop is what reaches them.
            desktop_self_command = _curl_gateway_command(
                _WORKSPACE_GATEWAY_URL,
                {"X-Latchkey-Gateway-Password": password, "X-Latchkey-Device": "*"},
                "/permissions/self",
            )
            # Content-based success check ("mngr exec" does not reliably
            # propagate the remote exit status): the body of a successful
            # /permissions/self read always carries the baseline
            # ``latchkey-self`` scope rule that authorized the read itself.
            desktop_self = _poll_workspace_probe(
                env,
                repo,
                agent_address,
                desktop_self_command,
                is_success=lambda result: "latchkey-self" in result.stdout,
                timeout=_DESKTOP_GATEWAY_REACHABLE_TIMEOUT_SECONDS,
            )
            # The agent's own permissions view is the canonical host file: the
            # baseline carries the ``latchkey-self`` scope rule (the grant that
            # allowed this very /permissions/self read).
            assert "latchkey-self" in desktop_self.stdout, (
                f"remote gateway /permissions/self forwarding never succeeded from the workspace:\n"
                f"stdout:\n{desktop_self.stdout}\nstderr:\n{desktop_self.stderr}\n"
                f"{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )
            # Naming no desktop, the VPS gateway answers with the permissions
            # file it enforces. A read forwarded to the desktop would not match
            # it: the desktop's copy keeps the per-agent Studio API rule that
            # the machine's copy is stripped of.
            machine_self = _poll_enforced_policy_from_workspace(env, repo, agent_address, password, ssh_config_path)
            enforced_policy = _read_vps_permissions(ssh_config_path)
            assert _first_json_object(machine_self.stdout) == enforced_policy, (
                f"the VPS gateway never answered /permissions/self with the policy it enforces "
                f"({_VPS_PERMISSIONS_PATH}: {enforced_policy}):\n"
                f"stdout:\n{machine_self.stdout}\nstderr:\n{machine_self.stderr}\n"
                f"{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )

            # (b) native third-party routing terminates on the same VPS gateway
            vps_gateway_probe_command = (
                f"curl -sS -m 10 -o /dev/null -w '{_HTTP_STATUS_MARKER}%{{http_code}}' "
                f"-H {shlex.quote(f'X-Latchkey-Gateway-Password: {password}')} "
                f"{_WORKSPACE_GATEWAY_URL}/gateway/https://example.com/"
            )
            vps_gateway_probe = _poll_workspace_probe(
                env,
                repo,
                agent_address,
                vps_gateway_probe_command,
                is_success=lambda result: _HTTP_STATUS_PATTERN.search(result.stdout) is not None,
                timeout=_VPS_GATEWAY_REACHABLE_TIMEOUT_SECONDS,
            )
            good_password_status_match = _HTTP_STATUS_PATTERN.search(vps_gateway_probe.stdout)
            assert good_password_status_match is not None, (
                f"VPS gateway never became reachable at {_WORKSPACE_GATEWAY_URL} inside the workspace:\n"
                f"stdout:\n{vps_gateway_probe.stdout}\nstderr:\n{vps_gateway_probe.stderr}\n"
                f"{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )
            # The listener is the latchkey gateway wired with the desktop-derived
            # password: a wrong password must be answered differently.
            wrong_password_command = (
                f"curl -sS -m 10 -o /dev/null -w '{_HTTP_STATUS_MARKER}%{{http_code}}' "
                f"-H {shlex.quote('X-Latchkey-Gateway-Password: definitely-wrong-95173')} "
                f"{_WORKSPACE_GATEWAY_URL}/gateway/https://example.com/"
            )
            wrong_password_probe = _exec_in_workspace(env, repo, agent_address, wrong_password_command)
            wrong_password_status_match = _HTTP_STATUS_PATTERN.search(wrong_password_probe.stdout)
            assert wrong_password_status_match is not None, (
                f"wrong-password probe got no HTTP response:\n"
                f"stdout:\n{wrong_password_probe.stdout}\nstderr:\n{wrong_password_probe.stderr}"
            )
            assert wrong_password_status_match.group(1) != good_password_status_match.group(1), (
                "VPS gateway answered identical status codes for right and wrong gateway passwords "
                f"({good_password_status_match.group(1)}); it is not enforcing the shared password"
            )
            retired_port_probe = _exec_in_workspace(env, repo, agent_address, _closed_port_probe_command(1990))
            assert _CLOSED_PORT_STATUS in retired_port_probe.stdout, (
                "the retired secondary gateway port 1990 is still listening (or the probe did not run):\n"
                f"stdout:\n{retired_port_probe.stdout}\nstderr:\n{retired_port_probe.stderr}"
            )

            # (c) the desktop's synchronous pushes and read of the machine
            # Precondition: provisioning seeded the deny-all baseline
            # permissions and (nothing connected yet) no credential bundle.
            initial_sync_ok = poll_until(
                lambda: _run_on_vps(ssh_config_path, f"test -f {_VPS_PERMISSIONS_PATH}").returncode == 0,
                timeout=_PERMISSIONS_SEED_TIMEOUT_SECONDS,
                poll_interval=_POLL_INTERVAL_SECONDS,
            )
            assert initial_sync_ok, f"provisioning never seeded {_VPS_PERMISSIONS_PATH} on the VPS"
            # The provisioning pass is complete once the permissions file is
            # seeded (it is written after the gateway is wired), so the route it
            # took is settled: the container reached the gateway over its docker
            # bridge, and no VPS->container reverse tunnel was registered nor
            # anything tunneled onto the container's own loopback port.
            for tunnel_path in (_VPS_TUNNEL_CONF_PATH, _VPS_TUNNEL_KEY_PATH):
                assert _run_on_vps(ssh_config_path, f"test -e {tunnel_path}").returncode != 0, (
                    f"provisioning wired the reverse tunnel ({tunnel_path} exists on the VPS) for a container "
                    "that resolves its outer host"
                )
            _assert_owner_exec_port_dropped(_assert_bridge_firewall_fences_the_gateway(ssh_config_path))
            # The pass removed the daemon an earlier build left on the machine.
            for stand_in_path in _owner_exec_stand_in_paths():
                assert _run_on_vps(ssh_config_path, f"test -e {stand_in_path}").returncode != 0, (
                    f"the provisioning pass left {stand_in_path} of the owner-exec daemon on the VPS"
                )
            for unit_query in ("is-enabled", "is-active"):
                assert (
                    _run_on_vps(ssh_config_path, f"systemctl {unit_query} {RETIRED_OWNER_EXEC_UNIT_NAME}").returncode
                    != 0
                ), f"the owner-exec unit still answers systemctl {unit_query} after the provisioning pass"
            loopback_port_probe = _exec_in_workspace(
                env, repo, agent_address, _closed_port_probe_command(AGENT_SIDE_LATCHKEY_PORT)
            )
            assert _CLOSED_PORT_STATUS in loopback_port_probe.stdout, (
                f"something is serving the container's own loopback port {AGENT_SIDE_LATCHKEY_PORT} (or the probe "
                f"did not run); the workspace's gateway is reached at {_WORKSPACE_GATEWAY_URL} and nothing should "
                f"be tunneled in:\nstdout:\n{loopback_port_probe.stdout}\nstderr:\n{loopback_port_probe.stderr}"
            )
            initial_permissions = _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}")
            assert _GRANTED_SCOPE not in initial_permissions.stdout, (
                f"VPS permissions already contain {_GRANTED_SCOPE} before the grant:\n{initial_permissions.stdout}"
            )
            assert _run_on_vps(ssh_config_path, f"test -f {_VPS_CREDENTIALS_PATH}").returncode != 0, (
                "VPS credential store exists before any service was connected"
            )

            # Grant slack with the one push that carries a credential and a policy:
            # the machine is read, which is what the push is then made on, the
            # rule is written into the canonical file, the sign-in lands in the
            # host's machine store, and the two are pushed to the machine as
            # one blocking change.
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                machine.refresh(MIGRATION_CONTEXT)
            _grant_scope_in_host_permissions(latchkey_directory, host_id)
            _seed_machine_store_slack_credentials(latchkey_binary, latchkey_directory, host_id)
            granted_policy = permissions_path_for_host(
                plugin_data_dir(latchkey_directory), HostId(host_id)
            ).read_text()
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                machine.connect_service_with_permissions(_GRANTED_SERVICE, "", granted_policy)
                fetched = machine.refresh(MIGRATION_CONTEXT)

            vps_permissions = _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}").stdout
            assert _GRANTED_SCOPE in vps_permissions, (
                f"the pushed grant never reached {_VPS_PERMISSIONS_PATH} on the VPS; last content:\n"
                f"{vps_permissions}\n{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )
            assert _run_on_vps(ssh_config_path, f"test -f {_VPS_CREDENTIALS_PATH}").returncode == 0, (
                f"the pushed {_GRANTED_SERVICE} credentials never reached {_VPS_CREDENTIALS_PATH} on the VPS\n"
                f"{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )
            # And the read-back sees what the machine now holds, in one command.
            assert fetched.credentials is not None, "reading the machine back reported no credential store"
            assert fetched.permissions_json is not None and _GRANTED_SCOPE in fetched.permissions_json, (
                f"reading the machine back did not report the pushed policy: {fetched.permissions_json!r}"
            )

            # (d) a machine whose software is of a newer generation is left alone
            generation_file = DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file
            installed_version_query = f"dpkg-query -W -f '${{Version}}' {_VPS_PACKAGE_NAME}"
            assert _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{MACHINE_GENERATION}\n", (
                f"the installed package did not record generation {MACHINE_GENERATION} at {generation_file}"
            )
            installed_version = _run_on_vps(ssh_config_path, installed_version_query).stdout
            assert installed_version, f"could not read the installed {_VPS_PACKAGE_NAME} version"
            newer_generation = NEWEST_DRIVEN_MACHINE_GENERATION + 1
            assert (
                _run_on_vps(ssh_config_path, f"printf '%s\\n' {newer_generation} > {generation_file}").returncode == 0
            )
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                with pytest.raises(MachineNewerError):
                    _run_provisioning_pass(machine)
                with pytest.raises(RemoteGatewayError) as read_failure:
                    machine.refresh(MIGRATION_CONTEXT)
            assert is_caused_by_newer_machine(read_failure.value), (
                f"reading a machine of a newer generation failed for another reason: {read_failure.value}"
            )
            assert _run_on_vps(ssh_config_path, installed_version_query).stdout == installed_version, (
                "a pass replaced the package on a machine of a newer generation"
            )
            assert _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{newer_generation}\n"
            gateway_status = _run_on_vps(ssh_config_path, f"supervisorctl status {GATEWAY_PROGRAM_NAME}")
            assert "RUNNING" in gateway_status.stdout, (
                f"the gateway of a machine of a newer generation is not running:\n{gateway_status.stdout}"
            )

            # Taken back to this build's generation, the machine is provisioned as before.
            assert (
                _run_on_vps(ssh_config_path, f"printf '%s\\n' {MACHINE_GENERATION} > {generation_file}").returncode
                == 0
            )
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                _run_provisioning_pass(machine)
                refetched = machine.refresh(MIGRATION_CONTEXT)
            assert _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{MACHINE_GENERATION}\n"
            assert refetched.permissions_json is not None and _GRANTED_SCOPE in refetched.permissions_json, (
                f"the pass after the machine was taken back lost the granted policy: {refetched.permissions_json!r}"
            )

            # (e) a forward that holds the doorway's installer moves the machine to the doorway by itself, and
            # the machine is not moved back
            _stop_forward(forward_process)
            forward_process = _start_forward(
                repo, env, latchkey_flags, forward_log_path, events_log_path, is_doorway_installer_held=True
            )
            is_moved_by_the_forward = poll_until(
                lambda: (
                    _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{DOORWAY_MACHINE_GENERATION}\n"
                    and _run_on_vps(ssh_config_path, f"systemctl is-active {_VPS_DOORWAY_UNIT_NAME}").stdout.strip()
                    == "active"
                ),
                timeout=_MACHINE_MOVE_TIMEOUT_SECONDS,
                poll_interval=_POLL_INTERVAL_SECONDS,
            )
            assert is_moved_by_the_forward, (
                "a forward that holds the doorway's installer did not move the generation 1 machine to the "
                f"doorway within {_MACHINE_MOVE_TIMEOUT_SECONDS:.0f}s:\n"
                f"generation file: {_run_on_vps(ssh_config_path, f'cat {generation_file}').stdout!r}\n"
                f"{_forward_diagnostics(latchkey_directory, forward_log_path)}"
            )
            doorway_status_request = DoorwayOwnerRequest(method="GET", path=f"{DOORWAY_OWNER_PATH_PREFIX}status")
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                # The forward's pass goes on once the doorway's unit is up: it hands the doorway where its
                # listeners bind, so the doorway serves agents a little after it is installed.
                poll_until(
                    lambda: _is_doorway_serving_agents(machine.host, doorway_status_request),
                    timeout=_DOORWAY_SERVING_TIMEOUT_SECONDS,
                    poll_interval=_POLL_INTERVAL_SECONDS,
                )
                doorway_status_answer = send_doorway_owner_request(machine.host, doorway_status_request)
                held_by_doorway = machine.refresh(MIGRATION_CONTEXT)
            assert _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{DOORWAY_MACHINE_GENERATION}\n"
            doorway_unit = _run_on_vps(ssh_config_path, f"systemctl is-active {_VPS_DOORWAY_UNIT_NAME}")
            assert doorway_unit.stdout.strip() == "active", (
                f"the doorway's unit is not active on a machine moved to it:\n{doorway_unit.stdout}\n"
                + _run_on_vps(ssh_config_path, f"journalctl -u {_VPS_DOORWAY_UNIT_NAME} -n 50 --no-pager").stdout
            )
            replaced_package = _run_on_vps(
                ssh_config_path, f"dpkg-query -W -f '${{db:Status-Status}}' {_VPS_PACKAGE_NAME}"
            )
            assert replaced_package.stdout.strip() != "installed", (
                f"the {_VPS_PACKAGE_NAME} package is still installed beside the doorway's"
            )
            supervisor_unit = _run_on_vps(ssh_config_path, "systemctl is-enabled supervisor")
            assert supervisor_unit.stdout.strip() == "masked", (
                f"supervisord is not masked on a machine that runs the doorway: {supervisor_unit.stdout!r}"
            )
            # The doorway's package loaded the policy in the gateway's place.
            _assert_bridge_firewall_fences_the_gateway(ssh_config_path)
            assert doorway_status_answer.status_code == 200, f"the doorway's status answered {doorway_status_answer}"
            doorway_status = json.loads(doorway_status_answer.body)
            assert doorway_status["role"] == "machine" and doorway_status["generation"] == DOORWAY_MACHINE_GENERATION
            assert doorway_status["agent_listener"] == {"state": "SERVING", "reason": None}, (
                f"the doorway is not serving agents: {doorway_status}"
            )
            assert doorway_status["credential_store"] == "READABLE", (
                f"the doorway cannot read the store the gateway left: {doorway_status}"
            )
            # The doorway started on what the gateway was serving. It keeps the policy as the machine's own,
            # so a read is answered the policy's stamp and none of the policy.
            assert held_by_doorway.credentials is not None, "the machine's credential store did not survive the move"
            assert held_by_doorway.permissions_json is None, (
                f"the doorway answered a read with the machine's own policy: {held_by_doorway.permissions_json!r}"
            )
            policy_held_by_doorway = _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}").stdout
            assert _GRANTED_SCOPE in policy_held_by_doorway, (
                f"the machine's policy did not survive the move:\n{policy_held_by_doorway}"
            )

            # The workspace reaches the doorway where it reached the gateway, with the same password.
            doorway_self = _poll_enforced_policy_from_workspace(env, repo, agent_address, password, ssh_config_path)
            assert _first_json_object(doorway_self.stdout) == _read_vps_permissions(ssh_config_path), (
                f"the doorway never answered /permissions/self with the policy it enforces:\n"
                f"stdout:\n{doorway_self.stdout}\nstderr:\n{doorway_self.stderr}"
            )
            doorway_gateway_probe = _exec_in_workspace(env, repo, agent_address, vps_gateway_probe_command)
            doorway_wrong_password_probe = _exec_in_workspace(env, repo, agent_address, wrong_password_command)
            doorway_status_match = _HTTP_STATUS_PATTERN.search(doorway_gateway_probe.stdout)
            doorway_wrong_status_match = _HTTP_STATUS_PATTERN.search(doorway_wrong_password_probe.stdout)
            assert doorway_status_match is not None and doorway_wrong_status_match is not None, (
                f"the doorway did not answer the workspace's gateway requests:\n{doorway_gateway_probe.stdout}\n"
                f"{doorway_gateway_probe.stderr}\n{doorway_wrong_password_probe.stdout}"
            )
            assert doorway_status_match.group(1) == good_password_status_match.group(1), (
                f"the doorway answers the workspace's gateway request with {doorway_status_match.group(1)}, where "
                f"the gateway answered {good_password_status_match.group(1)}"
            )
            assert doorway_wrong_status_match.group(1) == wrong_password_status_match.group(1)
            # The owner side is not on the port agents reach.
            owner_route_from_workspace = _exec_in_workspace(
                env,
                repo,
                agent_address,
                f"curl -sS -m 10 -o /dev/null -w '{_HTTP_STATUS_MARKER}%{{http_code}}' "
                f"-H {shlex.quote(f'X-Latchkey-Gateway-Password: {password}')} "
                f"{_WORKSPACE_GATEWAY_URL}/{DOORWAY_OWNER_PATH_PREFIX}status",
            )
            owner_route_status_match = _HTTP_STATUS_PATTERN.search(owner_route_from_workspace.stdout)
            assert owner_route_status_match is not None and owner_route_status_match.group(1) != "200", (
                f"the doorway serves its owner side to the workspace:\n{owner_route_from_workspace.stdout}"
            )

            # The doorway keeps the machine's policy as the machine's own, so no desktop pushes one: the push is
            # refused where it is made, and the machine holds what it held.
            policy_before_refused_push = _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}").stdout
            _grant_scope_in_host_permissions(latchkey_directory, host_id, permission=_PERMISSION_OF_REFUSED_PUSH)
            policy_of_refused_push = permissions_path_for_host(
                plugin_data_dir(latchkey_directory), HostId(host_id)
            ).read_text()
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                with pytest.raises(MachineOperationOwnedError):
                    machine.set_permissions(policy_of_refused_push)
            assert _run_on_vps(ssh_config_path, f"cat {_VPS_PERMISSIONS_PATH}").stdout == policy_before_refused_push, (
                f"a policy pushed to a machine that keeps its own changed {_VPS_PERMISSIONS_PATH}"
            )

            # The doorway wrote the policy in a format the old package does not read, so the machine is not
            # taken back: the move is refused, and the doorway keeps running.
            with _machine_of(env, latchkey_directory, latchkey_binary, host_id) as machine:
                with pytest.raises(RemoteGatewayError, match="has rewritten the policy"):
                    _move_machine(machine, MACHINE_GENERATION, doorway_package)
            assert _run_on_vps(ssh_config_path, f"cat {generation_file}").stdout == f"{DOORWAY_MACHINE_GENERATION}\n"
            assert (
                _run_on_vps(ssh_config_path, f"systemctl is-active {_VPS_DOORWAY_UNIT_NAME}").stdout.strip()
                == "active"
            ), "the doorway is not running on a machine whose move back was refused"
            kept_package = _run_on_vps(
                ssh_config_path, f"dpkg-query -W -f '${{db:Status-Status}}' {_VPS_DOORWAY_PACKAGE_NAME}"
            )
            assert kept_package.stdout.strip() == "installed", (
                "the doorway's package is gone from a machine whose move back was refused"
            )
        finally:
            # Best-effort teardown, most-dependent first: workspace, forward
            # supervisor (SIGTERM -> coupled gateway shutdown), VPS-side state,
            # then any leaked containers for this test's prefix.
            if agent_address is not None:
                _run_mngr(env, repo, "destroy", agent_address, "--force", timeout=_QUICK_MNGR_TIMEOUT_SECONDS)
            if forward_process is not None:
                _stop_forward(forward_process)
            # Purging the package stops and unregisters its supervisord
            # programs, unloads its nftables table and drops the connected
            # desktops' records and the logs; the latchkey directory (the
            # machine's own data) is the test's to remove.
            # The doorway's package first, in case the test stopped while the
            # machine ran it: purging it gives supervisord back.
            _run_on_vps(
                ssh_config_path,
                f"dpkg --purge {_VPS_DOORWAY_PACKAGE_NAME} {_VPS_PACKAGE_NAME} >/dev/null 2>&1; "
                f"rm -rf {_VPS_LATCHKEY_DIR} /run/mngr-latchkey",
            )
            # The doorway's purge removes what its installer wrote for apt and what its updater keeps; this is for a purge that failed.
            _run_on_vps(ssh_config_path, f"rm -rf {' '.join(_VPS_DOORWAY_INSTALLER_LEFTOVERS)}")
            # Only there still when the test failed before the pass removed it.
            _run_on_vps(ssh_config_path, _remove_owner_exec_stand_in_command())
            # No package removes the generation file, so the test does.
            _run_on_vps(ssh_config_path, f"rm -rf {DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file.parent}")
            _cleanup_test_containers()


def _cleanup_test_containers() -> None:
    """Force-remove any Docker containers/volumes left behind under this test's MNGR_PREFIX.

    The 'remote' daemon is really the local one, so the plain docker CLI (no
    DOCKER_HOST) sees everything the test created. Failures are tolerated:
    ``mngr destroy`` is the primary cleanup; this is the safety net.
    """
    prefix = os.environ.get("MNGR_PREFIX")
    if not prefix:
        return
    for list_args, remove_args in (
        (["docker", "ps", "-aq", "--filter", f"name={prefix}"], ["docker", "rm", "-f"]),
        (["docker", "volume", "ls", "-q", "--filter", f"name={prefix}"], ["docker", "volume", "rm", "-f"]),
    ):
        try:
            listing = subprocess.run(list_args, capture_output=True, text=True, timeout=60)
            names = [line for line in listing.stdout.split() if line]
            if listing.returncode == 0 and names:
                subprocess.run([*remove_args, *names], capture_output=True, text=True, timeout=120)
        except (subprocess.TimeoutExpired, OSError):
            continue
