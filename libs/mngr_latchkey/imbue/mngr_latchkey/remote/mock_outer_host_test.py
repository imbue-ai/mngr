"""A fake VPS, and a fake latchkey CLI, for exercising the remote modules.

``FakeVps`` is an outer host backed by a directory tree standing in for the
machine: its ``$HOME/.latchkey``, its RAM-backed runtime directory, and the
package's files unpacked where the package would put them. Commands the code
under test sends it run under a real ``sh`` with that tree as the machine, so
what a test exercises is the package's own scripts -- ``mngr-latchkey
read-state`` and ``apply-state`` as built -- rather than a re-enactment of
them. What the scripts shell out to that a test cannot run for real is faked
on PATH: ``latchkey`` (a tiny store-backed CLI, below), ``docker`` (finds the
one container, reports the mappings it was created with, and runs an exec in a
fake container home), ``ssh-keygen``
(mints a stand-in keypair), ``supervisorctl`` (records what it was asked),
``curl`` (records what the gateway was asked and answers with a canned status,
and downloads only what a test serves) and the one ``stat`` probe that says
whether the runtime directory is RAM-backed.
The install itself (apt, dpkg) is faked too: the bootstrap command unpacks
whatever ``.deb`` was last uploaded. The file recording the generation of the
machine's software lives under the machine's root like everything else: a
command that names it at its real path reads the fake machine's. The package's ``postinst`` is not part of
that, but ``run_postinst`` runs it for real on the fake machine, where
``node``, ``npm``, ``systemctl``, ``sshd`` and ``uname`` are faked for it as on
a machine that already has Node.js and the pinned latchkey CLI.

The fake latchkey binary reads and writes a plaintext JSON stand-in for
``credentials.json.enc`` recording which accounts a store holds and which key
it was written with, and refuses to open a store under any other key. That is
enough for a credential exchange to be exercised end to end -- what is pulled
really is read back, what is pushed really is what the machine ends up holding
-- without a real latchkey or a real VPS.

``ScriptedOuter`` is the other kind of stand-in: an outer host that runs
nothing and answers by command substring, for code that drives a machine
through many commands and only needs to see which ran, in what order, with
what uploads.
"""

import base64
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from typing import cast

import paramiko
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.command_logging import is_command_logging_suppressed
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.devices import DEVICES_DIR_NAME
from imbue.mngr_latchkey.filed_permission_requests import FILED_REQUESTS_DIR_NAME
from imbue.mngr_latchkey.filed_permission_requests import FILED_REQUESTS_SCHEMA_VERSION
from imbue.mngr_latchkey.filed_permission_requests import FILED_REQUEST_FILE_SUFFIX
from imbue.mngr_latchkey.remote._machine import ANSWER_PREFIX
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.remote._machine import MACHINE_GATEWAY_PASSWORD_FILENAME
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import NEWEST_DRIVEN_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import OUTCOME_DONE_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import REMOTE_COMMAND_NAME
from imbue.mngr_latchkey.remote._machine import REMOTE_LATCHKEY_DIR_NAME
from imbue.mngr_latchkey.remote._machine import _ANNOUNCE_DEVICE_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import _ANSWER_CONTAINER_EXTRA_HOSTS
from imbue.mngr_latchkey.remote._machine import _ANSWER_ENCRYPTION_KEY
from imbue.mngr_latchkey.remote._machine import _ANSWER_FILED_PERMISSION_REQUESTS
from imbue.mngr_latchkey.remote._machine import _ANSWER_HAS_CONTAINER_TUNNEL_KEY
from imbue.mngr_latchkey.remote._machine import _ANSWER_HAS_CREDENTIAL_STORE
from imbue.mngr_latchkey.remote._machine import _ANSWER_HOME
from imbue.mngr_latchkey.remote._machine import _ANSWER_LISTEN_PASSWORD
from imbue.mngr_latchkey.remote._machine import _ANSWER_OPERATIONS
from imbue.mngr_latchkey.remote._machine import _ANSWER_PACKAGE_VERSION
from imbue.mngr_latchkey.remote._machine import _ANSWER_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.remote._machine import _APPLY_STATE_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import _FORGET_REQUEST_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import _LIST_REQUESTS_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import _READ_STATE_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import machine_generation_check
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import write_machine_credentials
from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.package import CONTAINER_TUNNEL_KEY_FILENAME
from imbue.mngr_latchkey.remote.package import CURL_ROUTER_BIN
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_VERSION
from imbue.mngr_latchkey.remote.package import CURL_VERSION_STAMP_FILENAME
from imbue.mngr_latchkey.remote.package import DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.package import GATEWAY_CONF_FILENAME
from imbue.mngr_latchkey.remote.package import LATCHKEY_VERSION
from imbue.mngr_latchkey.remote.package import RemotePackageLayout
from imbue.mngr_latchkey.remote.package import TUNNEL_CONF_FILENAME
from imbue.mngr_latchkey.remote.package import build_remote_package
from imbue.mngr_latchkey.remote.package import remote_package_context
from imbue.mngr_latchkey.service_plugins import PLUGINS_DIR_NAME
from imbue.mngr_latchkey.store import DESKTOP_EGRESS_RULES_FILENAME
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import PERMISSIONS_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.store import dump_permissions_text
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.testing import extract_deb_data
from imbue.mngr_latchkey.testing import read_deb_control_field
from imbue.mngr_latchkey.testing import read_deb_tar

# Stand-in for the key a machine keeps its own credential store under.
MACHINE_KEY = "machine-key-5518"

# The docker bridge address a fake machine resolves by default: where its
# latchkey gateway binds.
DEFAULT_DOCKER_BRIDGE_ADDRESS = "172.17.0.1"

# The ``--add-host`` mapping the VPS provider creates every container with, as
# ``docker inspect`` reports it.
OUTER_HOST_EXTRA_HOST = "host.docker.internal:host-gateway"

# The Debian architecture a fake machine names by default.
DEFAULT_DEBIAN_ARCHITECTURE = "amd64"

# The filesystem type the fake runtime directory reports unless a test says otherwise.
_RAM_BACKED_FSTYPE = "tmpfs"
_SHELL_TIMEOUT_SECONDS = 60.0
_FAKE_BIN_DIR_NAME = "fakebin"

# What the fake ``uname -m`` reports, and the curl-shims build that selects.
_FAKE_MACHINE_ARCH = "x86_64"
_FAKE_MACHINE_CURL_SHIMS_TRIPLE = "x86_64-unknown-linux-musl"
# Where the fake ``curl`` finds what a test serves, each file named after its URL.
_SERVED_DOWNLOADS_DIR_NAME = "curl-served"


class RecordedCommand(MutableModel):
    """One recorded ``execute_idempotent_command`` invocation."""

    command: str = Field(description="The command string passed to the outer host")
    timeout_seconds: float | None = Field(default=None, description="Timeout passed in (if any)")
    is_kept_out_of_logs: bool = Field(
        default=False, description="Whether the command was issued inside a commands_kept_out_of_logs scope"
    )


class WrittenFile(MutableModel):
    """One recorded ``write_file`` / ``write_text_file`` invocation."""

    path: str = Field(description="Destination path on the VPS")
    content: bytes = Field(description="Bytes written")
    mode: str | None = Field(default=None, description="chmod mode requested (if any)")
    is_atomic: bool = Field(default=True, description="Whether the write was requested atomically (tmp + rename)")


