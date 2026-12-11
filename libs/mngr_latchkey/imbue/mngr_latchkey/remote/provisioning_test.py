import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import paramiko
import pytest
from pydantic import SecretStr

from imbue.imbue_common.model_update import to_update
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.additional_services import additional_service_registration_entries
from imbue.mngr_latchkey.computer_policy import take_over_computer_policy
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.core import REMOTE_GATEWAY_EXTENSION_FILENAME
from imbue.mngr_latchkey.core import bundled_gateway_extension_content
from imbue.mngr_latchkey.core import custom_service_registration_entries
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.devices import DEVICES_DIR_NAME
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DeviceRecord
from imbue.mngr_latchkey.doorway_source import DEFAULT_DOORWAY_SOURCE
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.doorway_source import DoorwayVersion
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import DebianArchitecture
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._machine import MACHINE_ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.remote._machine import MACHINE_GATEWAY_PASSWORD_FILENAME
from imbue.mngr_latchkey.remote._machine import NOTE_REPOSITORY_NOT_FOLLOWED_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_DONE_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_REPOSITORY_NOT_READ_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_VERSION_NOT_LISTED_MARKER
from imbue.mngr_latchkey.remote._machine import REMOTE_COMMAND_NAME
from imbue.mngr_latchkey.remote._machine import RemoteStateRequest
from imbue.mngr_latchkey.remote._machine import _ANNOUNCE_DEVICE_SUBCOMMAND
from imbue.mngr_latchkey.remote._machine import _remote_command
from imbue.mngr_latchkey.remote._machine import announce_device
from imbue.mngr_latchkey.remote._machine import machine_generation_write_command
from imbue.mngr_latchkey.remote._machine import read_remote_state
from imbue.mngr_latchkey.remote._machine_policy import project_policy_for_machine
from imbue.mngr_latchkey.remote._mirror import machine_gateway_password_path
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import stored_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import host_policy_path_to_show
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import read_host_policy_format_version
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_package import DoorwayMachinePackage
from imbue.mngr_latchkey.remote.doorway_package import doorway_machine_marking_command
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError
from imbue.mngr_latchkey.remote.errors import DoorwayPackageUnavailableError
from imbue.mngr_latchkey.remote.errors import DoorwayRepositoryNotReadError
from imbue.mngr_latchkey.remote.errors import DoorwayVersionNotListedError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.errors import SentToMachine
from imbue.mngr_latchkey.remote.errors import is_caused_by_newer_machine
from imbue.mngr_latchkey.remote.mock_outer_host_test import DEFAULT_DOCKER_BRIDGE_ADDRESS
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_INSTALLER_SCRIPT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_CONTENT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_VERSION
from imbue.mngr_latchkey.remote.mock_outer_host_test import FakeVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import MachineLostAtTheMark
from imbue.mngr_latchkey.remote.mock_outer_host_test import MachineLostAtTheUpload
from imbue.mngr_latchkey.remote.mock_outer_host_test import OUTER_HOST_EXTRA_HOST
from imbue.mngr_latchkey.remote.mock_outer_host_test import ScriptedOuter
from imbue.mngr_latchkey.remote.mock_outer_host_test import as_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import documents_sent
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_test_package_filename
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_latchkey_binary
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import machine_command_lines
from imbue.mngr_latchkey.remote.mock_outer_host_test import read_state_answer_stdout
from imbue.mngr_latchkey.remote.mock_outer_host_test import scripted_outer
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory
from imbue.mngr_latchkey.remote.package import CONTAINER_TUNNEL_KEY_FILENAME
from imbue.mngr_latchkey.remote.package import DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.package import GATEWAY_CONF_FILENAME
from imbue.mngr_latchkey.remote.package import GATEWAY_PROGRAM_NAME
from imbue.mngr_latchkey.remote.package import PLUGIN_SKIPPED_MESSAGE_PREFIX
from imbue.mngr_latchkey.remote.package import REMOTE_EXTENSIONS_DIR_NAME
from imbue.mngr_latchkey.remote.package import TUNNEL_PROGRAM_NAME
from imbue.mngr_latchkey.remote.provisioning import MachinePassOutcome
from imbue.mngr_latchkey.remote.provisioning import UploadedDoorwayPackage
from imbue.mngr_latchkey.remote.provisioning import _do_extra_hosts_resolve_outer_host
from imbue.mngr_latchkey.remote.provisioning import _does_container_need_reverse_tunnel
from imbue.mngr_latchkey.remote.provisioning import _refuse_machine_whose_doorway_rewrote_its_policy
from imbue.mngr_latchkey.remote.provisioning import doorway_install_command
from imbue.mngr_latchkey.remote.provisioning import install_doorway_on_new_machine
from imbue.mngr_latchkey.remote.provisioning import machine_policy_stamp_command
from imbue.mngr_latchkey.remote.provisioning import provision_remote_gateway
from imbue.mngr_latchkey.remote.provisioning import set_machine_generation
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import PERMISSIONS_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.store import dump_permissions_text
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import read_permissions_format_version
from imbue.mngr_latchkey.store import write_permissions_format_version
from imbue.mngr_latchkey.testing import MIGRATION_CONTEXT
from imbue.mngr_latchkey.testing import write_raw_host_permissions

# This computer's own gateway listen password, as every provisioning call here
# hands it over to seed a fresh machine with. A distinct string from a
# machine's own, so a test can tell which one landed.
_DESKTOP_PASSWORD = "desktop-password"

# This computer, as it announces itself to a machine.
_DEVICE_RECORD = DeviceRecord(
    device_id=DesktopDeviceId("desktop-2461"),
    hostname="laptop.example",
    port=41988,
    gateway_password=_DESKTOP_PASSWORD,
    permissions_override="desktop-override-jwt",
)

_GRANTED_HERE = dump_permissions_text(LatchkeyPermissionsConfig(rules=({"slack-api": ["slack-read-all"]},)))
_GRANTED_ELSEWHERE = dump_permissions_text(
    LatchkeyPermissionsConfig(rules=({"github-rest-api": ["github-read-all"]},))
)
_SLACK_ROUTED = '{\n  "slack": true\n}\n'


def _desktop_latchkey(latchkey_directory: Path) -> Latchkey:
    """This computer's latchkey, whose CLI is the fake one that tries a key against a store as the real one does."""
    return Latchkey(
        latchkey_directory=latchkey_directory,
        latchkey_binary=str(fake_latchkey_binary(latchkey_directory.parent)),
    )


def _provision(outer: OuterHostInterface, latchkey_directory: Path, host_id: HostId) -> MachinePassOutcome | None:
    return provision_remote_gateway(
        outer,
        host_id=host_id,
        container_ssh_user="root",
        container_ssh_port=2222,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=as_vps(outer).layout,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=None,
        doorway_source=DEFAULT_DOORWAY_SOURCE,
    )


def _announce(outer: OuterHostInterface, record: DeviceRecord) -> None:
    announce_device(outer, record, HostId.generate())


def _latchkey_directory(tmp_path: Path) -> Path:
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    return latchkey_directory


def _latchkey_commands(vps: FakeVps) -> list[str]:
    """The remote commands a pass sends after it has resolved the docker bridge address."""
    return [command for command in vps.recorded_commands() if "docker0" not in command]


# The whole pass.


def test_provision_remote_gateway_installs_the_package_and_wires_a_fresh_machine(tmp_path: Path) -> None:
    """Five remote operations stand a fresh machine up: the bridge probe, an upload, the install, a read and an apply.

    The container carries the outer-host mapping and no tunnel was ever wired
    into it, so the gateway is all that is wired: no keypair is minted, nothing
    is exec'd into the container, and the tunnel program is never started.
    """
    outer = fake_vps(tmp_path, container_name="mngr-ws-1")
    vps = as_vps(outer)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    # The package went up as one artifact, and the bootstrap installed it.
    uploaded = [entry for entry in vps.written if entry.path.endswith(".deb")]
    assert len(uploaded) == 1
    assert uploaded[0].path.startswith(str(vps.layout.artifact_dir))
    # Renamed into place: a file planted at the predictable path in /tmp
    # cannot be what dpkg reads.
    assert uploaded[0].is_atomic is True
    assert len(vps.installed_versions) == 1
    assert len([command for command in vps.recorded_commands() if "addr show docker0" in command]) == 1
    assert len(vps.recorded_commands()) == 4
    commands = _latchkey_commands(vps)
    assert len(commands) == 3
    assert "dpkg -i" in commands[0]
    assert machine_command_lines(commands[1])[0].startswith(f"{REMOTE_COMMAND_NAME} read-state")
    assert machine_command_lines(commands[2])[0].startswith(f"{REMOTE_COMMAND_NAME} apply-state")
    # The machine's own secrets landed in its latchkey directory, owner-only;
    # nothing of the desktop's own beyond the password the machine is seeded
    # with (each desktop announces its own pair separately).
    recorded_key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert recorded_key is not None
    assert vps.secret(MACHINE_ENCRYPTION_KEY_FILENAME) == recorded_key.get_secret_value()
    assert vps.secret(MACHINE_GATEWAY_PASSWORD_FILENAME) == "desktop-password"
    assert vps.secret_mode(MACHINE_ENCRYPTION_KEY_FILENAME) == 0o600
    assert vps.secret_mode(MACHINE_GATEWAY_PASSWORD_FILENAME) == 0o600
    # No secret ever traveled as a file write or in a bare command.
    assert [entry.path for entry in vps.written if b"desktop-password" in entry.content] == []
    assert all("desktop-password" not in command for command in commands)
    # The gateway binds the bridge address; the container was found by its
    # label and inspected for how it was created, and that is all that touched
    # it: no keypair, no tunnel target, only the gateway (re)started.
    assert vps.gateway_conf() == f"LK_GATEWAY_LISTEN_HOST='{DEFAULT_DOCKER_BRIDGE_ADDRESS}'\n"
    assert vps.docker_calls() == [
        f"ps -a --filter label=com.imbue.mngr.host-id={host_id} --format {{{{.Names}}}}",
        "inspect -f {{json .HostConfig.ExtraHosts}} mngr-ws-1",
    ]
    assert vps.tunnel_key() is None
    assert vps.tunnel_conf() is None
    assert vps.container_authorized_keys("mngr-ws-1", "root") == ""
    assert vps.supervisorctl_calls() == [f"restart {GATEWAY_PROGRAM_NAME}"]
    # The gateway's config hides the confusing built-in services and registers
    # minds' custom ones; the policy is the restrictive default.
    config = json.loads(vps.machine_config() or "{}")
    assert config["settings"]["hideBuiltinServices"] == ["notion", "google-chat"]
    assert set(config["registeredServices"]) == set(additional_service_registration_entries())
    assert vps.machine_permissions() == '{"rules":[]}'
    assert vps.machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION
    # The gateway's extension is the package's copy, where the gateway loads it from.
    shipped_extension = vps.latchkey_dir / REMOTE_EXTENSIONS_DIR_NAME / REMOTE_GATEWAY_EXTENSION_FILENAME
    assert shipped_extension.read_text() == bundled_gateway_extension_content(REMOTE_GATEWAY_EXTENSION_FILENAME)
    assert vps.latchkey_dir_entries() == [
        CONFIG_FILENAME,
        REMOTE_EXTENSIONS_DIR_NAME,
        GATEWAY_CONF_FILENAME,
        MACHINE_ENCRYPTION_KEY_FILENAME,
        MACHINE_GATEWAY_PASSWORD_FILENAME,
        PERMISSIONS_FORMAT_VERSION_FILENAME,
        PERMISSIONS_CONFIG_FILENAME,
    ]
    # The apply left no scratch behind in RAM: only the (empty) directory the
    # desktops announce themselves into.
    assert vps.runtime_dir_entries() == []
    assert (vps.runtime_dir / DEVICES_DIR_NAME).is_dir()
    assert vps.device_records() == {}


def test_provisioning_again_adopts_what_the_machine_runs_under_and_bounces_only_the_gateway(
    tmp_path: Path,
) -> None:
    """A second pass changes nothing the machine already has, and only the gateway is restarted for its secrets."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    _provision(outer, latchkey_directory, host_id)
    secret_filenames = (MACHINE_ENCRYPTION_KEY_FILENAME, MACHINE_GATEWAY_PASSWORD_FILENAME)
    secrets_before = {name: vps.secret(name) for name in secret_filenames}
    assert None not in secrets_before.values()
    tunnel_key_before = vps.tunnel_key()

    _provision(outer, latchkey_directory, host_id)

    assert {name: vps.secret(name) for name in secret_filenames} == secrets_before
    assert vps.tunnel_key() == tunnel_key_before
    # The tunnel target and the gateway's address are unchanged, so the tunnel
    # is only made sure to be running.
    assert vps.supervisorctl_calls()[2:] == [f"start {TUNNEL_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]
    assert len(vps.installed_versions) == 2


def test_a_container_that_needs_no_tunnel_gets_none_on_later_passes_either(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    _provision(outer, latchkey_directory, host_id)

    _provision(outer, latchkey_directory, host_id)

    assert vps.tunnel_key() is None
    assert vps.supervisorctl_calls() == [f"restart {GATEWAY_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]


def test_a_pass_leaves_a_machine_of_a_newer_generation_alone(tmp_path: Path) -> None:
    """One remote command finds out, before anything is uploaded; the pass changes nothing here or there."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_generation("3\n")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    with pytest.raises(MachineNewerError):
        _provision(outer, latchkey_directory, host_id)

    assert len(vps.recorded_commands()) == 1
    assert "addr show docker0" in vps.recorded_commands()[0]
    assert vps.written == []
    assert vps.installed_versions == []
    assert vps.supervisorctl_calls() == []
    assert vps.recorded_generation() == "3\n"
    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) is None