def machine_command_lines(command: str) -> list[str]:
    """The line of a machine command that runs the package's command, then its document's lines; empty for any other command.

    A machine command names the package's command in the branch a generation 1
    machine takes, and carries its document after the line that closes the
    two branches: the entries, then the line that ends the document. What
    precedes the branches is the generation check every machine command
    carries.
    """
    lines = command.splitlines()
    command_line_idx = next(
        (idx for idx, line in enumerate(lines) if line.strip().startswith(f"{REMOTE_COMMAND_NAME} ")), None
    )
    if command_line_idx is None:
        return []
    document_start_idx = next(
        idx for idx, line in enumerate(lines) if idx > command_line_idx and line.startswith("fi <<")
    )
    return [lines[command_line_idx].strip(), *lines[document_start_idx + 1 :]]


def machine_command_document(lines: Sequence[str]) -> dict[str, bytes]:
    """The document of a machine command, entry by entry and decoded, from its :func:`machine_command_lines`."""
    return {name: base64.b64decode(value) for name, value in (line.split(" ", 1) for line in lines[1:-1])}


def documents_sent(
    commands: Sequence[str],
    # The one command whose documents are wanted, or ``None`` for those of every machine command.
    subcommand: str | None = None,
) -> list[dict[str, bytes]]:
    """The documents the machine commands among ``commands`` carried, entry by entry and decoded."""
    documents: list[dict[str, bytes]] = []
    for command in commands:
        lines = machine_command_lines(command)
        if lines and (subcommand is None or lines[0] == f"{REMOTE_COMMAND_NAME} {subcommand}"):
            documents.append(machine_command_document(lines))
    return documents


def operations_answer_line(operations: Sequence[str]) -> str:
    """The line a doorway's answer to a read names the owner operations it serves in."""
    encoded_names = base64.b64encode(json.dumps(list(operations)).encode("utf-8")).decode("ascii")
    return f"{ANSWER_PREFIX}{_ANSWER_OPERATIONS}={encoded_names}"


def rooted_layout(root: Path) -> RemotePackageLayout:
    """The default layout with every directory moved under ``root``: the machine as a directory tree."""
    return RemotePackageLayout.model_validate(
        {name: root / path.relative_to("/") for name, path in DEFAULT_REMOTE_PACKAGE_LAYOUT.model_dump().items()}
    )