def test_a_pass_without_the_doorways_package_leaves_a_machine_that_runs_the_doorway_alone(tmp_path: Path) -> None:
    """A machine marked for the doorway never gets the gateway's package: without the doorway's, nothing is sent it."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_generation("2\n")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    with pytest.raises(DoorwayPackageUnavailableError, match="--doorway-package-directory") as raised:
        _provision(outer, latchkey_directory, host_id)

    # What discovery leaves a newer machine alone for is this error too.
    assert is_caused_by_newer_machine(raised.value)
    assert len(vps.recorded_commands()) == 1
    assert vps.written == []
    assert vps.installed_versions == []
    assert vps.recorded_generation() == "2\n"
    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) is None


def test_a_pass_ends_at_a_bootstrap_that_finds_the_machine_of_a_newer_generation(tmp_path: Path) -> None:
    """A machine that became newer after the pass's first command is stopped at by the bootstrap's own check.

    The pass then reads nothing from the machine and hands it nothing.
    """
    newer_answer = CommandResult(stdout=f"{OUTCOME_MACHINE_NEWER_MARKER}\n", stderr="", success=True)
    outer, machine = scripted_outer(result_by_substring={"dpkg -i": newer_answer})
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    with pytest.raises(MachineNewerError):
        provision_remote_gateway(
            outer,
            host_id=host_id,
            container_ssh_user="root",
            container_ssh_port=2222,
            latchkey=_desktop_latchkey(latchkey_directory),
            desktop_gateway_password=_DESKTOP_PASSWORD,
            package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
            migration_context=MIGRATION_CONTEXT,
            load_doorway_package=None,
            doorway_source=DEFAULT_DOORWAY_SOURCE,
        )

    # The probe and the bootstrap, and no machine command after them.
    probe, bootstrap = machine.recorded_commands()
    assert "addr show docker0" in probe
    assert "dpkg -i" in bootstrap
    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) is None


def test_a_pass_removes_the_owner_exec_daemon_and_never_installs_or_starts_it(tmp_path: Path) -> None:
    """The one command of a pass that names the daemon is the bootstrap, which removes it after the package's install."""
    outer = fake_vps(tmp_path)

    _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    vps = as_vps(outer)
    naming_the_daemon = [command for command in vps.recorded_commands() if "owner-exec" in command]
    assert len(naming_the_daemon) == 1
    bootstrap = naming_the_daemon[0]
    assert bootstrap.index("dpkg -i") < bootstrap.index("systemctl disable --now 'owner-exec-vm'")
    assert "enable --now owner-exec-vm" not in bootstrap
    assert "restart owner-exec-vm" not in bootstrap
    assert "releases/download" not in bootstrap
    assert not any("owner-exec" in entry.path for entry in vps.written)


def test_every_machine_command_is_kept_out_of_the_logs(tmp_path: Path) -> None:
    """The documents carry the machine's secrets, and the answers its store, so none is traced."""
    latchkey_directory = _latchkey_directory(tmp_path)
    outer = fake_vps(tmp_path)
    as_vps(outer).hold(
        {"slack": ["a@example.com"]}, key=load_or_create_encryption_key(latchkey_directory).get_secret_value()
    )

    _provision(outer, latchkey_directory, HostId.generate())

    machine_commands = [entry for entry in as_vps(outer).recorded if machine_command_lines(entry.command)]
    # The read (which brought the store back for the desktop key to be tried here) and the apply.
    assert len(machine_commands) == 2
    assert all(entry.is_kept_out_of_logs for entry in machine_commands)


def test_provisioning_refuses_a_machine_with_no_docker_bridge(tmp_path: Path) -> None:
    """Failing closed: a wildcard bind on a VPS would put the gateway on its public interface, password-gated only."""
    outer = fake_vps(tmp_path)
    as_vps(outer).docker_bridge_address = ""

    with pytest.raises(RemoteGatewayError, match="public/wildcard"):
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    # Nothing else touched the machine: the address is resolved before anything is installed.
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).written == []


def test_provision_remote_gateway_is_noop_on_local_outer_host(tmp_path: Path) -> None:
    # A local outer (e.g. the local docker daemon's machine) must never be
    # provisioned -- we don't apt/npm-install latchkey on the user's computer.
    outer = fake_vps(tmp_path, is_local=True)

    _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    assert as_vps(outer).recorded == []
    assert as_vps(outer).written == []


def test_provision_remote_gateway_raises_when_the_install_fails(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    as_vps(outer).is_install_failing = True

    with pytest.raises(RemoteGatewayError, match="Unable to locate package nodejs"):
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    # Nothing was read or applied on a machine the package did not land on.
    assert len(_latchkey_commands(as_vps(outer))) == 1


def test_provision_remote_gateway_warns_of_a_plugin_the_install_skipped_and_carries_on(tmp_path: Path) -> None:
    """A latchkey plugin the machine could not fetch is no failure of the pass: the gateway is wired without it."""
    outer = fake_vps(tmp_path)
    as_vps(outer).install_stderr = (
        "curl: (22) The requested URL returned error: 404\n"
        f"{PLUGIN_SKIPPED_MESSAGE_PREFIX}spotify: its download failed (curl exit status 22)\n"
    )

    with capture_loguru() as log:
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    assert (
        "VPS vps-test runs without latchkey plugin spotify: its download failed (curl exit status 22); "
        "its services are unavailable there until a later provisioning pass installs it"
    ) in log.getvalue()
    assert as_vps(outer).supervisorctl_calls() == [f"restart {GATEWAY_PROGRAM_NAME}"]


def test_provision_remote_gateway_uses_generous_install_timeout(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)

    _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    install = next(entry for entry in as_vps(outer).recorded if "dpkg -i" in entry.command)
    assert install.timeout_seconds == 300.0


def test_provision_remote_gateway_raises_when_container_not_found(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path, container_name="")
    host_id = HostId.generate()

    with pytest.raises(RemoteGatewayError, match=f"no container labeled com.imbue.mngr.host-id={host_id}"):
        _provision(outer, _latchkey_directory(tmp_path), host_id)


def test_provisioning_refuses_a_machine_whose_runtime_directory_is_on_disk(tmp_path: Path) -> None:
    """A connected desktop's secrets must never land on a disk, so a machine without a RAM-backed /run is refused."""
    outer = fake_vps(tmp_path)
    as_vps(outer).set_runtime_dir_filesystem_type("ext4")

    with pytest.raises(RemoteGatewayError, match="not RAM-backed"):
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    assert as_vps(outer).runtime_dir_entries() == []
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) is None


def test_a_gateway_that_does_not_come_up_fails_the_pass(tmp_path: Path) -> None:
    """Unlike the tunnel, a gateway that stays down after its secrets were rewritten is a failed provisioning."""
    outer = fake_vps(tmp_path)
    as_vps(outer).fail_supervisorctl_for(GATEWAY_PROGRAM_NAME)

    with pytest.raises(MachineTransferError) as raised:
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    assert SentToMachine.GATEWAY_RESTART in raised.value.sent


# The reverse tunnel, for a container whose agent reaches the gateway at its own loopback.
# CLEANUP: drop this section with the reverse tunnel; see the comment above
# ``CONTAINER_TUNNEL_KEY_FILENAME`` in ``remote/package.py``.


def test_extra_hosts_resolve_the_outer_host_only_by_its_own_mapping() -> None:
    assert _do_extra_hosts_resolve_outer_host((OUTER_HOST_EXTRA_HOST,))
    assert _do_extra_hosts_resolve_outer_host(("registry.internal:10.0.0.7", OUTER_HOST_EXTRA_HOST))
    # An older container has no extra hosts at all; some unrelated mapping does not count.
    assert not _do_extra_hosts_resolve_outer_host(())
    assert not _do_extra_hosts_resolve_outer_host(("registry.internal:10.0.0.7",))


def test_the_tunnel_decision_needs_a_read_that_looked_at_the_container(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    host_id = HostId.generate()
    state = read_remote_state(outer, RemoteStateRequest(), host_id)

    with pytest.raises(RemoteGatewayError, match="was not asked how its container was created"):
        _does_container_need_reverse_tunnel(outer, host_id, state)


def test_provision_remote_gateway_keeps_the_reverse_tunnel_for_a_container_without_the_mapping(
    tmp_path: Path,
) -> None:
    """A container created before the outer-host mapping still reaches the gateway at its own loopback.

    Its ``LATCHKEY_GATEWAY`` names ``127.0.0.1`` and neither that nor the
    missing ``--add-host`` can change for the life of the container, so the
    reverse tunnel is wired for it -- pointed at the bridge address the
    gateway binds.
    """
    outer = fake_vps(tmp_path, container_name="mngr-ws-old")
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    # The gateway itself is wired exactly as for a new container; then the
    # keypair is minted and authorized in this container, the target written
    # for the tunnel program, and both programs (re)started.
    assert vps.gateway_conf() == f"LK_GATEWAY_LISTEN_HOST='{DEFAULT_DOCKER_BRIDGE_ADDRESS}'\n"
    public_key = (vps.latchkey_dir / f"{CONTAINER_TUNNEL_KEY_FILENAME}.pub").read_text().strip()
    assert public_key in vps.container_authorized_keys("mngr-ws-old", "root")
    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='root'\nLK_CONTAINER_SSH_PORT='2222'\n"
    assert vps.supervisorctl_calls() == [f"restart {TUNNEL_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]


def test_provision_remote_gateway_keeps_a_wired_reverse_tunnel_for_a_container_with_the_mapping(
    tmp_path: Path,
) -> None:
    """A tunnel an older client wired is kept and re-pointed at the address the gateway binds.

    The container carries the mapping, but its agent's ``LATCHKEY_GATEWAY`` was
    decided by the client that created its host, which may name the loopback;
    the keypair that client minted for the tunnel is what says so, and the
    tunnel is never dropped.
    """
    outer = fake_vps(tmp_path, container_name="mngr-ws-kept")
    vps = as_vps(outer)
    vps.mint_tunnel_key()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    # The old keypair is what the container authorizes; nothing was re-minted.
    assert vps.tunnel_key() == "FAKE PRIVATE KEY earlier\n"
    assert "ssh-ed25519 FAKEearlier fake@vps" in vps.container_authorized_keys("mngr-ws-kept", "root")
    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='root'\nLK_CONTAINER_SSH_PORT='2222'\n"
    assert vps.supervisorctl_calls() == [f"restart {TUNNEL_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]


def test_a_changed_bridge_address_bounces_the_tunnel_with_the_gateway(tmp_path: Path) -> None:
    """The tunnel forwards to the address the gateway binds, so a change to it has to reach the running tunnel."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    _provision(outer, latchkey_directory, host_id)
    vps.docker_bridge_address = "172.18.0.1"

    _provision(outer, latchkey_directory, host_id)

    assert vps.gateway_conf() == "LK_GATEWAY_LISTEN_HOST='172.18.0.1'\n"
    assert vps.supervisorctl_calls()[2:] == [f"restart {TUNNEL_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]


def test_a_rewired_container_restarts_the_tunnel(tmp_path: Path) -> None:
    """The tunnel program is static; a changed target has to bounce it to take effect."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    _provision(outer, latchkey_directory, host_id)

    provision_remote_gateway(
        outer,
        host_id=host_id,
        container_ssh_user="agent",
        container_ssh_port=2223,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=vps.layout,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=None,
        doorway_source=DEFAULT_DOORWAY_SOURCE,
    )

    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='agent'\nLK_CONTAINER_SSH_PORT='2223'\n"
    assert vps.supervisorctl_calls()[2] == f"restart {TUNNEL_PROGRAM_NAME}"
    assert vps.container_authorized_keys("mngr-ws", "agent") != ""


def test_a_tunnel_that_does_not_come_up_at_once_is_left_to_supervisord(tmp_path: Path) -> None:
    """The tunnel's ssh may exit before it counts as started; supervisord retries it, so the pass still lands."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    vps.fail_supervisorctl_for(TUNNEL_PROGRAM_NAME)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='root'\nLK_CONTAINER_SSH_PORT='2222'\n"
    assert vps.supervisorctl_calls() == [f"restart {TUNNEL_PROGRAM_NAME}", f"restart {GATEWAY_PROGRAM_NAME}"]
    assert vps.secret(MACHINE_ENCRYPTION_KEY_FILENAME) is not None


# The machine's own encryption key.


def test_a_fresh_machine_gets_a_key_of_its_own(tmp_path: Path) -> None:
    """A machine's credentials are readable by that machine and the desktops managing it, not by every VPS."""
    outer = fake_vps(tmp_path)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert key is not None
    desktop_key = load_or_create_encryption_key(latchkey_directory).get_secret_value()
    assert key.get_secret_value() != desktop_key
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == key.get_secret_value()
    assert not as_vps(outer).has_received(desktop_key)


def test_the_key_the_machine_is_running_under_is_adopted_never_replaced(tmp_path: Path) -> None:
    """Another install may have provisioned the machine; its running key is adopted.

    Minting (or guessing) a key here instead would re-key the machine out from
    under the install that provisioned it, breaking the store both installs
    are supposed to share. The record here is only a mirror of the machine's
    key, so a stale one is corrected too.
    """
    outer = fake_vps(tmp_path)
    as_vps(outer).run_under_key("other-installs-key-7841\n")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    store_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id, SecretStr("stale-record-1189"))

    _provision(outer, latchkey_directory, host_id)

    recorded = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert recorded is not None and recorded.get_secret_value() == "other-installs-key-7841"
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == "other-installs-key-7841"


def test_a_machine_that_lost_its_key_is_handed_back_the_one_recorded_here(tmp_path: Path) -> None:
    """The record here is the key the machine's store is written under, so handing it back keeps the store readable."""
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]}, machine_permissions=_GRANTED_HERE)
    as_vps(outer).lose_key()
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    store_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id, SecretStr("machine-key-5518"))

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == "machine-key-5518"
    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}