class FakeVps(MutableModel):
    """An outer host whose machine is a directory tree, running the package's scripts for real.

    Implements only the subset of ``OuterHostInterface`` that the code under
    test touches (``execute_idempotent_command``, the file writes, ``get_name``).
    """

    root: Path = Field(description="The directory standing in for the machine's filesystem root.")
    name: str = Field(default="vps-test", description="Display name returned by get_name")
    container_name: str = Field(
        default="mngr-ws", description="Name of the one container docker finds on the machine."
    )
    container_extra_hosts: tuple[str, ...] = Field(
        default=(OUTER_HOST_EXTRA_HOST,),
        description=(
            "The ``--add-host`` mappings the container was created with, as ``docker inspect`` reports them; "
            "empty for a container created before the outer-host mapping existed."
        ),
    )
    docker_bridge_address: str = Field(
        default=DEFAULT_DOCKER_BRIDGE_ADDRESS,
        description="What the docker-bridge probe resolves to; empty for a machine with no docker bridge.",
    )
    is_local: bool = Field(default=False, description="Whether this outer host is the local machine")
    is_install_failing: bool = Field(default=False, description="Whether the package install is to fail.")
    install_stderr: str = Field(default="", description="What a package install that succeeds prints on stderr.")
    recorded: list[RecordedCommand] = Field(default_factory=list, description="Each command recorded in order")
    written: list[WrittenFile] = Field(default_factory=list, description="Each file write recorded in order")
    installed_versions: list[str] = Field(
        default_factory=list, description="The version of every package the bootstrap installed, in order."
    )
    named_operations: tuple[str, ...] = Field(
        default=(),
        description=(
            "The owner operations a read of the machine names, as a doorway's answer does; empty for a machine "
            "that names none, which is what the package's own read answers."
        ),
    )

    @property
    def layout(self) -> RemotePackageLayout:
        return rooted_layout(self.root)

    @property
    def home(self) -> Path:
        return self.root / "root"

    @property
    def latchkey_dir(self) -> Path:
        return self.home / REMOTE_LATCHKEY_DIR_NAME

    @property
    def runtime_dir(self) -> Path:
        return self.layout.runtime_dir

    @property
    def plugins_dir(self) -> Path:
        return self.latchkey_dir / PLUGINS_DIR_NAME

    def get_name(self) -> str:
        return self.name

    # The machine, as a test sets it up.

    def setup(self) -> None:
        """Lay out the machine and install the package on it, the way a provisioned VPS would look."""
        self.home.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.parent.mkdir(parents=True, exist_ok=True)
        (self.root / "fstype").write_text(_RAM_BACKED_FSTYPE)
        self._write_fake_binaries()
        self.install_package()

    def install_package(self) -> None:
        """Unpack a build of the package for this machine's layout, as dpkg would."""
        artifact = build_remote_package(remote_package_context(self.layout))
        extract_deb_data(artifact.content, self.root)

    def hold(self, accounts_by_service: Mapping[str, Sequence[str]], key: str = MACHINE_KEY) -> None:
        """Give the machine a credential store holding ``accounts_by_service`` under ``key`` (none when empty)."""
        if not accounts_by_service:
            return
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / CREDENTIALS_STORE_FILENAME).write_bytes(store_document(accounts_by_service, key))
        (self.latchkey_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).write_text("2")

    def hold_permissions(self, permissions_json: str) -> None:
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / PERMISSIONS_CONFIG_FILENAME).write_text(permissions_json)

    def hold_desktop_egress_rules(self, desktop_egress_rules_json: str) -> None:
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / DESKTOP_EGRESS_RULES_FILENAME).write_text(desktop_egress_rules_json)

    def hold_config(self, config_json: str) -> None:
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / CONFIG_FILENAME).write_text(config_json)

    def hold_permissions_format_version(self, version: int) -> None:
        """Stamp the machine's policy and rules as written in format ``version``, as a desktop's push leaves them."""
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / PERMISSIONS_FORMAT_VERSION_FILENAME).write_text(str(version))

    def run_under(self, secret_filename: str, value: str) -> None:
        """Put one of the machine's own secrets in its latchkey directory, as a provisioned machine holds it."""
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / secret_filename).write_text(value)

    def run_under_key(self, key: str) -> None:
        self.run_under(MACHINE_ENCRYPTION_KEY_FILENAME, key)

    def hold_generation(self, content: str) -> None:
        """Leave the machine's generation file holding ``content``, as the package installed on it last wrote it."""
        self.layout.generation_file.parent.mkdir(parents=True, exist_ok=True)
        self.layout.generation_file.write_text(content)

    def recorded_generation(self) -> str | None:
        """What the machine's generation file holds, or ``None`` when it has none."""
        return self.layout.generation_file.read_text() if self.layout.generation_file.is_file() else None

    def lose_key(self) -> None:
        """Leave the machine without its own key, as one whose latchkey directory lost it."""
        (self.latchkey_dir / MACHINE_ENCRYPTION_KEY_FILENAME).unlink(missing_ok=True)

    def hold_in_ram(self, filename: str, value: str) -> None:
        """Put a file in the machine's RAM-backed directory, as a build that kept the machine's secrets there left it."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        (self.runtime_dir / filename).write_text(value)

    def set_runtime_dir_filesystem_type(self, filesystem_type: str) -> None:
        (self.root / "fstype").write_text(filesystem_type)

    def fail_supervisorctl_for(self, program_name: str) -> None:
        """Make every supervisorctl call naming ``program_name`` fail, as when the program does not come up."""
        (self.root / "supervisorctl.fail").write_text(program_name)

    def run_gateway_at(self, listen_host: str, listen_password: str) -> None:
        """Give the machine a running gateway: the address apply-state wrote for it and the password it holds callers to."""
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / GATEWAY_CONF_FILENAME).write_text(f"LK_GATEWAY_LISTEN_HOST='{listen_host}'\n")
        self.run_under(MACHINE_GATEWAY_PASSWORD_FILENAME, listen_password)

    def hold_filed_request(self, request_id: str, record_json: str) -> Path:
        """Leave the machine keeping a permission request its gateway forwarded, as its extension records one."""
        directory = self.latchkey_dir / FILED_REQUESTS_DIR_NAME / FILED_REQUESTS_SCHEMA_VERSION
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{request_id}{FILED_REQUEST_FILE_SUFFIX}"
        path.write_text(record_json)
        return path

    def answer_curl_with(self, status: str) -> None:
        """Make every curl call print ``status`` as the HTTP status of its answer."""
        (self.root / "curl.status").write_text(status)

    def serve_download(self, url: str, content: bytes) -> None:
        """Make curl download ``content`` from ``url``; a URL nothing is served at is answered as a 404."""
        served_dir = self.root / _SERVED_DOWNLOADS_DIR_NAME
        served_dir.mkdir(exist_ok=True)
        (served_dir / re.sub(r"[^A-Za-z0-9._-]", "_", url)).write_bytes(content)

    def hold_downloads_until_in_flight(self, count: int) -> None:
        """Make every curl download wait until ``count`` of them are running at once, and fail if they never are."""
        (self.root / "curl.concurrent-downloads").write_text(str(count))

    def hold_curl_shims(self) -> None:
        """Give the machine the pinned curl shims, as one an earlier install set up has them."""
        curl_install_dir = self.layout.curl_install_dir
        curl_install_dir.mkdir(parents=True, exist_ok=True)
        router = curl_install_dir / CURL_ROUTER_BIN
        router.write_text("#!/bin/sh\n")
        router.chmod(0o755)
        (curl_install_dir / CURL_VERSION_STAMP_FILENAME).write_text(
            f"{CURL_SHIMS_VERSION} {_FAKE_MACHINE_CURL_SHIMS_TRIPLE}\n"
        )

    def run_postinst(self) -> CommandResult:
        """Run the ``postinst`` of a build of the package for this machine's layout, as dpkg does after unpacking it."""
        artifact = build_remote_package(remote_package_context(self.layout))
        with read_deb_tar(artifact.content, "control.tar.gz") as tar:
            postinst_file = tar.extractfile("./postinst")
            assert postinst_file is not None
            postinst = self.root / "postinst"
            postinst.write_bytes(postinst_file.read())
        return self._run_shell(f"sh '{postinst}' configure")

    # The machine, as a test reads it back.

    def secret(self, filename: str) -> str | None:
        path = self.latchkey_dir / filename
        return path.read_text().strip() if path.is_file() else None

    def secret_mode(self, filename: str) -> int:
        return stat.S_IMODE((self.latchkey_dir / filename).stat().st_mode)

    def device_records(self) -> dict[str, str]:
        """The records of the desktops announced to the machine, by file name."""
        devices_dir = self.runtime_dir / DEVICES_DIR_NAME
        return {path.name: path.read_text() for path in sorted(devices_dir.iterdir())} if devices_dir.is_dir() else {}

    def device_record_path(self, filename: str) -> Path:
        return self.runtime_dir / DEVICES_DIR_NAME / filename

    def machine_accounts(self) -> dict[str, list[str]]:
        path = self.latchkey_dir / CREDENTIALS_STORE_FILENAME
        return store_accounts(path.read_bytes()) if path.is_file() else {}

    def machine_permissions(self) -> str | None:
        path = self.latchkey_dir / PERMISSIONS_CONFIG_FILENAME
        return path.read_text() if path.is_file() else None

    def machine_desktop_egress_rules(self) -> str | None:
        path = self.latchkey_dir / DESKTOP_EGRESS_RULES_FILENAME
        return path.read_text() if path.is_file() else None

    def machine_config(self) -> str | None:
        path = self.latchkey_dir / CONFIG_FILENAME
        return path.read_text() if path.is_file() else None

    def machine_permissions_format_version(self) -> int | None:
        path = self.latchkey_dir / PERMISSIONS_FORMAT_VERSION_FILENAME
        return int(path.read_text().strip()) if path.is_file() else None

    def tunnel_conf(self) -> str | None:
        path = self.latchkey_dir / TUNNEL_CONF_FILENAME
        return path.read_text() if path.is_file() else None

    def gateway_conf(self) -> str | None:
        path = self.latchkey_dir / GATEWAY_CONF_FILENAME
        return path.read_text() if path.is_file() else None

    def tunnel_key(self) -> str | None:
        path = self.latchkey_dir / CONTAINER_TUNNEL_KEY_FILENAME
        return path.read_text() if path.is_file() else None

    def name_operations(self, operations: Sequence[str]) -> None:
        """Make every later read of the machine name ``operations``, as one whose doorway serves them does."""
        self.named_operations = tuple(operations)

    def predate_outer_host_mapping(self) -> None:
        """Make the container one created before containers carried the outer-host mapping."""
        self.container_extra_hosts = ()

    def mint_tunnel_key(self) -> None:
        """Leave the keypair an earlier build's tunnel authenticated with, as a machine it tunneled into holds."""
        self.latchkey_dir.mkdir(parents=True, exist_ok=True)
        (self.latchkey_dir / CONTAINER_TUNNEL_KEY_FILENAME).write_text("FAKE PRIVATE KEY earlier\n")
        (self.latchkey_dir / f"{CONTAINER_TUNNEL_KEY_FILENAME}.pub").write_text("ssh-ed25519 FAKEearlier fake@vps\n")

    def latchkey_dir_entries(self) -> list[str]:
        return sorted(path.name for path in self.latchkey_dir.iterdir()) if self.latchkey_dir.is_dir() else []

    def runtime_dir_entries(self) -> list[str]:
        """What the machine holds in RAM other than the directory of the connected desktops' records."""
        return (
            sorted(path.name for path in self.runtime_dir.iterdir() if path.name != DEVICES_DIR_NAME)
            if self.runtime_dir.is_dir()
            else []
        )

    def supervisorctl_calls(self) -> list[str]:
        path = self.root / "supervisorctl.log"
        return path.read_text().splitlines() if path.is_file() else []

    def latchkey_calls(self) -> list[str]:
        path = self.root / "latchkey.log"
        return path.read_text().splitlines() if path.is_file() else []

    def plugins_loaded_by(self, invocation_prefix: str) -> list[list[str]]:
        """The plugins each latchkey invocation starting with ``invocation_prefix`` found where it ran, in order."""
        path = self.root / "latchkey-plugins.log"
        plugins_by_invocation = path.read_text().splitlines() if path.is_file() else []
        return [
            plugins.split()
            for invocation, plugins in zip(self.latchkey_calls(), plugins_by_invocation, strict=True)
            if invocation.startswith(invocation_prefix)
        ]

    def docker_calls(self) -> list[str]:
        path = self.root / "docker.log"
        return path.read_text().splitlines() if path.is_file() else []

    def curl_calls(self) -> list[str]:
        path = self.root / "curl.log"
        return path.read_text().splitlines() if path.is_file() else []

    def filed_requests(self) -> dict[str, str]:
        """The permission requests the machine keeps, by file name."""
        directory = self.latchkey_dir / FILED_REQUESTS_DIR_NAME / FILED_REQUESTS_SCHEMA_VERSION
        return {path.name: path.read_text() for path in sorted(directory.iterdir())} if directory.is_dir() else {}

    def container_authorized_keys(self, container: str, user: str) -> str:
        path = self.root / "containers" / container / user / ".ssh" / "authorized_keys"
        return path.read_text() if path.is_file() else ""

    def recorded_commands(self) -> list[str]:
        return [entry.command for entry in self.recorded]

    def has_received(self, secret: str) -> bool:
        """Whether ``secret`` reached the machine: in a command, in a document entry (decoded), or in a file."""
        encoded_secret = secret.encode("utf-8")
        return (
            any(secret in command for command in self.recorded_commands())
            or any(
                encoded_secret in value
                for document in documents_sent(self.recorded_commands())
                for value in document.values()
            )
            or any(encoded_secret in entry.content for entry in self.written)
        )

    # OuterHostInterface.

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.recorded.append(
            RecordedCommand(
                command=command, timeout_seconds=timeout_seconds, is_kept_out_of_logs=is_command_logging_suppressed()
            )
        )
        # The docker-bridge probe is answered rather than run, behind the
        # generation check it carries; the package bootstrap (apt, dpkg) is
        # acted out by unpacking the uploaded package; everything else runs on
        # the fake machine, whose generation file is the one under its root.
        if "addr show docker0" in command:
            return self._run_shell(
                "\n".join(
                    (
                        machine_generation_check(self.layout.generation_file, None),
                        "printf 'MNGR_LATCHKEY_GENERATION=%s\\n' \"$_lk_generation\"",
                        f"printf 'MNGR_LATCHKEY_ARCHITECTURE=%s\\n' '{DEFAULT_DEBIAN_ARCHITECTURE}'",
                        f"printf '%s\\n' '{self.docker_bridge_address}'",
                    )
                )
            )
        if "dpkg -i" in command:
            return self._install_uploaded_package()
        result = self._run_shell(command.replace(str(MACHINE_GENERATION_FILE), str(self.layout.generation_file)))
        return self._naming_operations(command, result)

    def _naming_operations(self, command: str, result: CommandResult) -> CommandResult:
        """``result`` with the line that names the machine's operations, when it is a read of a machine given some."""
        first_line = next(iter(machine_command_lines(command)), "")
        is_read = first_line == f"{REMOTE_COMMAND_NAME} {_READ_STATE_SUBCOMMAND}"
        if not (self.named_operations and is_read and result.success):
            return result
        return CommandResult(
            stdout=f"{operations_answer_line(self.named_operations)}\n{result.stdout}",
            stderr=result.stderr,
            success=result.success,
            exit_code=result.exit_code,
        )

    def write_file(
        self,
        path: Path,
        content: bytes,
        mode: str | None = None,
        is_atomic: bool = True,
        is_durable: bool = False,
    ) -> None:
        self.written.append(WrittenFile(path=str(path), content=content, mode=mode, is_atomic=is_atomic))
        local_path = self._local_path(path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(content)
        if mode is not None:
            local_path.chmod(int(mode, 8))

    def write_text_file(
        self,
        path: Path,
        content: str,
        encoding: str = "utf-8",
        mode: str | None = None,
        is_atomic: bool = True,
    ) -> None:
        self.write_file(path, content.encode(encoding), mode=mode, is_atomic=is_atomic)

    def _local_path(self, path: Path) -> Path:
        """Where a path on the machine lives here: a layout path is already under the root, any other is rooted."""
        return path if path.is_relative_to(self.root) else self.root / path.relative_to("/")

    def _run_shell(self, command: str) -> CommandResult:
        (self.root / "docker-container-name").write_text(self.container_name)
        # ``docker inspect`` renders a container created with no mapping as ``null``.
        (self.root / "docker-container-extra-hosts").write_text(
            json.dumps(list(self.container_extra_hosts)) if self.container_extra_hosts else "null"
        )
        completed = subprocess.run(
            ["sh", "-c", command],
            env=self._shell_environment(),
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=_SHELL_TIMEOUT_SECONDS,
        )
        return CommandResult(
            stdout=completed.stdout,
            stderr=completed.stderr,
            success=completed.returncode == 0,
            exit_code=completed.returncode,
        )

    def _shell_environment(self) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join(
                (str(self.layout.bin_dir), str(self.root / _FAKE_BIN_DIR_NAME), os.environ["PATH"])
            ),
            "HOME": str(self.home),
            "FAKE_VPS_ROOT": str(self.root),
        }

    def _install_uploaded_package(self) -> CommandResult:
        if self.is_install_failing:
            return CommandResult(stdout="", stderr="E: Unable to locate package nodejs", success=False)
        uploads = [entry for entry in self.written if entry.path.endswith(".deb")]
        assert uploads, "the bootstrap ran before any package was uploaded"
        content = uploads[-1].content
        extract_deb_data(content, self.root)
        version = read_deb_control_field(content, "Version")
        self.installed_versions.append(version)
        return CommandResult(
            stdout=f"Unpacking mngr-latchkey ({version}) ...\n", stderr=self.install_stderr, success=True
        )

    def _write_fake_binaries(self) -> None:
        bin_dir = self.root / _FAKE_BIN_DIR_NAME
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "latchkey").symlink_to(fake_latchkey_binary(bin_dir))
        real_stat = shutil.which("stat")
        assert real_stat is not None
        for name, source in (
            ("docker", _FAKE_DOCKER_SOURCE),
            ("ssh-keygen", _FAKE_SSH_KEYGEN_SOURCE),
            ("supervisorctl", _FAKE_SUPERVISORCTL_SOURCE),
            ("curl", _FAKE_CURL_SOURCE.replace("SERVED_DOWNLOADS_DIR_NAME", _SERVED_DOWNLOADS_DIR_NAME)),
            ("stat", _FAKE_STAT_SOURCE.replace("REAL_STAT", real_stat)),
            ("node", _FAKE_NODE_SOURCE.replace("LATCHKEY_VERSION", LATCHKEY_VERSION)),
            ("npm", _FAKE_NPM_SOURCE),
            ("systemctl", _FAKE_SYSTEMCTL_SOURCE),
            ("sshd", _FAKE_SSHD_SOURCE),
            ("uname", _FAKE_UNAME_SOURCE.replace("MACHINE_ARCH", _FAKE_MACHINE_ARCH)),
        ):
            script = bin_dir / name
            script.write_text(source)
            script.chmod(0o755)
        # The machine is Debian, whose coreutils the package's scripts digest with; a host whose userland has no
        # ``sha256sum`` (macOS) gets one for the fake machine.
        if shutil.which("sha256sum") is None:
            script = bin_dir / "sha256sum"
            script.write_text(_FAKE_SHA256SUM_SOURCE)
            script.chmod(0o755)


def fake_vps(
    tmp_path: Path,
    accounts_by_service: Mapping[str, Sequence[str]] | None = None,
    machine_permissions: str | None = None,
    container_name: str = "mngr-ws",
    is_local: bool = False,
) -> OuterHostInterface:
    """A fake VPS with the package installed, holding a credential store (and optionally a policy) of its own.

    A machine given a store holds the key it is written under beside it, and
    ``lose_key`` takes that away; one given none holds no key either, like a
    machine nothing has provisioned yet. ``cast`` is used because the fake is
    structurally-but-not-nominally an OuterHostInterface (the interface has many
    other abstract methods that the code under test never calls).
    """
    vps = FakeVps(root=tmp_path / "vps", container_name=container_name, is_local=is_local)
    vps.setup()
    if accounts_by_service:
        vps.hold(accounts_by_service)
        vps.run_under_key(MACHINE_KEY)
    if machine_permissions is not None:
        vps.hold_permissions(machine_permissions)
    return cast(OuterHostInterface, vps)


def as_vps(outer: OuterHostInterface) -> FakeVps:
    return cast(FakeVps, outer)


class AnsweringVps(FakeVps):
    """A fake machine that answers every command with a canned result instead of running it."""

    canned: CommandResult = Field(description="What every command is answered with.")

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.recorded.append(
            RecordedCommand(
                command=command, timeout_seconds=timeout_seconds, is_kept_out_of_logs=is_command_logging_suppressed()
            )
        )
        return self.canned