def test_a_rebooted_legacy_machine_keeps_the_desktop_key_that_opens_its_store(tmp_path: Path) -> None:
    """A store the desktop key actually opens is our own legacy machine's, so the key is kept and the store stays readable."""
    latchkey_directory = _latchkey_directory(tmp_path)
    desktop_key = load_or_create_encryption_key(latchkey_directory)
    outer = fake_vps(tmp_path)
    as_vps(outer).hold({"slack": ["a@example.com"]}, key=desktop_key.get_secret_value())
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) == desktop_key
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == desktop_key.get_secret_value()
    # The store opened, so nothing was abandoned; the key was tried here, not on the machine.
    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}
    assert len([command for command in _latchkey_commands(as_vps(outer)) if "read-state" in command]) == 1
    assert as_vps(outer).latchkey_calls() == []


def test_a_store_nobody_present_can_read_is_abandoned_for_a_fresh_key(tmp_path: Path) -> None:
    """The machine lost the key its store is written under: signing in again is possible, reading the store is not."""
    latchkey_directory = _latchkey_directory(tmp_path)
    outer = fake_vps(tmp_path)
    as_vps(outer).hold({"slack": ["lost@example.com"]}, key="a-key-only-the-lost-computer-held")
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert key is not None
    # A fresh key of the machine's own -- neither the unreadable store's nor the desktop's.
    assert key.get_secret_value() != "a-key-only-the-lost-computer-held"
    desktop_key = load_or_create_encryption_key(latchkey_directory).get_secret_value()
    assert key.get_secret_value() != desktop_key
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == key.get_secret_value()
    # The unreadable store is gone rather than left to break the freshly-keyed gateway.
    assert CREDENTIALS_STORE_FILENAME not in as_vps(outer).latchkey_dir_entries()
    # The desktop's key was tried here and turned out not to be the machine's, so it never went there.
    assert not as_vps(outer).has_received(desktop_key)


def test_a_store_the_desktop_key_cannot_be_tried_against_is_kept(tmp_path: Path) -> None:
    """Only a key the store refuses reads as "nobody present can read it"; any other failure fails the pass.

    A store is abandoned when no key anyone holds opens it, so a store this
    computer merely failed to try (one it cannot parse, say) must never be
    taken for one.
    """
    latchkey_directory = _latchkey_directory(tmp_path)
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold({"slack": ["a@example.com"]}, key="a-key-only-the-lost-computer-held")
    (vps.latchkey_dir / CREDENTIALS_STORE_FILENAME).write_bytes(b"not a store this computer can parse")
    host_id = HostId.generate()

    with pytest.raises(RemoteGatewayError, match="Failed to try the desktop's key"):
        _provision(outer, latchkey_directory, host_id)

    assert CREDENTIALS_STORE_FILENAME in vps.latchkey_dir_entries()
    assert not any("apply-state" in command for command in _latchkey_commands(vps))
    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) is None


def test_the_store_travels_only_when_no_key_is_recorded_for_the_machine(tmp_path: Path) -> None:
    """With the machine's key recorded here, nothing is decided from the store, so the read leaves it on the machine."""
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]})
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    store_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id, SecretStr("machine-key-5518"))

    _provision(outer, latchkey_directory, host_id)

    read = next(command for command in _latchkey_commands(as_vps(outer)) if "read-state" in command)
    assert "include_credential_store" not in read


def test_a_decided_key_is_recorded_only_once_the_machine_has_taken_it(tmp_path: Path) -> None:
    """A pass that fails before its apply leaves no record, so the next pass decides afresh.

    The apply that hands a decided key over is also what removes a store
    nobody can read; a record written ahead of a failed apply would have the
    next pass hand the machine that key while its unreadable store stays.
    """
    latchkey_directory = _latchkey_directory(tmp_path)
    outer = fake_vps(tmp_path)
    as_vps(outer).hold({"slack": ["lost@example.com"]}, key="a-key-only-the-lost-computer-held")
    as_vps(outer).hold_config("not json")
    host_id = HostId.generate()

    with pytest.raises(RemoteGatewayError, match="Failed to update the latchkey config"):
        _provision(outer, latchkey_directory, host_id)

    assert stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id) is None
    assert CREDENTIALS_STORE_FILENAME in as_vps(outer).latchkey_dir_entries()

    as_vps(outer).hold_config("{}")
    _provision(outer, latchkey_directory, host_id)

    key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert key is not None
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == key.get_secret_value()
    assert CREDENTIALS_STORE_FILENAME not in as_vps(outer).latchkey_dir_entries()


def test_a_storeless_machine_an_older_build_provisioned_gets_a_key_of_its_own(tmp_path: Path) -> None:
    """With no store to try the desktop's key against, nothing says the machine is ours, so it never gets that key."""
    latchkey_directory = _latchkey_directory(tmp_path)
    outer = fake_vps(tmp_path, machine_permissions=_GRANTED_HERE)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert key is not None
    desktop_key = load_or_create_encryption_key(latchkey_directory).get_secret_value()
    assert key.get_secret_value() != desktop_key
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) == key.get_secret_value()
    assert not as_vps(outer).has_received(desktop_key)


# The machine's own gateway listen password.


def test_a_machine_nobody_has_provisioned_yet_takes_this_computers_password(tmp_path: Path) -> None:
    """A brand-new machine takes this computer's password: it is what its workspaces present."""
    outer = fake_vps(tmp_path)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).secret(MACHINE_GATEWAY_PASSWORD_FILENAME) == "desktop-password"


def test_provisioning_keeps_the_machines_password(tmp_path: Path) -> None:
    """Moving to another computer must not re-key the gateway its workspaces authenticate to.

    Another of the user's computers created this machine's workspaces, and
    their env file is fixed: writing this computer's own password here would
    answer every request they make with a 401.
    """
    outer = fake_vps(tmp_path)
    as_vps(outer).run_under(MACHINE_GATEWAY_PASSWORD_FILENAME, "other-computers-password\n")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).secret(MACHINE_GATEWAY_PASSWORD_FILENAME) == "other-computers-password"


def test_a_machine_an_earlier_build_left_without_its_password_is_handed_back_the_one_recorded_here(
    tmp_path: Path,
) -> None:
    """Such a build kept the machine's password in RAM, where a reboot wiped it, and recorded it here to hand back."""
    outer = fake_vps(tmp_path)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    record_path = machine_gateway_password_path(plugin_data_dir(latchkey_directory), host_id)
    record_path.parent.mkdir(parents=True)
    record_path.write_text("the-password-it-was-created-with\n")

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).secret(MACHINE_GATEWAY_PASSWORD_FILENAME) == "the-password-it-was-created-with"


# The gateway's config.