def answering_vps(tmp_path: Path, stdout: str, success: bool = True, stderr: str = "") -> OuterHostInterface:
    """A machine, as the code under test takes one, that answers every command with the one result given."""
    return cast(
        OuterHostInterface,
        AnsweringVps(root=tmp_path / "vps", canned=CommandResult(stdout=stdout, stderr=stderr, success=success)),
    )


def doorway_owner_answer_stdout(status_code: int, content_type: str, body: bytes) -> str:
    """What the command that carries a request to a machine's doorway prints for a doorway that answered.

    An empty ``content_type`` is an answer that named none.
    """
    return "\n".join(
        (
            f"{ANSWER_PREFIX}STATUS={status_code}",
            f"{ANSWER_PREFIX}CONTENT_TYPE={base64.b64encode(content_type.encode()).decode()}",
            f"{ANSWER_PREFIX}BODY={base64.b64encode(body).decode()}",
            f"{OUTCOME_DONE_MARKER}\n",
        )
    )


class UnreachableVps(FakeVps):
    """A fake machine no command reaches: running one raises ``error``, the way a connection that fails does."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    error: Exception = Field(description="What running any command raises.")

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        raise self.error


# The command that marks a machine as of a generation
# (:func:`~imbue.mngr_latchkey.remote._machine.machine_generation_write_command`),
# by the one thing in it that names the generation.
_GENERATION_MARK_PATTERN = re.compile(r"printf '%s\\n' (\d+) > \S+generation\.tmp")

# What every command that starts with the generation check names
# (:func:`~imbue.mngr_latchkey.remote._machine.machine_generation_check`).
_GENERATION_CHECK_VARIABLE = "_lk_generation"


class ScriptedOuter(MutableModel):
    """An outer host that runs nothing: it answers by command substring and logs commands and writes in order.

    A ``read-state`` is answered as a machine holding nothing whose home is
    ``home`` (saying how its container was created only when
    ``container_extra_hosts`` is set, and naming ``named_operations``), an ``apply-state`` as applied, the
    command that marks the machine's generation by being of that generation
    from then on, and any other command with an empty success -- unless
    ``result_by_substring`` names it (first match wins). A machine of a
    generation newer than the code under test drives answers every command
    that starts with the generation check as such a machine does: with the
    newer-machine outcome, having run nothing. Implements only the
    subset of ``OuterHostInterface`` the code under test touches.
    """

    name: str = Field(default="vps-test", description="Display name returned by get_name")
    home: Path = Field(default=Path("/root"), description="The home a read-state answers with.")
    container_extra_hosts: tuple[str, ...] | None = Field(
        default=None,
        description=(
            "The ``--add-host`` mappings a read-state says the container was created with; ``None`` for a "
            "read-state that does not say how the container was created."
        ),
    )
    docker_bridge_address: str = Field(
        default=DEFAULT_DOCKER_BRIDGE_ADDRESS, description="What the docker-bridge probe is answered with."
    )
    machine_generation: int = Field(
        default=1, description="The generation the docker-bridge probe says the machine's software is of."
    )
    debian_architecture: str = Field(
        default=DEFAULT_DEBIAN_ARCHITECTURE,
        description="The Debian architecture the docker-bridge probe names; empty for a machine that names none.",
    )
    named_operations: tuple[str, ...] = Field(
        default=(), description="The owner operations a read-state names; empty for a read that names none."
    )
    is_local: bool = Field(default=False, description="Whether this outer host is the local machine")
    result_by_substring: dict[str, CommandResult] = Field(
        default_factory=dict, description="The result for any command containing the key (first match wins)"
    )
    events: list[str] = Field(default_factory=list, description="``run:<command>`` and ``write:<path>`` in order")
    recorded: list[RecordedCommand] = Field(default_factory=list, description="Each command recorded in order")
    written: list[WrittenFile] = Field(default_factory=list, description="Each file write recorded in order")

    def get_name(self) -> str:
        return self.name

    def recorded_commands(self) -> list[str]:
        return [entry.command for entry in self.recorded]

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.recorded.append(
            RecordedCommand(
                command=command, timeout_seconds=timeout_seconds, is_kept_out_of_logs=is_command_logging_suppressed()
            )
        )
        self.events.append(f"run:{command}")
        for substring, result in self.result_by_substring.items():
            if substring in command:
                return result
        marked_generation = _GENERATION_MARK_PATTERN.search(command)
        if marked_generation is not None:
            self.machine_generation = int(marked_generation.group(1))
            return CommandResult(stdout="", stderr="", success=True)
        if self.machine_generation > NEWEST_DRIVEN_MACHINE_GENERATION and _GENERATION_CHECK_VARIABLE in command:
            return CommandResult(stdout=f"{OUTCOME_MACHINE_NEWER_MARKER}\n", stderr="", success=True)
        if "addr show docker0" in command:
            return CommandResult(
                stdout=(
                    f"MNGR_LATCHKEY_GENERATION={self.machine_generation}\n"
                    f"MNGR_LATCHKEY_ARCHITECTURE={self.debian_architecture}\n"
                    f"{self.docker_bridge_address}\n"
                ),
                stderr="",
                success=True,
            )
        canned = canned_machine_answer(command, self.home, self.container_extra_hosts, self.named_operations)
        return canned if canned is not None else CommandResult(stdout="", stderr="", success=True)

    def write_file(
        self,
        path: Path,
        content: bytes,
        mode: str | None = None,
        is_atomic: bool = True,
        is_durable: bool = False,
    ) -> None:
        self.written.append(WrittenFile(path=str(path), content=content, mode=mode, is_atomic=is_atomic))
        self.events.append(f"write:{path}")

    def write_text_file(
        self,
        path: Path,
        content: str,
        encoding: str = "utf-8",
        mode: str | None = None,
        is_atomic: bool = True,
    ) -> None:
        self.write_file(path, content.encode(encoding), mode=mode, is_atomic=is_atomic)


class MachineLostAtTheMark(ScriptedOuter):
    """A machine whose connection drops as the command that marks its generation is run."""

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        if "generation.tmp" in command:
            raise paramiko.SSHException("the session was closed")
        return super().execute_idempotent_command(command, user, cwd, env, timeout_seconds)


class MachineLostAtTheUpload(ScriptedOuter):
    """A machine whose connection drops as a file is uploaded to it."""

    def write_file(
        self,
        path: Path,
        content: bytes,
        mode: str | None = None,
        is_atomic: bool = True,
        is_durable: bool = False,
    ) -> None:
        raise paramiko.SSHException("the session was closed")


def scripted_outer(**kwargs: object) -> tuple[OuterHostInterface, ScriptedOuter]:
    """A ``ScriptedOuter`` both as the interface the code under test takes and as itself, for the assertions."""
    stub = ScriptedOuter.model_validate(kwargs)
    return cast(OuterHostInterface, stub), stub


def read_state_answer_stdout(
    home: Path,
    # The key the machine says it runs under, or ``None`` for a machine that holds none.
    encryption_key: str | None = None,
    # The ``--add-host`` mappings a read says the container was created with, or ``None`` for a read that does not say.
    container_extra_hosts: tuple[str, ...] | None = None,
    # The owner operations the read names, as a doorway's does; empty for a read that names none.
    operations: Sequence[str] = (),
    # The format the read says the machine's policy is stamped with, or ``None`` for a machine never stamped.
    permissions_format_version: int | None = None,
    # The password the machine says its gateway listens under, or ``None`` for a machine that holds none.
    listen_password: str | None = None,
) -> str:
    """What a read of a machine that holds no store and no policy prints."""
    answers = {
        _ANSWER_PACKAGE_VERSION: b"0+test",
        _ANSWER_HOME: str(home).encode("utf-8"),
        _ANSWER_HAS_CREDENTIAL_STORE: b"0",
        _ANSWER_HAS_CONTAINER_TUNNEL_KEY: b"0",
    }
    if permissions_format_version is not None:
        answers[_ANSWER_PERMISSIONS_FORMAT_VERSION] = str(permissions_format_version).encode("utf-8")
    if encryption_key is not None:
        answers[_ANSWER_ENCRYPTION_KEY] = encryption_key.encode("utf-8")
    if listen_password is not None:
        answers[_ANSWER_LISTEN_PASSWORD] = listen_password.encode("utf-8")
    if container_extra_hosts is not None:
        answers[_ANSWER_CONTAINER_EXTRA_HOSTS] = json.dumps(list(container_extra_hosts)).encode("utf-8")
    lines = [f"{ANSWER_PREFIX}{name}={base64.b64encode(value).decode('ascii')}" for name, value in answers.items()]
    if operations:
        lines.append(operations_answer_line(operations))
    return "\n".join((*lines, OUTCOME_DONE_MARKER)) + "\n"


def canned_machine_answer(
    command: str,
    home: Path,
    # The ``--add-host`` mappings a read says the container was created with, or ``None`` for a read that does not say.
    container_extra_hosts: tuple[str, ...] | None,
    # The owner operations a read names; empty for a read that names none.
    operations: Sequence[str],
) -> CommandResult | None:
    """What a machine holding nothing answers one of the package's commands with; ``None`` for any other command."""
    first_line = next(iter(machine_command_lines(command)), "")
    if first_line.startswith(f"{REMOTE_COMMAND_NAME} {_READ_STATE_SUBCOMMAND}"):
        return CommandResult(
            stdout=read_state_answer_stdout(home, container_extra_hosts=container_extra_hosts, operations=operations),
            stderr="",
            success=True,
        )
    if first_line.startswith(f"{REMOTE_COMMAND_NAME} {_LIST_REQUESTS_SUBCOMMAND}"):
        answer = f"{ANSWER_PREFIX}{_ANSWER_FILED_PERMISSION_REQUESTS}={base64.b64encode(b'[]').decode('ascii')}"
        return CommandResult(stdout=f"{answer}\n{OUTCOME_DONE_MARKER}\n", stderr="", success=True)
    if any(
        first_line.startswith(f"{REMOTE_COMMAND_NAME} {subcommand}")
        for subcommand in (_APPLY_STATE_SUBCOMMAND, _ANNOUNCE_DEVICE_SUBCOMMAND, _FORGET_REQUEST_SUBCOMMAND)
    ):
        return CommandResult(stdout=f"{OUTCOME_DONE_MARKER}\n", stderr="", success=True)
    return None


def store_document(accounts_by_service: Mapping[str, Sequence[str]], key: str = "") -> bytes:
    return json.dumps(
        {"accounts": {name: list(accounts) for name, accounts in accounts_by_service.items()}, "key": key}
    ).encode("utf-8")


def store_accounts(content: bytes) -> dict[str, list[str]]:
    return dict(json.loads(content.decode("utf-8"))["accounts"])


# Built from quoted lines rather than one triple-quoted block because a fake
# CLI's whole job is to write to stdout, and a block would put those writes at
# the start of a physical line -- where they read as this file printing rather
# than the program it carries.
_FAKE_LATCHKEY_SOURCE = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "STORE = 'credentials.json.enc'\n"
    "def load(directory):\n"
    "    try:\n"
    "        with open(os.path.join(directory, STORE)) as handle:\n"
    "            return json.load(handle)\n"
    "    except FileNotFoundError:\n"
    "        return {'accounts': {}, 'key': ''}\n"
    "def registered_services(directory):\n"
    "    try:\n"
    "        with open(os.path.join(directory, 'config.json')) as handle:\n"
    "            return json.load(handle).get('registeredServices', {})\n"
    "    except (FileNotFoundError, ValueError):\n"
    "        return {}\n"
    "def accounts_of(data, name):\n"
    "    return {account: {'credentialType': 'oauth', 'credentialStatus': 'valid'}\n"
    "            for account in data['accounts'].get(name, [])}\n"
    # A store written under a key opens only under that key, as the real
    # store does, and is refused in upstream's words, which is what a caller
    # tells a wrong key from any other failure by; one written under none (the
    # desktop's, in these tests) opens under any.
    "WRONG_KEY = ('Error: Failed to read credential store: Failed to decrypt file: Failed to decrypt data: '\n"
    "             'Unsupported state or unable to authenticate data. The encryption key may have changed.')\n"
    "def require_key(data):\n"
    "    if data['key'] and data['key'] != os.environ.get('LATCHKEY_ENCRYPTION_KEY', ''):\n"
    "        sys.exit(WRONG_KEY)\n"
    "directory = os.environ['LATCHKEY_DIRECTORY']\n"
    "argv = sys.argv[1:]\n"
    # On the fake machine every invocation is logged, so a test can see what
    # the scripts told the CLI to do, and with it the plugins the real CLI
    # would have loaded: the directories under the ``plugins`` of the directory
    # it runs against, links followed and dot entries skipped.
    "if 'FAKE_VPS_ROOT' in os.environ:\n"
    "    with open(os.path.join(os.environ['FAKE_VPS_ROOT'], 'latchkey.log'), 'a') as log:\n"
    "        log.write(' '.join(argv) + '\\n')\n"
    "    plugins_dir = os.path.join(directory, 'plugins')\n"
    "    plugins = sorted(\n"
    "        name for name in (os.listdir(plugins_dir) if os.path.isdir(plugins_dir) else [])\n"
    "        if not name.startswith('.') and os.path.isdir(os.path.join(plugins_dir, name))\n"
    "    )\n"
    "    with open(os.path.join(os.environ['FAKE_VPS_ROOT'], 'latchkey-plugins.log'), 'a') as log:\n"
    "        log.write(' '.join(plugins) + '\\n')\n"
    "data = load(directory)\n"
    "if argv[:2] == ['auth', 'list']:\n"
    "    require_key(data)\n"
    "    out = {name: accounts_of(data, name) for name in data['accounts']}\n"
    "elif argv[:2] == ['services', 'info']:\n"
    "    require_key(data)\n"
    "    out = {'credentials': accounts_of(data, argv[2])}\n"
    "elif argv[:2] == ['auth', 'clear']:\n"
    "    require_key(data)\n"
    "    rest = [item for item in argv[2:] if item != '-y']\n"
    "    service, account = rest[0], rest[rest.index('--account') + 1]\n"
    # A registered (custom) service has to be in the directory's config for
    # the real CLI to know it at all; it refuses the clear in these words.
    "    if service.startswith('custom_') and service not in registered_services(directory):\n"
    "        sys.exit('Error: Unknown service: ' + service)\n"
    "    remaining = [entry for entry in data['accounts'].get(service, []) if entry != account]\n"
    "    if remaining:\n"
    "        data['accounts'][service] = remaining\n"
    "    else:\n"
    "        data['accounts'].pop(service, None)\n"
    "    with open(os.path.join(directory, STORE), 'w') as handle:\n"
    "        json.dump(data, handle)\n"
    "    out = None\n"
    "elif argv[:2] == ['auth', 're-encrypt']:\n"
    "    require_key(data)\n"
    # Upstream's wording, repeated rather than imported: the script under test
    # copes with what the real CLI prints, so the fake has to print that and
    # not whatever the script happens to look for.
    "    if not data['accounts'] and '--services' not in argv:\n"
    "        sys.exit('Error: No stored credentials found to re-encrypt.')\n"
    "    destination, rest = argv[2], argv[3:]\n"
    "    account = None\n"
    "    if '--account' in rest:\n"
    "        account = rest[rest.index('--account') + 1]\n"
    "        rest = rest[: rest.index('--account')]\n"
    "    wanted = rest[1:] if rest[:1] == ['--services'] else None\n"
    # The real CLI refuses, in these words, an account that none of the
    # services it was told to take stores, and writes nothing.
    "    selected = [name for name in data['accounts'] if wanted is None or name in wanted]\n"
    "    if account is not None and not any(account in data['accounts'][name] for name in selected):\n"
    "        sys.exit('Error: No stored credentials for account: ' + account)\n"
    # The real CLI decrypts the destination to merge into it, so a store there
    # written under a key other than the one it is to be written under (stdin,
    # else the source's) is refused the way any store under the wrong key is.
    "    destination_key = sys.stdin.read().strip() or data['key']\n"
    "    existing = load(destination)\n"
    "    if existing['key'] and existing['key'] != destination_key:\n"
    "        sys.exit(WRONG_KEY)\n"
    "    merged = dict(existing['accounts'])\n"
    "    for name, accounts in data['accounts'].items():\n"
    "        if wanted is not None and name not in wanted:\n"
    "            continue\n"
    "        if account is None:\n"
    "            merged[name] = sorted(accounts)\n"
    "        elif account in accounts:\n"
    "            merged[name] = sorted(set(merged.get(name, [])) | {account})\n"
    "    os.makedirs(destination, exist_ok=True)\n"
    "    with open(os.path.join(destination, STORE), 'w') as handle:\n"
    "        json.dump({'accounts': merged, 'key': destination_key}, handle)\n"
    # The real CLI runs its migrations against the destination and stamps it.
    "    with open(os.path.join(destination, 'data-format-version'), 'w') as handle:\n"
    "        handle.write('2')\n"
    "    out = None\n"
    "else:\n"
    "    sys.exit('unsupported invocation: ' + ' '.join(argv))\n"
    "if out is not None:\n"
    "    sys.stdout.write(json.dumps(out))\n"
)