def test_provisioning_preserves_the_machines_existing_config(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config('{"settings": {"theme": "dark"}, "registeredServices": {"acme": {"baseApiUrl": "x"}}}')

    _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    config = json.loads(as_vps(outer).machine_config() or "{}")
    assert config["settings"]["theme"] == "dark"
    assert config["settings"]["hideBuiltinServices"] == ["notion", "google-chat"]
    assert config["registeredServices"]["acme"] == {"baseApiUrl": "x"}
    assert set(additional_service_registration_entries()) <= set(config["registeredServices"])


def test_provisioning_leaves_the_custom_services_of_this_computers_own_machine_here(tmp_path: Path) -> None:
    """A custom service is a connection on one machine: the ones registered here are this computer's, not the VPS's.

    Only this package's half of the config travels: the browser and keyring
    settings in this computer's file belong to this computer, and so do the
    services agents on it asked for.
    """
    latchkey_directory = _latchkey_directory(tmp_path)
    (latchkey_directory / CONFIG_FILENAME).write_text(
        json.dumps(
            {
                "browser": {"executablePath": "/Applications/Chromium.app", "source": "system"},
                "registeredServices": {
                    "custom_https_example_com": build_custom_service_registration("example.com", "https")
                },
            }
        )
    )
    outer = fake_vps(tmp_path)

    _provision(outer, latchkey_directory, HostId.generate())

    config = json.loads(as_vps(outer).machine_config() or "{}")
    assert "custom_https_example_com" not in config["registeredServices"]
    assert set(additional_service_registration_entries()) <= set(config["registeredServices"])
    assert "browser" not in config


def test_provisioning_adopts_the_custom_services_the_machine_registers(tmp_path: Path) -> None:
    """A machine another computer created connections on is read for them, like it is for its policy."""
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config(
        '{"registeredServices": {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}}}'
    )

    _provision(outer, latchkey_directory, host_id)

    store_dir = machine_store_dir(plugin_data_dir(latchkey_directory), host_id)
    assert custom_service_registration_entries(store_dir) == {
        "custom_https_example_com": {"baseApiUrl": "https://example.com/"}
    }
    config = json.loads(as_vps(outer).machine_config() or "{}")
    assert config["registeredServices"]["custom_https_example_com"] == {"baseApiUrl": "https://example.com/"}


def test_provisioning_raises_on_an_invalid_remote_config(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config("not json")

    with pytest.raises(RemoteGatewayError, match="Failed to update the latchkey config"):
        _provision(outer, _latchkey_directory(tmp_path), HostId.generate())

    # Nothing was applied to a machine whose config could not be merged.
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) is None


# Permission reconciliation.


def test_provisioning_seeds_a_machine_with_no_policy_from_the_local_file(tmp_path: Path) -> None:
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    write_raw_host_permissions(plugin_data_dir(latchkey_directory), host_id, _GRANTED_HERE)
    write_permissions_format_version(plugin_data_dir(latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    outer = fake_vps(tmp_path)

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_GRANTED_HERE)


def test_provisioning_seeds_a_machine_holding_only_the_rule_less_default_from_the_local_file(tmp_path: Path) -> None:
    """The deny-all default an earlier pass seeded is no policy: a later pass with a local file replaces it.

    This is the order a new remote workspace provisions in: the first pass
    runs before ``mngr create`` has returned the host id the local file is
    keyed by, so it seeds the default; the policy this computer then writes
    has to reach the machine, not be adopted away by the default.
    """
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    local_path = write_raw_host_permissions(plugin_data_dir(latchkey_directory), host_id, _GRANTED_HERE)
    write_permissions_format_version(plugin_data_dir(latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    outer = fake_vps(tmp_path, machine_permissions='{\n  "rules": []\n}')
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_GRANTED_HERE)
    assert local_path.read_text() == _GRANTED_HERE


def test_provisioning_adopts_the_policy_the_machine_holds(tmp_path: Path) -> None:
    """The machine's file is the rendezvous: it is how a second computer sees what the first granted.

    A local edit is deliberately *not* pushed by this pass -- it is pushed when
    it is made -- so a machine that already has a policy is only ever adopted
    from here, never written over by a stale local copy.
    """
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    local_path = write_raw_host_permissions(plugin_data_dir(latchkey_directory), host_id, _GRANTED_HERE)
    write_permissions_format_version(plugin_data_dir(latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    outer = fake_vps(tmp_path, machine_permissions=_GRANTED_ELSEWHERE)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    _provision(outer, latchkey_directory, host_id)

    assert local_path.read_text() == _GRANTED_ELSEWHERE
    assert as_vps(outer).machine_permissions() == _GRANTED_ELSEWHERE


def test_provisioning_leaves_an_unchanged_local_copy_untouched(tmp_path: Path) -> None:
    """Adopting an identical policy must not rewrite the local file (nothing to say, nothing to churn)."""
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    local_path = write_raw_host_permissions(plugin_data_dir(latchkey_directory), host_id, _GRANTED_HERE)
    write_permissions_format_version(plugin_data_dir(latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    modified_at_before = local_path.stat().st_mtime_ns
    outer = fake_vps(tmp_path, machine_permissions=_GRANTED_HERE)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    _provision(outer, latchkey_directory, host_id)

    assert local_path.stat().st_mtime_ns == modified_at_before


def test_provisioning_refuses_a_policy_it_cannot_read_rather_than_storing_it(tmp_path: Path) -> None:
    """A policy this build cannot parse must not replace one it can enforce."""
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    local_path = write_raw_host_permissions(plugin_data_dir(latchkey_directory), host_id, _GRANTED_HERE)
    outer = fake_vps(tmp_path, machine_permissions='{"rules": "not-a-list"}')

    with pytest.raises(RemoteGatewayError, match="cannot read"):
        _provision(outer, latchkey_directory, host_id)

    assert local_path.read_text() == _GRANTED_HERE


# The format of the machine's policy.


def test_the_default_seed_is_stamped_with_the_format_this_build_writes(tmp_path: Path) -> None:
    """A fresh machine's deny-all policy is this build's, so nothing has to migrate it later."""
    outer = fake_vps(tmp_path)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).machine_permissions() == '{"rules":[]}'
    assert as_vps(outer).machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_seeding_from_the_local_copy_carries_its_stamp(tmp_path: Path) -> None:
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    data_dir = plugin_data_dir(latchkey_directory)
    write_raw_host_permissions(data_dir, host_id, _GRANTED_HERE)
    write_permissions_format_version(data_dir, host_id, PermissionsFormatVersion(CURRENT_PERMISSIONS_FORMAT_VERSION))
    outer = fake_vps(tmp_path)

    _provision(outer, latchkey_directory, host_id)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_GRANTED_HERE)
    assert as_vps(outer).machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_provisioning_leaves_a_newer_builds_policy_on_the_machine_and_the_copy_here_as_it_was(tmp_path: Path) -> None:
    """A gateway has to be wired whichever build wrote its policy; the policy is not this build's to touch or to copy."""
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    data_dir = plugin_data_dir(latchkey_directory)
    write_raw_host_permissions(data_dir, host_id, _GRANTED_HERE)
    write_permissions_format_version(data_dir, host_id, PermissionsFormatVersion(CURRENT_PERMISSIONS_FORMAT_VERSION))
    outer = fake_vps(tmp_path, machine_permissions=_GRANTED_ELSEWHERE)
    newer_version = CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    as_vps(outer).hold_permissions_format_version(newer_version)

    with capture_loguru() as log:
        _provision(outer, latchkey_directory, host_id)

    assert f"format version {newer_version}, which this build cannot read" in log.getvalue()
    vps = as_vps(outer)
    assert vps.machine_permissions() == _GRANTED_ELSEWHERE
    assert vps.machine_permissions_format_version() == newer_version
    assert vps.supervisorctl_calls() == [f"restart {GATEWAY_PROGRAM_NAME}"]
    assert permissions_path_for_host(data_dir, host_id).read_text() == _GRANTED_HERE
    assert read_permissions_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert read_host_policy_format_version(data_dir, host_id) == newer_version
    assert host_policy_path_to_show(data_dir, host_id).read_text() == _GRANTED_ELSEWHERE


def test_provisioning_forgets_the_newer_format_once_the_machine_holds_a_policy_this_build_reads(
    tmp_path: Path,
) -> None:
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    data_dir = plugin_data_dir(latchkey_directory)
    outer = fake_vps(tmp_path, machine_permissions=_GRANTED_ELSEWHERE)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION + 1)
    _provision(outer, latchkey_directory, host_id)
    is_copied_while_newer = permissions_path_for_host(data_dir, host_id).exists()
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    _provision(outer, latchkey_directory, host_id)

    assert not is_copied_while_newer
    assert permissions_path_for_host(data_dir, host_id).read_text() == _GRANTED_ELSEWHERE
    assert read_host_policy_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert host_policy_path_to_show(data_dir, host_id) == permissions_path_for_host(data_dir, host_id)


# What a read answers about the container.


def test_a_read_asked_about_the_container_answers_how_it_was_created(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path, container_name="mngr-ws-2")
    host_id = HostId.generate()

    state = read_remote_state(outer, RemoteStateRequest(container_host_id=host_id), host_id)

    assert state.container_extra_hosts == (OUTER_HOST_EXTRA_HOST,)
    assert as_vps(outer).docker_calls() == [
        f"ps -a --filter label=com.imbue.mngr.host-id={host_id} --format {{{{.Names}}}}",
        "inspect -f {{json .HostConfig.ExtraHosts}} mngr-ws-2",
    ]

    # A container created with no mapping at all (docker prints ``null``), and one an earlier pass tunneled into.
    as_vps(outer).predate_outer_host_mapping()
    as_vps(outer).mint_tunnel_key()
    state_of_older = read_remote_state(outer, RemoteStateRequest(container_host_id=host_id), host_id)
    assert state_of_older.container_extra_hosts == ()
    assert state_of_older.has_container_tunnel_key is True


def test_a_read_asked_about_a_container_the_machine_lacks_fails(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path, container_name="")
    host_id = HostId.generate()

    with pytest.raises(RemoteGatewayError, match=f"no container labeled com.imbue.mngr.host-id={host_id}"):
        read_remote_state(outer, RemoteStateRequest(container_host_id=host_id), host_id)


# Announcing this computer to the machine.


def test_announcing_a_desktop_records_it_in_ram_and_refreshes_the_record(tmp_path: Path) -> None:
    """The record lands under the runtime directory, owner-only, and a repeat announcement is a newer file.

    Its age is what the gateway's extension reads as whether the desktop is
    still connected, so an unchanged record has to be written over all the
    same; a repaired tunnel's new port travels the same way.
    """
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)

    _announce(outer, _DEVICE_RECORD)

    record_name = f"{_DEVICE_RECORD.device_id}.json"
    assert vps.device_records() == {record_name: _DEVICE_RECORD.model_dump_json()}
    assert stat.S_IMODE(vps.device_record_path(record_name).stat().st_mode) == 0o600
    # The record is all the announcement leaves in RAM.
    assert vps.runtime_dir_entries() == []
    # The record carries the desktop's secrets, so the command that carried it stayed out of the logs.
    assert [entry.is_kept_out_of_logs for entry in vps.recorded] == [True]
    assert machine_command_lines(vps.recorded[0].command)[0].startswith(
        f"{REMOTE_COMMAND_NAME} {_ANNOUNCE_DEVICE_SUBCOMMAND}"
    )

    # An earlier announcement, and then a repeat carrying a repaired tunnel's port.
    aged_at = vps.device_record_path(record_name).stat().st_mtime - 600
    os.utime(vps.device_record_path(record_name), (aged_at, aged_at))
    repaired = _DEVICE_RECORD.model_copy_update(to_update(_DEVICE_RECORD.field_ref().port, 41999))
    _announce(outer, repaired)

    assert vps.device_records() == {record_name: repaired.model_dump_json()}
    assert vps.device_record_path(record_name).stat().st_mtime > aged_at + 300


def test_every_desktop_keeps_a_record_of_its_own(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path)
    other = DeviceRecord(
        device_id=DesktopDeviceId("desktop-7130"),
        hostname="other.example",
        port=41990,
        gateway_password="other-password",
        permissions_override="other-jwt",
    )

    _announce(outer, other)
    _announce(outer, _DEVICE_RECORD)

    assert as_vps(outer).device_records() == {
        f"{other.device_id}.json": other.model_dump_json(),
        f"{_DEVICE_RECORD.device_id}.json": _DEVICE_RECORD.model_dump_json(),
    }


@pytest.mark.parametrize("device_id", ["../escape", ".hidden", "with space", ""])
def test_the_machine_refuses_a_device_id_that_is_not_a_safe_file_name(tmp_path: Path, device_id: str) -> None:
    """The id names a file under the runtime directory, so the script holds it to safe characters itself."""
    outer = fake_vps(tmp_path)
    command = _remote_command(
        _ANNOUNCE_DEVICE_SUBCOMMAND,
        {
            "device_id": device_id.encode("utf-8"),
            "device_record_json": _DEVICE_RECORD.model_dump_json().encode("utf-8"),
        },
    )

    result = outer.execute_idempotent_command(command)

    assert not result.success
    assert "refusing a device id" in result.stderr
    assert as_vps(outer).device_records() == {}


# A machine that runs the doorway.


_AMD64_PACKAGE_FILENAME = doorway_test_package_filename("amd64")
# Where a pass uploads the package to, as the installer is told: quoted, since the version holds a ``~``.
_UPLOADED_AMD64_PACKAGE_PATH = f"/tmp/{_AMD64_PACKAGE_FILENAME}"
_INSTALL_FROM_UPLOADED_AMD64_PACKAGE = (
    "_dw_repository=release\n"
    "_dw_channel=stable\n"
    f"_dw_local_package='{_UPLOADED_AMD64_PACKAGE_PATH}'\n"
    f"_dw_local_package_version='{DOORWAY_TEST_PACKAGE_VERSION}'\n"
    "_dw_version=''\n" + DOORWAY_TEST_INSTALLER_SCRIPT
)


def _doorway_package(
    tmp_path: Path,
    # The architectures the build wrote a package for; none for what a packaged app ships.
    package_architectures: Sequence[str] = ("amd64",),
) -> DoorwayMachinePackage:
    return load_doorway_machine_package(
        write_doorway_package_directory(tmp_path / "doorway-package", package_architectures=package_architectures)
    )


def _provision_with_doorway_package(
    outer: OuterHostInterface,
    tmp_path: Path,
    latchkey_directory: Path,
    host_id: HostId,
    # What reads the package for the pass; a read of the one a build wrote under ``tmp_path`` when not given.
    load_doorway_package: Callable[[], DoorwayMachinePackage] | None = None,
    doorway_source: DoorwaySource = DEFAULT_DOORWAY_SOURCE,
) -> MachinePassOutcome | None:
    """Run a pass as a process that was given the doorway's package directory runs it."""
    return provision_remote_gateway(
        outer,
        host_id=host_id,
        container_ssh_user="root",
        container_ssh_port=2222,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=(
            load_doorway_package if load_doorway_package is not None else lambda: _doorway_package(tmp_path)
        ),
        doorway_source=doorway_source,
    )


def test_a_pass_uploads_and_installs_the_package_this_build_holds_for_the_machines_architecture(
    tmp_path: Path,
) -> None:
    """The package is uploaded and the doorway's own installer run with it, and the gateway's package is never built or sent."""
    outer, machine = scripted_outer(machine_generation=2)
    latchkey_directory = _latchkey_directory(tmp_path)

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, HostId.generate())

    assert [(entry.path, entry.content, entry.is_atomic) for entry in machine.written] == [
        (_UPLOADED_AMD64_PACKAGE_PATH, DOORWAY_TEST_PACKAGE_CONTENT, True)
    ]
    probe, install, read, apply = machine.recorded_commands()[:4]
    assert "addr show docker0" in probe
    assert "dpkg --print-architecture" in probe
    assert install == _INSTALL_FROM_UPLOADED_AMD64_PACKAGE
    assert machine_command_lines(read)[0] == f"{REMOTE_COMMAND_NAME} read-state"
    assert machine_command_lines(apply)[0] == f"{REMOTE_COMMAND_NAME} apply-state"
    # The upload comes before the installer that installs it.
    assert machine.events.index(f"write:{_UPLOADED_AMD64_PACKAGE_PATH}") < machine.events.index(f"run:{install}")


def test_every_pass_of_a_build_that_holds_a_package_uploads_and_installs_it(tmp_path: Path) -> None:
    """A developer's build reaches a machine with each pass, whatever the machine already runs."""
    outer, machine = scripted_outer(machine_generation=2)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)
    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    assert [entry.path for entry in machine.written] == [_UPLOADED_AMD64_PACKAGE_PATH] * 2
    assert machine.recorded_commands().count(_INSTALL_FROM_UPLOADED_AMD64_PACKAGE) == 2


def test_a_pass_picks_the_package_built_for_the_machines_architecture(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=2, debian_architecture="arm64")

    _provision_with_doorway_package(
        outer,
        tmp_path,
        _latchkey_directory(tmp_path),
        HostId.generate(),
        lambda: _doorway_package(tmp_path, package_architectures=("amd64", "arm64")),
    )

    arm64_path = f"/tmp/{doorway_test_package_filename('arm64')}"
    assert [entry.path for entry in machine.written] == [arm64_path]
    assert f"_dw_local_package='{arm64_path}'\n" in machine.recorded_commands()[1]


def test_a_pass_of_a_build_that_holds_no_package_sends_the_installer_and_no_package(tmp_path: Path) -> None:
    """What a packaged app ships: the installer takes the doorway from the repository, where the machine needs it."""
    outer, machine = scripted_outer(machine_generation=2)

    _provision_with_doorway_package(
        outer,
        tmp_path,
        _latchkey_directory(tmp_path),
        HostId.generate(),
        lambda: _doorway_package(tmp_path, package_architectures=()),
        DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.ALPHA),
    )

    assert machine.written == []
    probe, install, read, apply = machine.recorded_commands()[:4]
    assert "addr show docker0" in probe
    assert install == (
        "_dw_repository=dev\n_dw_channel=alpha\n_dw_local_package=''\n_dw_local_package_version=''\n_dw_version=''\n"
        + DOORWAY_TEST_INSTALLER_SCRIPT
    )
    assert machine_command_lines(read)[0] == f"{REMOTE_COMMAND_NAME} read-state"
    assert machine_command_lines(apply)[0] == f"{REMOTE_COMMAND_NAME} apply-state"