# ``docker ps`` finds the one container the fake machine runs (none when the
# name is empty); ``docker inspect`` reports the mappings it was created with
# the way the real one formats ``{{json .HostConfig.ExtraHosts}}``; ``docker
# exec`` runs the command in a home directory of its own per container and
# user, with the ``-e`` variables in its environment, so an authorized_keys
# append really lands somewhere a test can read.
_FAKE_DOCKER_SOURCE = (
    "#!/usr/bin/env python3\n"
    "import os, pathlib, subprocess, sys\n"
    "root = pathlib.Path(os.environ['FAKE_VPS_ROOT'])\n"
    "argv = sys.argv[1:]\n"
    "with (root / 'docker.log').open('a') as log:\n"
    "    log.write(' '.join(argv) + '\\n')\n"
    "if argv[:1] == ['ps']:\n"
    "    name = (root / 'docker-container-name').read_text().strip()\n"
    "    if name:\n"
    "        print(name)\n"
    "elif argv[:1] == ['inspect']:\n"
    "    name = (root / 'docker-container-name').read_text().strip()\n"
    "    if argv[1:] != ['-f', '{{json .HostConfig.ExtraHosts}}', name]:\n"
    "        sys.exit('Error: No such object: ' + ' '.join(argv[1:]))\n"
    "    print((root / 'docker-container-extra-hosts').read_text().strip())\n"
    "elif argv[:1] == ['exec']:\n"
    "    rest, user, extra = argv[1:], 'root', {}\n"
    "    while rest[0].startswith('-'):\n"
    "        flag = rest.pop(0)\n"
    "        if flag == '-u':\n"
    "            user = rest.pop(0)\n"
    "        elif flag == '-e':\n"
    "            key, _, value = rest.pop(0).partition('=')\n"
    "            extra[key] = value\n"
    "        else:\n"
    "            sys.exit('unsupported docker exec flag: ' + flag)\n"
    "    container = rest.pop(0)\n"
    "    home = root / 'containers' / container / user\n"
    "    home.mkdir(parents=True, exist_ok=True)\n"
    "    sys.exit(subprocess.call(rest, env={**os.environ, **extra, 'HOME': str(home)}))\n"
    "else:\n"
    "    sys.exit('unsupported docker invocation: ' + ' '.join(argv))\n"
)

# Mints a "keypair" at the ``-f`` path: a private file and a ``.pub`` beside it,
# unique per mint so a test can tell a re-minted key from a reused one.
_FAKE_SSH_KEYGEN_SOURCE = (
    "#!/bin/sh\n"
    "set -eu\n"
    "while [ $# -gt 1 ]; do\n"
    '  if [ "$1" = -f ]; then _key="$2"; fi\n'
    "  shift\n"
    "done\n"
    "_nonce=\"$(od -An -N8 -tx1 /dev/urandom | tr -d ' \\n')\"\n"
    'printf \'FAKE PRIVATE KEY %s\\n\' "$_nonce" > "$_key"\n'
    'chmod 600 "$_key"\n'
    'printf \'ssh-ed25519 FAKE%s fake@vps\\n\' "$_nonce" > "$_key.pub"\n'
)

# Records every call; a call naming the program a test marked as failing
# (``fail_supervisorctl_for``) exits non-zero the way the real one does when
# the program does not come up.
_FAKE_SUPERVISORCTL_SOURCE = (
    "#!/bin/sh\n"
    'printf \'%s\\n\' "$*" >> "$FAKE_VPS_ROOT/supervisorctl.log"\n'
    'if [ -f "$FAKE_VPS_ROOT/supervisorctl.fail" ]; then\n'
    '  case " $* " in *" $(cat "$FAKE_VPS_ROOT/supervisorctl.fail") "*) exit 1 ;; esac\n'
    "fi\n"
)