def test_a_build_that_holds_no_package_needs_no_architecture_of_the_machine(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=2, debian_architecture="")

    _provision_with_doorway_package(
        outer,
        tmp_path,
        _latchkey_directory(tmp_path),
        HostId.generate(),
        lambda: _doorway_package(tmp_path, package_architectures=()),
    )

    assert machine.recorded_commands()[1].startswith("_dw_repository=release\n_dw_channel=stable\n")


def test_a_pass_fails_on_a_machine_of_an_architecture_no_package_was_built_for(tmp_path: Path) -> None:
    """A build that holds a package means it to reach the machine, so nothing else is installed in its place."""
    outer, machine = scripted_outer(machine_generation=2, debian_architecture="arm64")

    with pytest.raises(
        RemoteGatewayError,
        match="no doorway package was built for arm64.* holds one for amd64 alone.*`just doorway-package amd64 arm64`",
    ):
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    # The probe that found the architecture, and nothing after it.
    assert len(machine.recorded_commands()) == 1
    assert machine.written == []


def test_a_pass_fails_on_a_machine_that_names_no_architecture_when_a_package_is_to_be_chosen(
    tmp_path: Path,
) -> None:
    outer, machine = scripted_outer(machine_generation=2, debian_architecture="")

    with pytest.raises(RemoteGatewayError, match="did not say which Debian architecture"):
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert len(machine.recorded_commands()) == 1
    assert machine.written == []


@pytest.mark.parametrize(
    ("source", "version", "uploaded_package", "expected_variable_lines"),
    [
        (
            DEFAULT_DOORWAY_SOURCE,
            None,
            None,
            [
                "_dw_repository=release",
                "_dw_channel=stable",
                "_dw_local_package=''",
                "_dw_local_package_version=''",
                "_dw_version=''",
            ],
        ),
        (
            DoorwaySource(repository=DoorwayRepository.RELEASE, channel=DoorwayChannel.ALPHA),
            DoorwayVersion("0.3.0"),
            None,
            [
                "_dw_repository=release",
                "_dw_channel=alpha",
                "_dw_local_package=''",
                "_dw_local_package_version=''",
                "_dw_version=0.3.0",
            ],
        ),
        (
            DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.BETA),
            None,
            UploadedDoorwayPackage(path=Path("/tmp/imbue-doorway_0.3.0_arm64.deb"), version="0.3.0"),
            [
                "_dw_repository=dev",
                "_dw_channel=beta",
                "_dw_local_package=/tmp/imbue-doorway_0.3.0_arm64.deb",
                "_dw_local_package_version=0.3.0",
                "_dw_version=''",
            ],
        ),
        (
            DEFAULT_DOORWAY_SOURCE,
            None,
            UploadedDoorwayPackage(
                path=Path("/tmp/a dir/it's; rm -rf $HOME/imbue-doorway_0.3.0~dev_amd64.deb"), version="0.3.0~dev"
            ),
            [
                "_dw_repository=release",
                "_dw_channel=stable",
                "_dw_local_package='/tmp/a dir/it'\"'\"'s; rm -rf $HOME/imbue-doorway_0.3.0~dev_amd64.deb'",
                "_dw_local_package_version='0.3.0~dev'",
                "_dw_version=''",
            ],
        ),
    ],
)
def test_the_install_command_sets_the_five_variables_the_installer_reads_and_then_carries_it(
    source: DoorwaySource,
    version: DoorwayVersion | None,
    uploaded_package: UploadedDoorwayPackage | None,
    expected_variable_lines: list[str],
) -> None:
    command = doorway_install_command(DOORWAY_TEST_INSTALLER_SCRIPT, source, version, uploaded_package)

    assert command == "\n".join(expected_variable_lines) + "\n" + DOORWAY_TEST_INSTALLER_SCRIPT


def test_what_the_install_command_carries_of_a_package_reaches_the_installer_as_it_was_given(tmp_path: Path) -> None:
    """The quoting holds under a real shell: the installer reads each as one word, with nothing expanded or run."""
    hostile_path = Path("/tmp/a dir/it's; touch planted $HOME/imbue-doorway_0.3.0~dev_amd64.deb")
    hostile_version = "0.3.0~dev'; touch planted-too $HOME"
    installer_that_prints_what_it_reads = (
        "printf '%s|%s|%s|%s|%s\\n' "
        '"$_dw_repository" "$_dw_channel" "$_dw_local_package" "$_dw_local_package_version" "$_dw_version"\n'
    )
    command = doorway_install_command(
        installer_that_prints_what_it_reads,
        DEFAULT_DOORWAY_SOURCE,
        DoorwayVersion("0.3.0"),
        UploadedDoorwayPackage(path=hostile_path, version=hostile_version),
    )

    working_directory = tmp_path / "working-directory"
    working_directory.mkdir()

    completed = subprocess.run(
        ["sh", "-c", command], cwd=working_directory, capture_output=True, text=True, check=True
    )

    assert completed.stdout == f"release|stable|{hostile_path}|{hostile_version}|0.3.0\n"
    assert list(working_directory.iterdir()) == []


def test_a_pass_on_a_machine_that_runs_the_doorway_looks_at_no_container_and_wires_no_tunnel(tmp_path: Path) -> None:
    """The container is looked at only to decide the reverse tunnel, which the doorway does not have."""
    outer, machine = scripted_outer(machine_generation=2)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    (read_document,) = documents_sent(machine.recorded_commands(), "read-state")
    assert "container_host_id" not in read_document
    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert not any(entry.startswith("tunnel_") for entry in apply_document)
    # Everything else a machine is handed is handed to this one too.
    assert apply_document["gateway_listen_host"] == DEFAULT_DOCKER_BRIDGE_ADDRESS.encode()
    assert apply_document["listen_password"] == _DESKTOP_PASSWORD.encode()
    assert apply_document["restart_gateway"] == b"1"
    assert {"encryption_key", "config_json", "permissions_json", "permissions_format_version"} <= set(apply_document)


def test_a_pass_adopts_the_key_a_doorway_created_for_its_machine(tmp_path: Path) -> None:
    """A doorway creates the key of a machine that held none, and this computer records it as any machine's."""
    machine_key = "a2V5LWEtZG9vcndheS1jcmVhdGVkLWZvci1pdHNlbGYtNzQ="
    read_answer = read_state_answer_stdout(Path("/root"), encryption_key=machine_key)
    outer, machine = scripted_outer(
        machine_generation=2,
        result_by_substring={"legacy/read-state": CommandResult(stdout=read_answer, stderr="", success=True)},
    )
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    recorded = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert recorded is not None and recorded.get_secret_value() == machine_key
    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert apply_document["encryption_key"] == machine_key.encode()
    assert "abandon_credential_store" not in apply_document


def test_a_pass_records_the_operations_a_doorway_names_and_still_hands_it_what_a_pass_hands_a_machine(
    tmp_path: Path,
) -> None:
    """What a pass installs is the pass's own, whichever operations the machine's doorway serves."""
    named_operations = (
        "credentials.add",
        "credentials.clear",
        "services.register",
        "services.remove",
        "devices.announce",
    )
    outer, machine = scripted_outer(machine_generation=2, named_operations=named_operations)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    assert operations_named_by_machine(plugin_data_dir(latchkey_directory), host_id) == frozenset(named_operations)
    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert {"encryption_key", "listen_password", "config_json", "gateway_listen_host"} <= set(apply_document)


_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY = (
    "snapshot",
    "credentials.add",
    "policy.grant",
    "policy.route",
    "requests",
    "requests.resolve",
    "devices.announce",
)


def test_a_pass_hands_a_machine_that_keeps_its_own_policy_what_it_lacks_to_run_and_no_policy_or_config(
    tmp_path: Path,
) -> None:
    """A machine that holds nothing yet is given a key and a password to run under, and the address to bind."""
    outer, machine = scripted_outer(
        machine_generation=2, named_operations=_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    data_dir = plugin_data_dir(latchkey_directory)
    local_policy_path = permissions_path_for_host(data_dir, host_id)
    local_policy_path.parent.mkdir(parents=True)
    local_policy_path.write_text(_GRANTED_HERE)

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert set(apply_document) == {"encryption_key", "listen_password", "gateway_listen_host", "restart_gateway"}
    assert apply_document["listen_password"] == _DESKTOP_PASSWORD.encode()
    recorded_key = stored_machine_encryption_key(data_dir, host_id)
    assert recorded_key is not None and recorded_key.get_secret_value().encode() == apply_document["encryption_key"]
    # The policy here is this computer's own: it seeds nothing on the machine, and nothing replaces it.
    assert local_policy_path.read_text() == _GRANTED_HERE


_KEY_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY = "a2V5LW9mLWEtbWFjaGluZS10aGF0LWtlZXBzLWl0cy1wb2xpY3k="


def _doorway_machine_that_keeps_its_own_policy(
    listen_password: str | None,
) -> tuple[OuterHostInterface, ScriptedOuter]:
    """A machine whose doorway keeps its policy, which runs under a key and says it listens under ``listen_password``.

    Its read answers the stamp of that policy and not the policy, as a doorway's does.
    """
    read_answer = read_state_answer_stdout(
        Path("/root"),
        encryption_key=_KEY_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY,
        operations=_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY,
        permissions_format_version=2,
        listen_password=listen_password,
    )
    return scripted_outer(
        machine_generation=2,
        result_by_substring={"legacy/read-state": CommandResult(stdout=read_answer, stderr="", success=True)},
    )


def test_a_pass_sends_a_machine_that_keeps_its_own_policy_only_its_address_once_it_holds_its_secrets(
    tmp_path: Path,
) -> None:
    outer, machine = _doorway_machine_that_keeps_its_own_policy(listen_password="a-password-the-machine-holds-7302")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id)

    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert set(apply_document) == {"gateway_listen_host", "restart_gateway"}
    assert apply_document["gateway_listen_host"] == DEFAULT_DOCKER_BRIDGE_ADDRESS.encode()
    recorded_key = stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    assert recorded_key is not None
    assert recorded_key.get_secret_value() == _KEY_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    assert not permissions_path_for_host(plugin_data_dir(latchkey_directory), host_id).exists()


def test_a_pass_sends_a_machine_that_keeps_its_own_policy_the_password_it_lacks_and_not_the_key_it_holds(
    tmp_path: Path,
) -> None:
    outer, machine = _doorway_machine_that_keeps_its_own_policy(listen_password=None)

    _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert set(apply_document) == {"listen_password", "gateway_listen_host", "restart_gateway"}
    assert apply_document["listen_password"] == _DESKTOP_PASSWORD.encode()


def test_a_pass_leaves_a_policy_this_computer_took_over_alone_on_a_machine_that_names_no_operation(
    tmp_path: Path,
) -> None:
    """A machine that stops naming the operation cannot have its policy copied over this computer's own."""
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]}, machine_permissions=_GRANTED_ELSEWHERE)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    as_vps(outer).run_under(MACHINE_GATEWAY_PASSWORD_FILENAME, "a-password-the-machine-already-holds-5519")
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    data_dir = plugin_data_dir(latchkey_directory)
    record_operations_named_by_machine(
        data_dir, host_id, frozenset(_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)
    )
    take_over_computer_policy(data_dir, host_id, _DEVICE_RECORD.device_id, None, ())
    policy_path = permissions_path_for_host(data_dir, host_id)
    policy_taken_over = policy_path.read_bytes()

    _provision(outer, latchkey_directory, host_id)

    assert operations_named_by_machine(data_dir, host_id) == frozenset()
    assert policy_path.read_bytes() == policy_taken_over
    assert as_vps(outer).machine_permissions() == _GRANTED_ELSEWHERE
    (apply_document,) = documents_sent(as_vps(outer).recorded_commands(), "apply-state")
    assert set(apply_document) == {"gateway_listen_host", "restart_gateway"}


def test_a_pass_on_a_machine_that_names_no_operation_records_none_over_what_an_earlier_read_named(
    tmp_path: Path,
) -> None:
    """A machine taken back to the package is found to be by the pass that installs it."""
    outer = fake_vps(tmp_path)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    record_operations_named_by_machine(plugin_data_dir(latchkey_directory), host_id, frozenset({"credentials.add"}))

    _provision(outer, latchkey_directory, host_id)

    assert operations_named_by_machine(plugin_data_dir(latchkey_directory), host_id) == frozenset()


def test_a_pass_ends_at_a_doorway_install_that_fails(tmp_path: Path) -> None:
    failed = CommandResult(stdout="", stderr="E: Unable to locate package nodejs", success=False)
    outer, machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": failed})

    with pytest.raises(
        RemoteGatewayError,
        match=f"Failed to install doorway package {re.escape(DOORWAY_TEST_PACKAGE_VERSION)} .* nodejs",
    ) as raised:
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    # A later pass would meet the same failure, so it is not the error a pass tries again quietly.
    assert not isinstance(raised.value, DoorwayRepositoryNotReadError)
    # The probe and the installer, and no document after them.
    assert len(machine.recorded_commands()) == 2


def test_an_install_that_failed_after_it_read_the_repository_is_no_repository_that_could_not_be_read(
    tmp_path: Path,
) -> None:
    """The installer says that it could not read the repository as the last line it prints, and only there."""
    failed = CommandResult(
        stdout=f"{OUTCOME_REPOSITORY_NOT_READ_MARKER}\nSetting up imbue-doorway\n",
        stderr="dpkg: error processing package imbue-doorway (--configure)",
        success=False,
    )
    outer, _machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": failed})

    with pytest.raises(RemoteGatewayError, match="dpkg: error processing package imbue-doorway") as raised:
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert not isinstance(raised.value, DoorwayRepositoryNotReadError)


def test_a_pass_that_ends_at_an_install_from_the_repository_says_which_repository_and_channel(
    tmp_path: Path,
) -> None:
    failed = CommandResult(stdout="", stderr="E: Unable to locate package imbue-doorway", success=False)
    outer, machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": failed})

    with pytest.raises(
        RemoteGatewayError,
        match="Failed to install doorway from the dev repository's beta channel on VPS vps-test: E: Unable to locate",
    ):
        _provision_with_doorway_package(
            outer,
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            lambda: _doorway_package(tmp_path, package_architectures=()),
            DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.BETA),
        )

    assert len(machine.recorded_commands()) == 2


def test_a_pass_that_ends_at_a_repository_the_machine_could_not_read_says_so_as_an_error_of_its_own(
    tmp_path: Path,
) -> None:
    """The next discovery cycle tries such a pass again, as it does one that met an outage."""
    unread = CommandResult(
        stdout=f"Err:1 https://apt.imbuepackages.com/doorway/release stable InRelease\n{OUTCOME_REPOSITORY_NOT_READ_MARKER}\n",
        stderr="the doorway's repository at https://apt.imbuepackages.com/doorway/release could not be read",
        success=False,
    )
    outer, machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": unread})

    with pytest.raises(DoorwayRepositoryNotReadError, match="could not be read"):
        _provision_with_doorway_package(
            outer,
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            lambda: _doorway_package(tmp_path, package_architectures=()),
            DEFAULT_DOORWAY_SOURCE,
        )

    assert len(machine.recorded_commands()) == 2


@pytest.mark.parametrize("is_repository_followed", [False, True])
def test_a_pass_warns_of_a_machine_its_install_left_following_no_repository(
    tmp_path: Path, is_repository_followed: bool
) -> None:
    """The install went on with the package that was uploaded, and the machine can update its doorway from nowhere."""
    note_lines = "" if is_repository_followed else f"{NOTE_REPOSITORY_NOT_FOLLOWED_MARKER}\n"
    installed = CommandResult(
        stdout=f"Get:1 a package\n{note_lines}Setting up imbue-doorway\n{OUTCOME_DONE_MARKER}\n",
        stderr="",
        success=True,
    )
    outer, machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": installed})

    with capture_loguru() as log:
        _provision_with_doorway_package(
            outer,
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            None,
            DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.STABLE),
        )

    is_warned = (
        "VPS vps-test follows no repository of the doorway: the dev repository holds no index" in log.getvalue()
    )
    assert is_warned is not is_repository_followed
    # The pass goes on either way: the machine runs the doorway that was installed.
    assert len(machine.recorded_commands()) > 2


def test_a_pass_ends_at_a_doorway_install_that_finds_the_machine_of_a_newer_generation(tmp_path: Path) -> None:
    newer = CommandResult(stdout=f"{OUTCOME_MACHINE_NEWER_MARKER}\n", stderr="", success=True)
    outer, machine = scripted_outer(machine_generation=2, result_by_substring={"_dw_local_package=": newer})

    with pytest.raises(MachineNewerError):
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert len(machine.recorded_commands()) == 2


def test_a_pass_refuses_a_machine_marked_as_a_generation_no_package_is_for(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=0)

    with pytest.raises(RemoteGatewayError, match="generation 0"):
        _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert machine.written == []


# Moving a machine between generations.


# The pass moves a machine of generation 1 to the doorway.


_INSTALL_FROM_THE_REPOSITORY = (
    "_dw_repository=release\n_dw_channel=stable\n_dw_local_package=''\n_dw_local_package_version=''\n_dw_version=''\n"
    + DOORWAY_TEST_INSTALLER_SCRIPT
)


def _subcommands_sent(commands: Sequence[str]) -> list[str]:
    """The machine subcommand each command carries, or what else it is, in order."""
    names: list[str] = []
    for command in commands:
        lines = machine_command_lines(command)
        if "addr show docker0" in command:
            names.append("probe")
        elif "dpkg -i" in command:
            names.append("install-gateway")
        elif command == machine_generation_write_command(DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file, 2):
            names.append("mark-2")
        elif command == _INSTALL_FROM_THE_REPOSITORY:
            names.append("install-doorway")
        elif lines and lines[0].startswith(f"{REMOTE_COMMAND_NAME} "):
            names.append(lines[0].removeprefix(f"{REMOTE_COMMAND_NAME} "))
        else:
            names.append("other")
    return names