# Records every call (one line of its arguments). A call that asks for a status
# (``-w '%{http_code}'``) prints the one a test chose (``answer_curl_with``),
# 204 by default; what the gateway would have answered is never run. Any other
# call that names an output file is a download: it writes what a test serves at
# the URL (``serve_download``), and fails the way the real one does on a 404
# when nothing is. A test can make the downloads wait for one another
# (``hold_downloads_until_in_flight``), which only downloads running at the
# same time survive.
_FAKE_CURL_SOURCE = (
    "#!/bin/sh\n"
    'printf \'%s\\n\' "$*" >> "$FAKE_VPS_ROOT/curl.log"\n'
    "_output=''\n"
    "_previous=''\n"
    "_is_status_asked=0\n"
    'for _argument in "$@"; do\n'
    '  if [ "$_previous" = -o ]; then _output="$_argument"; fi\n'
    '  if [ "$_argument" = -w ]; then _is_status_asked=1; fi\n'
    '  _previous="$_argument"\n'
    "done\n"
    'if [ -z "$_output" ] || [ "$_is_status_asked" = 1 ]; then\n'
    '  if [ -f "$FAKE_VPS_ROOT/curl.status" ]; then cat "$FAKE_VPS_ROOT/curl.status"; else printf 204; fi\n'
    "  exit 0\n"
    "fi\n"
    'if [ -f "$FAKE_VPS_ROOT/curl.concurrent-downloads" ]; then\n'
    '  mkdir -p "$FAKE_VPS_ROOT/curl-in-flight"\n'
    '  : > "$FAKE_VPS_ROOT/curl-in-flight/$$"\n'
    "  _polls=0\n"
    '  while [ "$(ls "$FAKE_VPS_ROOT/curl-in-flight" | wc -l)" -lt "$(cat "$FAKE_VPS_ROOT/curl.concurrent-downloads")" ]; do\n'
    "    _polls=$((_polls + 1))\n"
    '    if [ "$_polls" -gt 200 ]; then\n'
    "      echo 'curl: (28) the other downloads never started' >&2\n"
    "      exit 28\n"
    "    fi\n"
    "    sleep 0.05\n"
    "  done\n"
    "fi\n"
    # The URL is the last argument, which the loop above left in hand.
    "_served=\"$FAKE_VPS_ROOT/SERVED_DOWNLOADS_DIR_NAME/$(printf '%s' \"$_argument\" | tr -c 'A-Za-z0-9._-' '_')\"\n"
    'if [ ! -f "$_served" ]; then\n'
    "  echo 'curl: (22) The requested URL returned error: 404' >&2\n"
    "  exit 22\n"
    "fi\n"
    'cp "$_served" "$_output"\n'
)

# A machine that already has Node.js and the pinned latchkey CLI: the two
# probes the postinst makes are answered, and nothing else is run.
_FAKE_NODE_SOURCE = '#!/bin/sh\nif [ "$1" = --version ]; then\n  echo v24.0.0\nelse\n  echo LATCHKEY_VERSION\nfi\n'

_FAKE_NPM_SOURCE = (
    "#!/bin/sh\n"
    'printf \'%s\\n\' "$*" >> "$FAKE_VPS_ROOT/npm.log"\n'
    'if [ "$1" = root ]; then\n'
    '  echo "$FAKE_VPS_ROOT/npm-global"\n'
    "fi\n"
)

# Every unit is reported inactive, so nothing is reloaded; everything else succeeds.
_FAKE_SYSTEMCTL_SOURCE = (
    '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_VPS_ROOT/systemctl.log"\nif [ "$1" = is-active ]; then\n  exit 3\nfi\n'
)

_FAKE_SSHD_SOURCE = "#!/bin/sh\n"

_FAKE_UNAME_SOURCE = "#!/bin/sh\necho MACHINE_ARCH\n"

# Only the one probe the package's scripts make is faked: the filesystem type
# of a directory, answered from a file a test can change.
_FAKE_STAT_SOURCE = (
    "#!/bin/sh\n"
    'if [ "$1" = -f ] && [ "$2" = -c ] && [ "$3" = %T ]; then\n'
    '  cat "$FAKE_VPS_ROOT/fstype"\n'
    "  exit 0\n"
    "fi\n"
    'exec REAL_STAT "$@"\n'
)


_FAKE_SHA256SUM_SOURCE = '#!/bin/sh\nexec shasum -a 256 "$@"\n'


def fake_latchkey_binary(tmp_path: Path) -> Path:
    script = tmp_path / "fake-latchkey"
    script.write_text(_FAKE_LATCHKEY_SOURCE)
    script.chmod(0o755)
    return script


def desktop_latchkey(
    tmp_path: Path,
    *,
    host_id: HostId,
    desktop_accounts: Mapping[str, Sequence[str]] | None = None,
    machine_accounts: Mapping[str, Sequence[str]] | None = None,
) -> Latchkey:
    """A desktop whose machine store for ``host_id`` holds ``machine_accounts``."""
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    (latchkey_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).write_text("2")
    (latchkey_directory / CREDENTIALS_STORE_FILENAME).write_bytes(store_document(desktop_accounts or {}))
    latchkey = Latchkey(latchkey_directory=latchkey_directory, latchkey_binary=str(fake_latchkey_binary(tmp_path)))
    data_dir = plugin_data_dir(latchkey_directory)
    store_machine_encryption_key(data_dir, host_id, SecretStr(MACHINE_KEY))
    materialize_machine_store(latchkey_directory, data_dir, host_id)
    if machine_accounts is not None:
        write_machine_credentials(machine_store_dir(data_dir, host_id), store_document(machine_accounts), "2")
    return latchkey


def grant_host_permissions(latchkey: Latchkey, host_id: HostId, rules_json: str) -> None:
    permissions_path = permissions_path_for_host(plugin_data_dir(latchkey.latchkey_directory), host_id)
    permissions_path.parent.mkdir(parents=True, exist_ok=True)
    permissions_path.write_text(rules_json)


SLACK_GRANTED = dump_permissions_text(LatchkeyPermissionsConfig(rules=({"slack-api": ["slack-read-all"]},)))


# What a test's stand-in for the doorway's build writes for a machine (see ``write_doorway_package_directory``).
# The version is a development build's, whose ``~`` has a pass quote it in the command it sends.
DOORWAY_TEST_PACKAGE_VERSION: Final[str] = "0.3.0~dev.20261201T101500.4f2a9c1b77de"
DOORWAY_TEST_PACKAGE_CONTENT: Final[bytes] = b"the doorway's package 61907"
DOORWAY_TEST_INSTALLER_FILENAME: Final[str] = "install.sh"
DOORWAY_TEST_INSTALLER_SCRIPT: Final[str] = (
    "set -e\n"
    'install-the-doorway "$_dw_repository" "$_dw_channel" "$_dw_local_package" "$_dw_local_package_version" '
    '"$_dw_version"\n'
    f"printf '%s\\n' '{OUTCOME_DONE_MARKER}'\n"
)


def doorway_test_package_filename(architecture: str) -> str:
    """The name the stand-in build gives its package for ``architecture``."""
    return f"imbue-doorway_{DOORWAY_TEST_PACKAGE_VERSION}_{architecture}.deb"


def write_doorway_package_directory(
    directory: Path,
    # The architectures a package is written for; none for what a packaged app ships.
    package_architectures: Sequence[str] = (DEFAULT_DEBIAN_ARCHITECTURE,),
    **manifest_overrides: object,
) -> Path:
    """Write what the doorway's build writes for a machine: the installer, a manifest, and a package for each architecture asked for.

    ``manifest_overrides`` replace or add entries of the manifest, for a test of one that is not as it should be.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for architecture in package_architectures:
        (directory / doorway_test_package_filename(architecture)).write_bytes(DOORWAY_TEST_PACKAGE_CONTENT)
    (directory / DOORWAY_TEST_INSTALLER_FILENAME).write_text(DOORWAY_TEST_INSTALLER_SCRIPT)
    manifest: dict[str, object] = {
        "installer_filename": DOORWAY_TEST_INSTALLER_FILENAME,
        "machine_generation": DOORWAY_MACHINE_GENERATION,
        "known_policy_format": 2,
        "local_packages": {
            architecture: {
                "filename": doorway_test_package_filename(architecture),
                "version": DOORWAY_TEST_PACKAGE_VERSION,
            }
            for architecture in package_architectures
        },
        **manifest_overrides,
    }
    (directory / DOORWAY_PACKAGE_MANIFEST_FILENAME).write_text(json.dumps(manifest))
    return directory