def test_a_pass_that_holds_the_installer_moves_a_machine_whose_container_has_the_mapping_to_the_doorway(
    tmp_path: Path,
) -> None:
    """Once the generation 1 read has looked at the container, the machine is marked and installed from the repository in the same pass."""
    outer, machine = scripted_outer(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    outcome = _provision_with_doorway_package(
        outer,
        tmp_path,
        _latchkey_directory(tmp_path),
        HostId.generate(),
        lambda: _doorway_package(tmp_path, package_architectures=()),
    )

    assert outcome is MachinePassOutcome.DOORWAY
    assert machine.machine_generation == 2
    assert _subcommands_sent(machine.recorded_commands()) == [
        "probe",
        "install-gateway",
        "read-state",
        "mark-2",
        "install-doorway",
        "read-state",
        "apply-state",
    ]
    # The first read asked about the container, to decide the move; the doorway's did not.
    gateway_read, doorway_read = documents_sent(machine.recorded_commands(), "read-state")
    assert "container_host_id" in gateway_read
    assert "container_host_id" not in doorway_read
    (apply_document,) = documents_sent(machine.recorded_commands(), "apply-state")
    assert not any(entry.startswith("tunnel_") for entry in apply_document)
    # The gateway's package went up for the generation 1 install; the doorway came from the repository.
    assert [entry.path.endswith(".deb") for entry in machine.written] == [True]


@pytest.mark.parametrize("is_tunnel_key_minted", [False, True])
def test_a_pass_leaves_a_machine_whose_container_needs_the_tunnel_on_its_gateway_and_says_so(
    tmp_path: Path, is_tunnel_key_minted: bool
) -> None:
    """The doorway has no tunnel: such a machine is provisioned on generation 1 as before, and the outcome says why it stays."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    if is_tunnel_key_minted:
        vps.mint_tunnel_key()
    else:
        vps.predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)

    outcome = provision_remote_gateway(
        outer,
        host_id=HostId.generate(),
        container_ssh_user="root",
        container_ssh_port=2222,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=vps.layout,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=lambda: _doorway_package(tmp_path, package_architectures=()),
        doorway_source=DEFAULT_DOORWAY_SOURCE,
    )

    assert outcome is MachinePassOutcome.GATEWAY_FOR_TUNNEL
    # The fake machine acts an install out without its postinst, so a machine never marked holds no generation file.
    assert vps.recorded_generation() is None
    assert not any(DOORWAY_TEST_INSTALLER_SCRIPT in command for command in vps.recorded_commands())
    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='root'\nLK_CONTAINER_SSH_PORT='2222'\n"
    assert vps.gateway_conf() == f"LK_GATEWAY_LISTEN_HOST='{DEFAULT_DOCKER_BRIDGE_ADDRESS}'\n"


def test_a_machine_that_needs_the_tunnel_keeps_its_gateway_whatever_the_package_directory_holds(
    tmp_path: Path,
) -> None:
    """The tunnel alone decides, so a directory that cannot be read is neither read nor warned about for such a machine."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.predate_outer_host_mapping()
    package_directory_that_is_not_there = tmp_path / "no-package-here"

    with capture_loguru() as captured:
        outcome = provision_remote_gateway(
            outer,
            host_id=HostId.generate(),
            container_ssh_user="root",
            container_ssh_port=2222,
            latchkey=_desktop_latchkey(_latchkey_directory(tmp_path)),
            desktop_gateway_password=_DESKTOP_PASSWORD,
            package_layout=vps.layout,
            migration_context=MIGRATION_CONTEXT,
            load_doorway_package=lambda: load_doorway_machine_package(package_directory_that_is_not_there),
            doorway_source=DEFAULT_DOORWAY_SOURCE,
        )

    assert outcome is MachinePassOutcome.GATEWAY_FOR_TUNNEL
    assert vps.recorded_generation() is None
    assert "cannot be moved to the doorway" not in captured.getvalue()
    assert vps.tunnel_conf() == "LK_CONTAINER_SSH_USER='root'\nLK_CONTAINER_SSH_PORT='2222'\n"


def test_a_pass_that_holds_no_installer_moves_nothing(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    outcome = provision_remote_gateway(
        outer,
        host_id=HostId.generate(),
        container_ssh_user="root",
        container_ssh_port=2222,
        latchkey=_desktop_latchkey(_latchkey_directory(tmp_path)),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=MIGRATION_CONTEXT,
        load_doorway_package=None,
        doorway_source=DEFAULT_DOORWAY_SOURCE,
    )

    assert outcome is MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER
    assert machine.machine_generation == 1
    assert _subcommands_sent(machine.recorded_commands()) == ["probe", "install-gateway", "read-state", "apply-state"]


def test_a_pass_whose_doorway_install_fails_after_the_mark_leaves_the_machine_for_its_next_pass(
    tmp_path: Path,
) -> None:
    """The machine stays marked generation 2, and the next pass finds it so and installs the doorway again."""
    unread = CommandResult(stdout=f"{OUTCOME_REPOSITORY_NOT_READ_MARKER}\n", stderr="could not be read", success=False)
    outer, machine = scripted_outer(
        machine_generation=1,
        container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS,
        result_by_substring={"_dw_local_package=": unread},
    )
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()

    def load_package() -> DoorwayMachinePackage:
        return _doorway_package(tmp_path, package_architectures=())

    with pytest.raises(DoorwayRepositoryNotReadError, match="could not be read"):
        _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id, load_package)

    assert machine.machine_generation == 2
    assert _subcommands_sent(machine.recorded_commands()) == [
        "probe",
        "install-gateway",
        "read-state",
        "mark-2",
        "install-doorway",
    ]

    machine.result_by_substring.clear()
    machine.recorded.clear()
    outcome = _provision_with_doorway_package(outer, tmp_path, latchkey_directory, host_id, load_package)

    assert outcome is MachinePassOutcome.DOORWAY
    assert machine.machine_generation == 2
    assert _subcommands_sent(machine.recorded_commands()) == ["probe", "install-doorway", "read-state", "apply-state"]


def test_a_pass_that_finds_a_machine_on_the_doorway_says_so(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=2)

    outcome = _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert outcome is MachinePassOutcome.DOORWAY
    assert not any("generation.tmp" in command for command in machine.recorded_commands())


def test_a_pass_does_not_mark_a_machine_of_an_architecture_no_package_was_built_for(tmp_path: Path) -> None:
    """A machine this build holds no doorway for is not marked for software no pass of this build can give it.

    It is provisioned on generation 1 as before, with a warning: the build costs it its move and not its pass.
    """
    outer, machine = scripted_outer(
        machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS, debian_architecture="arm64"
    )

    with capture_loguru() as captured:
        outcome = _provision_with_doorway_package(outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate())

    assert outcome is MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER
    assert machine.machine_generation == 1
    assert _subcommands_sent(machine.recorded_commands()) == ["probe", "install-gateway", "read-state", "apply-state"]
    assert "no doorway package was built for arm64" in captured.getvalue()


def test_a_pass_on_a_host_of_this_computer_has_no_machine_to_say_anything_of(tmp_path: Path) -> None:
    outer = fake_vps(tmp_path, is_local=True)

    assert _provision(outer, _latchkey_directory(tmp_path), HostId.generate()) is None


def _set_generation(
    outer: OuterHostInterface,
    tmp_path: Path,
    latchkey_directory: Path,
    host_id: HostId,
    target_generation: int,
    is_doorway_package_given: bool,
    # The package the move is given; the one a build wrote under ``tmp_path`` when not given.
    doorway_package: DoorwayMachinePackage | None = None,
    doorway_source: DoorwaySource = DEFAULT_DOORWAY_SOURCE,
) -> None:
    if is_doorway_package_given and doorway_package is None:
        doorway_package = _doorway_package(tmp_path)
    set_machine_generation(
        outer,
        host_id=host_id,
        target_generation=target_generation,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=MIGRATION_CONTEXT,
        doorway_package=doorway_package if is_doorway_package_given else None,
        doorway_source=doorway_source,
    )


_MAPPED_CONTAINER_EXTRA_HOSTS = (f"{OUTER_HOST_HOSTNAME_IN_CONTAINER}:host-gateway",)


def test_moving_a_machine_to_the_doorway_marks_it_and_then_installs_what_it_is_marked_for(tmp_path: Path) -> None:
    """The machine is asked about its container, marked, and provisioned, in that order."""
    outer, machine = scripted_outer(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    _set_generation(
        outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=True
    )

    commands = machine.recorded_commands()
    assert "addr show docker0" in commands[0]
    assert machine_command_lines(commands[1])[0] == f"{REMOTE_COMMAND_NAME} read-state"
    assert commands[2] == machine_generation_write_command(DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file, 2)
    # The pass that follows finds the machine marked for the doorway, and installs that.
    assert "addr show docker0" in commands[3]
    assert commands[4] == _INSTALL_FROM_UPLOADED_AMD64_PACKAGE
    assert machine.machine_generation == 2
    assert [entry.path for entry in machine.written] == [_UPLOADED_AMD64_PACKAGE_PATH]
    # The first read asked about the container, to refuse a machine that needs the tunnel; the pass's did not.
    first_read, pass_read = documents_sent(machine.recorded_commands(), "read-state")
    assert "container_host_id" in first_read
    assert "container_host_id" not in pass_read


def test_moving_a_machine_to_the_doorway_installs_from_the_repository_and_channel_it_was_given(
    tmp_path: Path,
) -> None:
    outer, machine = scripted_outer(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    _set_generation(
        outer,
        tmp_path,
        _latchkey_directory(tmp_path),
        HostId.generate(),
        2,
        is_doorway_package_given=True,
        doorway_package=_doorway_package(tmp_path, package_architectures=()),
        doorway_source=DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.ALPHA),
    )

    assert machine.written == []
    assert machine.recorded_commands()[4] == (
        "_dw_repository=dev\n_dw_channel=alpha\n_dw_local_package=''\n_dw_local_package_version=''\n_dw_version=''\n"
        + DOORWAY_TEST_INSTALLER_SCRIPT
    )


def test_a_move_whose_install_fails_says_the_machine_was_left_marked_and_how_to_go_back(tmp_path: Path) -> None:
    unread = CommandResult(stdout=f"{OUTCOME_REPOSITORY_NOT_READ_MARKER}\n", stderr="could not be read", success=False)
    outer, machine = scripted_outer(
        machine_generation=1,
        container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS,
        result_by_substring={"_dw_local_package=": unread},
    )

    with pytest.raises(
        RemoteGatewayError,
        match=r"could not be read\. VPS vps-test is now marked as generation 2 \(it was 1\).* with generation 1 to go back",
    ) as raised:
        _set_generation(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=True
        )

    assert machine.machine_generation == 2
    # What the install failed on is still there to be read.
    assert isinstance(raised.value.__cause__, DoorwayRepositoryNotReadError)


def test_a_move_that_loses_the_machine_after_the_mark_says_the_machine_was_left_marked(tmp_path: Path) -> None:
    machine = MachineLostAtTheUpload(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    with pytest.raises(
        RemoteGatewayError,
        match=r"the session was closed\. VPS vps-test is now marked as generation 2 \(it was 1\).* to go back",
    ) as raised:
        _set_generation(
            cast(OuterHostInterface, machine),
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            2,
            is_doorway_package_given=True,
        )

    assert machine.machine_generation == 2
    assert isinstance(raised.value.__cause__, paramiko.SSHException)


def test_a_machine_of_an_architecture_no_package_was_built_for_is_not_moved_to_the_doorway(tmp_path: Path) -> None:
    outer, machine = scripted_outer(
        machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS, debian_architecture="arm64"
    )

    with pytest.raises(RemoteGatewayError, match="no doorway package was built for arm64"):
        _set_generation(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=True
        )

    # Refused before the mark, so the machine goes on running the package it has.
    assert machine.machine_generation == 1
    assert machine.written == []


def test_moving_a_machine_back_marks_it_and_installs_the_gateways_package(tmp_path: Path) -> None:
    """The support command: the machine is marked as generation 1 and the pass installs what that names."""
    outer, machine = scripted_outer(machine_generation=2, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    _set_generation(
        outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 1, is_doorway_package_given=False
    )

    commands = machine.recorded_commands()
    assert "addr show docker0" in commands[0]
    # The machine's own files say whether its doorway rewrote its policy, so its doorway is asked nothing.
    assert commands[1] == machine_policy_stamp_command()
    assert commands[2] == machine_generation_write_command(DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file, 1)
    assert "addr show docker0" in commands[3]
    bootstrap = commands[4]
    assert bootstrap.index("dpkg --purge 'imbue-doorway'") < bootstrap.index("dpkg -i")
    assert machine.machine_generation == 1
    assert [Path(entry.path).name.split("_")[0] for entry in machine.written] == ["mngr-latchkey"]


def test_moving_a_machine_back_leaves_it_on_the_gateway_whatever_doorway_package_the_command_holds(
    tmp_path: Path,
) -> None:
    """The command's own pass is given no installer for a move back, or it would move the machine straight back."""
    outer, machine = scripted_outer(machine_generation=2, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    _set_generation(
        outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 1, is_doorway_package_given=True
    )

    assert machine.machine_generation == 1
    commands = machine.recorded_commands()
    assert machine_generation_write_command(DEFAULT_REMOTE_PACKAGE_LAYOUT.generation_file, 2) not in commands
    assert not any(DOORWAY_TEST_INSTALLER_SCRIPT in command for command in commands)
    assert [Path(entry.path).name.split("_")[0] for entry in machine.written] == ["mngr-latchkey"]


def _move_fake_machine_back_to_the_gateways_package(outer: OuterHostInterface, latchkey_directory: Path) -> None:
    set_machine_generation(
        outer,
        host_id=HostId.generate(),
        target_generation=1,
        latchkey=_desktop_latchkey(latchkey_directory),
        desktop_gateway_password=_DESKTOP_PASSWORD,
        package_layout=as_vps(outer).layout,
        migration_context=MIGRATION_CONTEXT,
        doorway_package=None,
        doorway_source=DEFAULT_DOORWAY_SOURCE,
    )


def test_a_machine_whose_doorway_rewrote_its_policy_is_not_moved_back(tmp_path: Path) -> None:
    """The package's side would adopt a policy that lets every agent call what a computer answers."""
    policy = json.dumps({"rules": [{"slack-api": ["any"]}]})
    outer = fake_vps(tmp_path, machine_permissions=policy)
    vps = as_vps(outer)
    vps.hold_generation("2\n")
    vps.hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION + 1)
    uploads_before = len(vps.written)

    with pytest.raises(RemoteGatewayError, match="has rewritten the policy"):
        _move_fake_machine_back_to_the_gateways_package(outer, _latchkey_directory(tmp_path))

    assert vps.recorded_generation() == "2\n"
    assert len(vps.written) == uploads_before
    assert vps.machine_permissions() == policy


@pytest.mark.parametrize("policy", [None, json.dumps({"rules": [{"slack-api": ["any"]}]})])
def test_a_machine_whose_policy_was_never_rewritten_may_be_moved_back_without_its_doorway_answering(
    tmp_path: Path, policy: str | None
) -> None:
    """A doorway that was never installed, or does not start, has rewritten nothing, and nothing asks it."""
    outer = fake_vps(tmp_path, machine_permissions=policy)
    vps = as_vps(outer)
    vps.hold_generation("2\n")
    if policy is not None:
        vps.hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    _refuse_machine_whose_doorway_rewrote_its_policy(outer, HostId.generate())

    assert vps.recorded_commands() == [machine_policy_stamp_command()]
    assert vps.curl_calls() == []


def test_moving_a_machine_to_the_generation_it_is_of_provisions_it_without_marking_it(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=2)

    _set_generation(
        outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=True
    )

    assert not any("generation.tmp" in command for command in machine.recorded_commands())
    assert [entry.path for entry in machine.written] == [_UPLOADED_AMD64_PACKAGE_PATH]


@pytest.mark.parametrize("is_tunnel_key_minted", [False, True])
def test_a_machine_that_needs_the_reverse_tunnel_is_not_moved_to_the_doorway(
    tmp_path: Path, is_tunnel_key_minted: bool
) -> None:
    """The doorway has no tunnel: a container without the mapping, or one an older client tunneled into, keeps its software."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    latchkey_directory = _latchkey_directory(tmp_path)
    host_id = HostId.generate()
    _provision(outer, latchkey_directory, host_id)
    if is_tunnel_key_minted:
        vps.mint_tunnel_key()
    else:
        vps.predate_outer_host_mapping()
    uploads_before = len(vps.written)

    with pytest.raises(RemoteGatewayError, match="which the doorway does not have"):
        set_machine_generation(
            outer,
            host_id=host_id,
            target_generation=2,
            latchkey=_desktop_latchkey(latchkey_directory),
            desktop_gateway_password=_DESKTOP_PASSWORD,
            package_layout=vps.layout,
            migration_context=MIGRATION_CONTEXT,
            doorway_package=_doorway_package(tmp_path),
            doorway_source=DEFAULT_DOORWAY_SOURCE,
        )

    # The fake machine acts an install out without its postinst, so it holds no generation file at all.
    assert vps.recorded_generation() is None
    assert len(vps.written) == uploads_before


def test_a_doorway_package_that_can_no_longer_be_read_fails_the_pass_before_anything_is_uploaded(
    tmp_path: Path,
) -> None:
    outer, machine = scripted_outer(machine_generation=2)
    package = _doorway_package(tmp_path)
    package.local_package_by_architecture[DebianArchitecture("amd64")].path.unlink()

    with pytest.raises(RemoteGatewayError, match="Failed to read the doorway package"):
        _provision_with_doorway_package(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), lambda: package
        )

    assert machine.written == []


def test_a_doorway_package_that_cannot_be_read_fails_only_the_pass_of_a_machine_that_runs_the_doorway(
    tmp_path: Path,
) -> None:
    """A machine on the gateway runs it whatever the directory holds, so a broken directory costs it only its move, with a warning."""
    package_directory_that_is_not_there = tmp_path / "no-package-here"
    gateway_outer, gateway_machine = scripted_outer(
        machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS
    )
    doorway_outer, doorway_machine = scripted_outer(machine_generation=2)
    gateway_desktop_directory = tmp_path / "gateway-desktop"
    doorway_desktop_directory = tmp_path / "doorway-desktop"
    gateway_desktop_directory.mkdir()
    doorway_desktop_directory.mkdir()

    with capture_loguru() as captured:
        outcome = _provision_with_doorway_package(
            gateway_outer,
            tmp_path,
            _latchkey_directory(gateway_desktop_directory),
            HostId.generate(),
            lambda: load_doorway_machine_package(package_directory_that_is_not_there),
        )
    assert outcome is MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER
    assert gateway_machine.machine_generation == 1
    assert "cannot be moved to the doorway" in captured.getvalue()
    with pytest.raises(DoorwayPackageError, match="manifest"):
        _provision_with_doorway_package(
            doorway_outer,
            tmp_path,
            _latchkey_directory(doorway_desktop_directory),
            HostId.generate(),
            lambda: load_doorway_machine_package(package_directory_that_is_not_there),
        )

    assert any(
        machine_command_lines(command)[:1] == [f"{REMOTE_COMMAND_NAME} apply-state"]
        for command in gateway_machine.recorded_commands()
    )
    # The probe that found the generation, and nothing after it.
    assert len(doorway_machine.recorded_commands()) == 1
    assert doorway_machine.written == []


def test_a_machine_that_cannot_be_marked_fails_the_move_before_any_pass(tmp_path: Path) -> None:
    outer, machine = scripted_outer(
        machine_generation=2,
        result_by_substring={
            "generation.tmp": CommandResult(stdout="", stderr="mv: Read-only file system\n", success=False)
        },
    )

    with pytest.raises(
        RemoteGatewayError, match="Failed to mark VPS vps-test as generation 1: mv: Read-only file system"
    ):
        _set_generation(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 1, is_doorway_package_given=False
        )

    assert machine.machine_generation == 2
    assert machine.written == []


def test_a_machine_lost_while_it_is_marked_fails_the_move_before_any_pass(tmp_path: Path) -> None:
    machine = MachineLostAtTheMark(machine_generation=2)

    with pytest.raises(
        RemoteGatewayError, match="Failed to mark VPS vps-test as generation 1: the session was closed"
    ):
        _set_generation(
            cast(OuterHostInterface, machine),
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            1,
            is_doorway_package_given=False,
        )

    assert machine.machine_generation == 2
    assert machine.written == []


def test_moving_a_machine_to_the_doorway_needs_the_doorways_package(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=1, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS)

    with pytest.raises(RemoteGatewayError, match="needs the doorway's package"):
        _set_generation(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=False
        )

    assert machine.machine_generation == 1
    assert len(machine.recorded_commands()) == 0


@pytest.mark.parametrize("target_generation", [0, 3])
def test_a_machine_is_not_moved_to_a_generation_this_build_does_not_drive(
    tmp_path: Path, target_generation: int
) -> None:
    outer, machine = scripted_outer(machine_generation=1)

    with pytest.raises(RemoteGatewayError, match="is not one this build drives"):
        _set_generation(
            outer,
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            target_generation,
            is_doorway_package_given=True,
        )

    assert machine.recorded_commands() == []


@pytest.mark.parametrize(
    ("machine_generation", "expected_error", "expected_message"),
    [
        (0, RemoteGatewayError, "marked as generation 0, which this build does not know"),
        (3, MachineNewerError, "newer"),
    ],
)
@pytest.mark.parametrize("target_generation", [1, 2])
def test_a_machine_of_a_generation_this_build_does_not_know_is_not_moved(
    tmp_path: Path,
    machine_generation: int,
    expected_error: type[RemoteGatewayError],
    expected_message: str,
    target_generation: int,
) -> None:
    """Only the command that found the generation is sent: the machine is neither read, marked nor provisioned."""
    outer, machine = scripted_outer(
        machine_generation=machine_generation, container_extra_hosts=_MAPPED_CONTAINER_EXTRA_HOSTS
    )

    with pytest.raises(expected_error, match=expected_message):
        _set_generation(
            outer,
            tmp_path,
            _latchkey_directory(tmp_path),
            HostId.generate(),
            target_generation,
            is_doorway_package_given=True,
        )

    assert machine.machine_generation == machine_generation
    assert len(machine.recorded_commands()) == 1
    assert machine.written == []


def test_a_host_on_this_computer_has_no_machine_to_move(tmp_path: Path) -> None:
    outer, machine = scripted_outer(is_local=True)

    with pytest.raises(RemoteGatewayError, match="runs on this computer"):
        _set_generation(
            outer, tmp_path, _latchkey_directory(tmp_path), HostId.generate(), 2, is_doorway_package_given=True
        )

    assert machine.recorded_commands() == []


def test_a_pass_that_cannot_say_how_to_reach_a_container_fails_on_a_machine_that_needs_the_tunnel(
    tmp_path: Path,
) -> None:
    """Only the forward's own pass knows the container's sshd, so a pass run by hand cannot wire the tunnel."""
    outer = fake_vps(tmp_path)
    as_vps(outer).predate_outer_host_mapping()
    latchkey_directory = _latchkey_directory(tmp_path)

    with pytest.raises(RemoteGatewayError, match="only the pass of a running"):
        provision_remote_gateway(
            outer,
            host_id=HostId.generate(),
            container_ssh_user=None,
            container_ssh_port=None,
            latchkey=_desktop_latchkey(latchkey_directory),
            desktop_gateway_password=_DESKTOP_PASSWORD,
            package_layout=as_vps(outer).layout,
            migration_context=MIGRATION_CONTEXT,
            load_doorway_package=None,
            doorway_source=DEFAULT_DOORWAY_SOURCE,
        )


def _install_on_new_machine(
    outer: OuterHostInterface,
    tmp_path: Path,
    host_id: HostId,
    # The architectures the build wrote a package for; none for what a packaged app ships.
    package_architectures: Sequence[str] = ("amd64",),
    source: DoorwaySource = DEFAULT_DOORWAY_SOURCE,
    version: DoorwayVersion | None = None,
) -> None:
    install_doorway_on_new_machine(
        outer,
        host_id,
        DEFAULT_REMOTE_PACKAGE_LAYOUT.artifact_dir,
        _doorway_package(tmp_path, package_architectures),
        source,
        version,
    )


def test_a_new_machine_is_marked_then_installed_then_sent_the_address_its_doorway_binds(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=1)

    _install_on_new_machine(outer, tmp_path, HostId.generate())

    probe, mark, install, apply = machine.recorded_commands()
    assert "addr show docker0" in probe
    assert mark == doorway_machine_marking_command()
    assert machine.machine_generation == 2
    assert install == _INSTALL_FROM_UPLOADED_AMD64_PACKAGE
    assert machine_command_lines(apply)[0] == f"{REMOTE_COMMAND_NAME} apply-state"
    assert [(entry.path, entry.content, entry.is_atomic) for entry in machine.written] == [
        (_UPLOADED_AMD64_PACKAGE_PATH, DOORWAY_TEST_PACKAGE_CONTENT, True)
    ]
    assert machine.events.index(f"run:{mark}") < machine.events.index(f"write:{_UPLOADED_AMD64_PACKAGE_PATH}")
    assert machine.events.index(f"write:{_UPLOADED_AMD64_PACKAGE_PATH}") < machine.events.index(f"run:{install}")


def test_a_new_machine_asked_for_a_release_beside_a_package_this_build_holds_is_left_as_it_was(tmp_path: Path) -> None:
    """The installer takes a release or an uploaded package, not both, so the pair is refused before the mark."""
    outer, machine = scripted_outer(machine_generation=1)

    with pytest.raises(RemoteGatewayError, match="takes one or the other"):
        _install_on_new_machine(outer, tmp_path, HostId.generate(), version=DoorwayVersion("0.1.0"))

    assert machine.machine_generation == 1
    assert machine.written == []
    (probe,) = machine.recorded_commands()
    assert "addr show docker0" in probe


def test_a_new_machine_is_installed_from_the_channel_it_is_given_when_the_build_holds_no_package(
    tmp_path: Path,
) -> None:
    """A bake that is handed a directory with no package installs the channel's version from the tier's repository."""
    outer, machine = scripted_outer(machine_generation=1)

    _install_on_new_machine(
        outer,
        tmp_path,
        HostId.generate(),
        package_architectures=(),
        source=DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.BETA),
    )

    probe, mark, install, apply = machine.recorded_commands()
    assert mark == doorway_machine_marking_command()
    assert install == (
        "_dw_repository=dev\n_dw_channel=beta\n_dw_local_package=''\n_dw_local_package_version=''\n_dw_version=''\n"
        + DOORWAY_TEST_INSTALLER_SCRIPT
    )
    assert machine_command_lines(apply)[0] == f"{REMOTE_COMMAND_NAME} apply-state"
    assert machine.written == []


def test_a_new_machine_is_installed_at_the_release_it_is_given_from_the_suite_it_is_given(tmp_path: Path) -> None:
    """A bake on a tier that follows the release repository names the release its template names, read from alpha."""
    outer, machine = scripted_outer(machine_generation=1)

    _install_on_new_machine(
        outer,
        tmp_path,
        HostId.generate(),
        package_architectures=(),
        source=DoorwaySource(repository=DoorwayRepository.RELEASE, channel=DoorwayChannel.ALPHA),
        version=DoorwayVersion("0.1.0"),
    )

    _probe, mark, install, _apply = machine.recorded_commands()
    assert mark == doorway_machine_marking_command()
    assert install == (
        "_dw_repository=release\n_dw_channel=alpha\n_dw_local_package=''\n_dw_local_package_version=''\n"
        "_dw_version=0.1.0\n" + DOORWAY_TEST_INSTALLER_SCRIPT
    )
    assert machine.written == []


def test_a_new_machine_asked_for_a_release_its_suite_does_not_list_fails_as_an_error_of_its_own(
    tmp_path: Path,
) -> None:
    """The installer's own outcome line names the refusal, which nothing but a release and a promotion fixes."""
    not_listed = CommandResult(
        stdout=f"E: Version '0.9.0' for 'imbue-doorway' was not found\n{OUTCOME_VERSION_NOT_LISTED_MARKER}\n",
        stderr="",
        success=False,
    )
    outer, machine = scripted_outer(machine_generation=1, result_by_substring={"_dw_version=0.9.0": not_listed})

    with pytest.raises(
        DoorwayVersionNotListedError, match="doorway 0.9.0 from the release repository's alpha channel"
    ):
        _install_on_new_machine(
            outer,
            tmp_path,
            HostId.generate(),
            package_architectures=(),
            source=DoorwaySource(repository=DoorwayRepository.RELEASE, channel=DoorwayChannel.ALPHA),
            version=DoorwayVersion("0.9.0"),
        )

    # The mark and the installer, and nothing after an install that refused.
    assert len(machine.recorded_commands()) == 3
    assert documents_sent(machine.recorded_commands()) == []


def test_a_new_machine_of_an_architecture_no_package_was_built_for_is_neither_marked_nor_installed_on(
    tmp_path: Path,
) -> None:
    outer, machine = scripted_outer(machine_generation=1, debian_architecture="arm64")

    with pytest.raises(RemoteGatewayError, match="no doorway package was built for arm64"):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    # The probe alone: no mark, no upload and no installer.
    assert len(machine.recorded_commands()) == 1
    assert machine.machine_generation == 1
    assert machine.written == []


def test_a_new_machine_is_sent_its_address_and_no_key_no_password_and_no_restart(tmp_path: Path) -> None:
    """A doorway that holds no password serves no agents, and fails an update that asks it to restart into that."""
    outer, machine = scripted_outer(machine_generation=1, docker_bridge_address="172.29.0.1")

    _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert documents_sent(machine.recorded_commands()) == [{"gateway_listen_host": b"172.29.0.1"}]


def test_a_new_machine_whose_software_is_of_a_newer_generation_keeps_its_mark(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=3)

    with pytest.raises(MachineNewerError):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert machine.machine_generation == 3
    assert len(machine.recorded_commands()) == 1
    assert machine.written == []


def test_a_new_machine_with_no_docker_bridge_is_neither_marked_nor_installed_on(tmp_path: Path) -> None:
    outer, machine = scripted_outer(machine_generation=1, docker_bridge_address="")

    with pytest.raises(RemoteGatewayError, match="Refusing to bind the latchkey gateway"):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert machine.machine_generation == 1
    assert machine.written == []


def test_a_new_machine_that_cannot_be_marked_is_sent_no_package(tmp_path: Path) -> None:
    refused = CommandResult(stdout="", stderr="mkdir: cannot create directory: Read-only file system", success=False)
    outer, machine = scripted_outer(machine_generation=1, result_by_substring={"generation.tmp": refused})

    with pytest.raises(RemoteGatewayError, match="Failed to mark VPS vps-test as generation 2: mkdir: cannot create"):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert machine.written == []
    assert len(machine.recorded_commands()) == 2


def test_a_new_machine_lost_at_the_mark_fails_as_a_machine_that_cannot_be_marked(tmp_path: Path) -> None:
    machine = MachineLostAtTheMark(machine_generation=1)

    with pytest.raises(
        RemoteGatewayError, match="Failed to mark VPS vps-test as generation 2: the session was closed"
    ):
        _install_on_new_machine(cast(OuterHostInterface, machine), tmp_path, HostId.generate())

    assert machine.written == []


def test_a_new_machine_whose_install_fails_is_sent_no_address(tmp_path: Path) -> None:
    failed = CommandResult(stdout="", stderr="E: Unable to locate package nodejs", success=False)
    outer, machine = scripted_outer(machine_generation=1, result_by_substring={"_dw_local_package=": failed})

    with pytest.raises(
        RemoteGatewayError,
        match=f"Failed to install doorway package {re.escape(DOORWAY_TEST_PACKAGE_VERSION)} .* nodejs",
    ):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert documents_sent(machine.recorded_commands()) == []


def test_a_new_machine_that_does_not_take_its_address_fails_the_install(tmp_path: Path) -> None:
    refused = CommandResult(stdout="", stderr="curl: (7) Couldn't connect to server", success=False)
    outer, machine = scripted_outer(machine_generation=1, result_by_substring={"legacy/apply-state": refused})
    host_id = HostId.generate()

    with pytest.raises(MachineTransferError, match="Couldn't connect to server") as raised:
        _install_on_new_machine(outer, tmp_path, host_id)

    assert raised.value.host_id == host_id
    assert raised.value.sent == frozenset({SentToMachine.GATEWAY_LISTEN_HOST})


def test_a_machine_on_this_computer_gets_no_doorway_installed(tmp_path: Path) -> None:
    outer, machine = scripted_outer(is_local=True)

    with pytest.raises(RemoteGatewayError, match="runs on this computer"):
        _install_on_new_machine(outer, tmp_path, HostId.generate())

    assert machine.recorded_commands() == []
    assert machine.written == []
