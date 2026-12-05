"""Provision the latchkey gateway on a remote VPS.

Agents on a remote host get the gateway managed here, while agents on a local
host reach the desktop gateway directly. The VPS gateway handles third-party
calls itself and forwards the desktop-owned endpoint families back to the desktop.

The VPS-resident gateway binds the VPS's docker bridge address, which the
agent's container reaches by the constant name ``host.docker.internal``: the
VPS provider creates every container with the matching ``--add-host`` mapping,
and the agent's ``LATCHKEY_GATEWAY`` names that host. Nothing bridges the two;
the docker bridge is the route, and the nftables policy the package loads
before the gateway starts keeps it the only route (see
:mod:`imbue.mngr_latchkey.docker_bridge`).

An agent whose ``LATCHKEY_GATEWAY`` names its own ``127.0.0.1`` instead still
reaches the gateway over a VPS->container reverse SSH tunnel the package runs
as a second ``supervisord`` program. That is every agent in a container
created without the mapping, and every agent whose host was created by an
older client while its container already carried the mapping. Provisioning
recognizes the first kind by the missing ``--add-host`` mapping and the second
by the tunnel keypair that client had minted, so a tunnel once wired is never
dropped (only re-pointed at the address the gateway binds) and none is ever
wired for a container that resolves the outer host (see
:func:`_does_container_need_reverse_tunnel`).

Everything the machine needs, other than its data, is one Debian package
(:mod:`imbue.mngr_latchkey.remote.package`), so a provisioning pass is five
remote operations however much it has to set right: resolve the docker
bridge address, upload the package, run the
bootstrap that installs it (its ``postinst`` installs the pinned latchkey CLI,
loads the policy that fences the gateway's port off every other interface,
registers the gateway and the reverse tunnel as ``supervisord`` programs, and
scrubs what the ad-hoc provisioning left on a machine it set up; the bootstrap
then removes the owner-exec daemon an earlier build left there), read what
the machine holds
(``mngr-latchkey read-state``, which also inspects how the agent's container
was created), and hand it what it should hold (``mngr-latchkey apply-state``):
the secrets its gateway runs under, the address it binds, its config, the
policy to seed a fresh machine with, and -- only for a container that needs it
-- the container to tunnel into. Which secrets those are is decided here, from
what the read found: the machine's own key and listen password are adopted
from a machine already running under them. (What its forwarding extension
presents to this computer is not provisioning's business: each connected
desktop announces its own pair, on every discovery cycle, with
:func:`imbue.mngr_latchkey.remote._machine.announce_device` or, where the
machine's doorway names the operation, with
:func:`imbue.mngr_latchkey.remote.doorway_owner.announce_device_by_operation`.)
A machine holding a store that neither it nor this computer knows the key to has the
desktop's key tried against that store before the store is given up on; the
read hands the store over whenever this computer has no key recorded for the
machine, and the key is tried here, so that costs no extra operation and the
desktop's key reaches the machine only once it is known to be the machine's
own.

The machine keeps its own secrets -- the key its credential store is encrypted
with and its gateway's listen password -- in its latchkey directory, on its
disk beside that store. ``supervisord`` therefore brings the gateway back after
a crash and after a reboot alike, with none of the user's computers online.
The directory is root's on the VPS and is not mounted into the agent's
container, so the agents cannot read it; anyone who can read the VPS's disk (a
snapshot of it, a stopped machine's image) can read the credentials on it. A
machine that lost its key is handed back the copy this computer recorded, when
it has one; otherwise its store is given up and it starts again under a fresh
key (see :func:`_resolve_machine_encryption_key`).
"""

import shlex
import time
from collections.abc import Callable
from collections.abc import Sequence
from enum import auto
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr_latchkey.core import EncryptedCredentialStore
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import merge_minds_latchkey_config
from imbue.mngr_latchkey.docker_bridge import DockerBridge
from imbue.mngr_latchkey.docker_bridge import DockerBridgeAddressError
from imbue.mngr_latchkey.docker_bridge import resolve_docker_bridge
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.doorway_source import DoorwayVersion
from imbue.mngr_latchkey.doorway_source import doorway_channel_word
from imbue.mngr_latchkey.doorway_source import doorway_repository_word
from imbue.mngr_latchkey.encryption_key import LatchkeyEncryptionKeyPermissionError
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.migrations.interface import PermissionsFormatNewerError
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationError
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import DebianArchitecture
from imbue.mngr_latchkey.primitives import MachinePolicyFingerprint
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._machine import COMMAND_TRANSPORT_FAILURES
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import NOTE_REPOSITORY_NOT_FOLLOWED_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_REPOSITORY_NOT_READ_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_VERSION_NOT_LISTED_MARKER

# Re-exported (the redundant alias marks it as such): the desktop app's host
# diagnostics name the machine's latchkey directory through it, to tail the
# gateway's logs there on a host not yet re-provisioned by a build that logs
# under :data:`REMOTE_LOG_DIR`.
from imbue.mngr_latchkey.remote._machine import REMOTE_LATCHKEY_DIR_NAME as REMOTE_LATCHKEY_DIR_NAME
from imbue.mngr_latchkey.remote._machine import RemoteMachineState
from imbue.mngr_latchkey.remote._machine import RemoteStateRequest
from imbue.mngr_latchkey.remote._machine import RemoteStateUpdate
from imbue.mngr_latchkey.remote._machine import RemoteTunnelTarget
from imbue.mngr_latchkey.remote._machine import apply_remote_state
from imbue.mngr_latchkey.remote._machine import is_machine_newer_outcome
from imbue.mngr_latchkey.remote._machine import machine_generation_write_command
from imbue.mngr_latchkey.remote._machine import read_remote_state
from imbue.mngr_latchkey.remote._mirror import generate_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import stored_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import stored_machine_gateway_password
from imbue.mngr_latchkey.remote._transfer import adopt_machine_custom_services
from imbue.mngr_latchkey.remote._transfer import adopt_machine_permissions
from imbue.mngr_latchkey.remote._transfer import adopt_machine_permissions_format_version
from imbue.mngr_latchkey.remote._transfer import custom_service_registrations_of_config
from imbue.mngr_latchkey.remote._transfer import is_policy_provisioned
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.remote.credentials import keep_newer_machine_policy_apart
from imbue.mngr_latchkey.remote.credentials import machine_policy_newer_than_this_build_reads
from imbue.mngr_latchkey.remote.credentials import migrate_permissions_and_push
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_package import DoorwayLocalPackage
from imbue.mngr_latchkey.remote.doorway_package import DoorwayMachinePackage
from imbue.mngr_latchkey.remote.doorway_package import doorway_machine_marking_command
from imbue.mngr_latchkey.remote.errors import DoorwayPackageUnavailableError
from imbue.mngr_latchkey.remote.errors import DoorwayRepositoryNotReadError
from imbue.mngr_latchkey.remote.errors import DoorwayVersionNotListedError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError

# Re-exported (the redundant alias marks them as such): the pins and locations
# consumers outside this plugin (the desktop app, its version-alignment tests, the
# bump-latchkey skill) refer to through this module.
from imbue.mngr_latchkey.remote.package import CONTAINER_TUNNEL_KEY_FILENAME as CONTAINER_TUNNEL_KEY_FILENAME
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_SHA256_BY_TRIPLE as CURL_SHIMS_SHA256_BY_TRIPLE
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_VERSION as CURL_SHIMS_VERSION
from imbue.mngr_latchkey.remote.package import DEFAULT_REMOTE_PACKAGE_LAYOUT as DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.package import GATEWAY_PROGRAM_NAME as GATEWAY_PROGRAM_NAME
from imbue.mngr_latchkey.remote.package import LATCHKEY_VERSION as LATCHKEY_VERSION
from imbue.mngr_latchkey.remote.package import OUTER_PORT as OUTER_PORT
from imbue.mngr_latchkey.remote.package import PLUGIN_SKIPPED_MESSAGE_PREFIX
from imbue.mngr_latchkey.remote.package import REMOTE_GATEWAY_LOG_FILENAME as REMOTE_GATEWAY_LOG_FILENAME
from imbue.mngr_latchkey.remote.package import REMOTE_TUNNEL_LOG_FILENAME as REMOTE_TUNNEL_LOG_FILENAME
from imbue.mngr_latchkey.remote.package import RemotePackageArtifact
from imbue.mngr_latchkey.remote.package import RemotePackageContext
from imbue.mngr_latchkey.remote.package import RemotePackageLayout
from imbue.mngr_latchkey.remote.package import TUNNEL_CONF_FILENAME as TUNNEL_CONF_FILENAME
from imbue.mngr_latchkey.remote.package import TUNNEL_PROGRAM_NAME as TUNNEL_PROGRAM_NAME
from imbue.mngr_latchkey.remote.package import build_remote_package
from imbue.mngr_latchkey.remote.package import remote_package_context
from imbue.mngr_latchkey.remote.package import render_bootstrap_script
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import PERMISSIONS_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.store import dump_permissions_text
from imbue.mngr_latchkey.store import forget_newer_machine_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import read_permissions_format_version

# Where supervisord writes the gateway's and the tunnel's logs on the machine;
# consumers outside this plugin tail them there.
REMOTE_LOG_DIR: Final[Path] = DEFAULT_REMOTE_PACKAGE_LAYOUT.log_dir

# Generous wall-clock ceiling: ``apt-get update`` + a NodeSource install +
# ``npm install -g`` on a cold VPS routinely runs into the low minutes.
_INSTALL_TIMEOUT_SECONDS: Final[float] = 300.0

# Writing one small file: anything slower than this is a machine that is not answering.
_MARK_GENERATION_TIMEOUT_SECONDS: Final[float] = 30.0

# Reading one small file: anything slower than this is a machine that is not answering.
_READ_POLICY_STAMP_TIMEOUT_SECONDS: Final[float] = 30.0

# If the install round-trip exceeds this, something is degrading (slow apt
# mirror, slow npm registry) even though it eventually succeeded; warn so we
# notice before it turns into an outright timeout.
_SLOW_INSTALL_WARNING_THRESHOLD_SECONDS: Final[float] = 90.0


class UploadedDoorwayPackage(FrozenModel):
    """A package this computer put on a machine for the doorway's installer to install."""

    path: Path = Field(description="Where on the machine the package was uploaded to.")
    version: str = Field(description="The version of the Debian package.")


class MachinePassOutcome(UpperCaseStrEnum):
    """Which software a provisioning pass left a machine running, and why a generation 1 machine was not moved."""

    DOORWAY = auto()
    """The machine runs the doorway: it was found on generation 2, or this pass moved it there."""
    GATEWAY_FOR_TUNNEL = auto()
    """The machine keeps the ``mngr-latchkey`` package's gateway for good: its container reaches the gateway
    over the reverse tunnel, which the doorway does not have."""
    GATEWAY_WITHOUT_INSTALLER = auto()
    """The machine runs the ``mngr-latchkey`` package's gateway because this process holds no doorway installer,
    or no package for the machine's architecture, to move it with; its container does not need the tunnel, or
    the pass holds no installer at all, so whether it could be moved is not known."""


class _MachineReading(FrozenModel):
    """What a pass read from a machine, with the key this computer had recorded for it before the read."""

    recorded_key: SecretStr | None = Field(description="The key recorded here for the machine, or ``None``.")
    state: RemoteMachineState = Field(description="What the machine holds, as its read answered.")


class _PolicySeed(FrozenModel):
    """The policy a machine with none of its own is handed, and the format it is written in."""

    permissions_json: str = Field(description="The policy the machine's gateway is to enforce.")
    permissions_format_version: PermissionsFormatVersion = Field(description="The format the policy is written in.")


class _MachineKeyDecision(FrozenModel):
    """The key a machine's gateway is to run under, and whether its store had to be given up for it."""

    key: SecretStr = Field(description="The key the machine's store is (or is about to be) written under.")
    is_store_abandoned: bool = Field(
        description="Whether the machine's store is to be removed: it was written under a key nobody present holds."
    )
    is_decided_here: bool = Field(
        description=(
            "Whether this pass decided the key, rather than adopting the one the machine holds or handing "
            "back the one recorded here. A decided key is recorded only once the machine has taken it."
        )
    )


def provision_remote_gateway(
    host: OuterHostInterface,
    host_id: HostId,
    # How the container's sshd is reached from the machine's own loopback, which only the reverse tunnel needs:
    # ``None`` for a caller that has not got it, whose pass fails on a machine that needs the tunnel.
    container_ssh_user: str | None,
    container_ssh_port: int | None,
    latchkey: Latchkey,
    # This computer's own gateway listen password: what the hosts it
    # creates are given, and so what a machine being provisioned for the first
    # time is seeded with.
    desktop_gateway_password: str,
    package_layout: RemotePackageLayout,
    # This computer, which grants from before grants named a desktop are attributed to when the machine's policy is
    # migrated.
    migration_context: PermissionsMigrationContext,
    # Reads what installs the doorway on a machine, or ``None`` when this process was given none. Called once the
    # machine's generation is known; a directory that cannot be read, or that holds no package for the machine's
    # architecture, fails the pass of a machine that runs the doorway, and costs a machine of generation 1 only
    # its move (see ``_doorway_package_for_move``).
    load_doorway_package: Callable[[], DoorwayMachinePackage] | None,
    # Where a machine of generation 2 takes the doorway from when this process holds no package for it.
    doorway_source: DoorwaySource,
    # Which software the machine was left running; ``None`` for a local host, which has no machine of its own.
) -> MachinePassOutcome | None:
    """Stand up a VPS-resident latchkey gateway where the agent's container can reach it.

    Which software that gateway is depends on the machine's generation, which
    the pass's first command reads: the ``mngr-latchkey`` package described
    below for generation 1, and the doorway for generation 2, which its own
    installer installs (``load_doorway_package``; see
    :func:`_install_doorway_package`). A machine that runs the doorway is
    read and handed the same things, through the same documents; what differs
    is that its container is not looked at and no reverse tunnel is wired,
    since the doorway has none.

    A pass that holds the doorway's installer moves a machine of generation 1
    to the doorway, once the generation 1 read has looked at its container:
    the machine is marked generation 2 and provisioned as a machine found so
    is (see :func:`_move_machine_to_doorway`). A machine whose container
    reaches the gateway over the reverse tunnel is not moved, since the
    doorway has none; the pass goes on as a generation 1 pass and answers
    :attr:`MachinePassOutcome.GATEWAY_FOR_TUNNEL`, which is the caller's to
    record. A pass that holds no installer moves nothing.

    Installs the package on the agent's outer host (the VPS) -- whose
    ``postinst`` loads the nftables policy that fences the gateway's port
    off every interface but the docker bridge and loopback, before the
    gateway is started -- then reads the machine and hands it what
    it should hold in one update: this machine's own
    encryption key (so it can decrypt the credentials it is given) and its own
    listen password (so it accepts the traffic of the agents on it) -- both
    adopted from a machine already running under them, the password seeded from
    ``desktop_gateway_password`` on a machine that has none -- plus the VPS's docker
    bridge address for the gateway to bind (which the container reaches as
    ``host.docker.internal``, so nothing else is wired for it), this plugin's
    config, and the policy to seed a machine that has none (or only the
    rule-less default). supervisord keeps the gateway running and restarts it
    on failure. A machine whose provisioned policy the read found has it
    adopted here afterwards, since another of the user's
    computers may have granted something this one has never seen; the policy
    is then brought to the format this build reads and handed back (see
    :func:`~imbue.mngr_latchkey.remote.credentials.migrate_permissions_and_push`),
    so nothing here edits a policy in an older shape. A policy stamped newer
    than this build knows is left as it is on the machine and is not adopted
    over this computer's copy, with a warning: a gateway has to be wired
    whichever build wrote its policy.

    An agent whose ``LATCHKEY_GATEWAY`` names its own loopback instead (see
    :func:`_does_container_need_reverse_tunnel` for how that is recognized)
    also gets the VPS->container reverse tunnel wired in the same update,
    pointed at the address the gateway binds: its container is located on the
    VPS by its host-id label and reached with the inner host's ssh user and the
    port its sshd is published on from the VPS's own loopback.

    A gateway with no permissions file at all permits everything, which is why
    the seed happens here rather than waiting for someone to open the
    host's Permissions tab.

    Only genuinely-remote outer hosts are provisioned: when ``host`` is the
    local machine (e.g. the outer of a local docker daemon) this is a no-op, so
    we never apt/npm-install latchkey or run a gateway on the user's own
    computer. ``latchkey`` is this computer's, whose directory holds what is
    recorded about the machine and whose CLI tries a key against the machine's
    store. ``package_layout`` is where the package's files live on the machine
    (:data:`~imbue.mngr_latchkey.remote.package.DEFAULT_REMOTE_PACKAGE_LAYOUT`
    on a real one). Raises :class:`RemoteGatewayError` if a step against the
    machine fails, and :class:`LatchkeyStoreError` if what was read from it
    cannot be stored here.

    A machine whose software is of a newer generation than this build drives
    (:data:`~imbue.mngr_latchkey.remote._machine.NEWEST_DRIVEN_MACHINE_GENERATION`)
    is left alone: the pass's first command finds out, before anything is
    uploaded, and the pass raises :class:`MachineNewerError` having changed
    nothing. So is a machine that runs the doorway when ``load_doorway_package``
    is ``None``, with :class:`DoorwayPackageUnavailableError`.

    A machine that keeps a policy of its own
    (:func:`~imbue.mngr_latchkey.remote.credentials.is_host_policy_this_computers_own`,
    which the pass's read settles) changes its state through its doorway's
    operations, and is handed only what those do not cover: the address its
    gateway binds, and the listen password and the key when it holds none. No
    policy, config or credential is sent to it, none of its policy is adopted
    here, and nothing is migrated.
    """
    if host.is_local:
        logger.debug(
            "Skipping remote latchkey gateway provisioning: outer host {} is local, not a remote VPS",
            host.get_name(),
        )
        return None
    bridge = _resolve_bridge(host)
    if bridge.machine_generation == DOORWAY_MACHINE_GENERATION:
        if load_doorway_package is None:
            raise DoorwayPackageUnavailableError(host.get_name())
        _provision_doorway_machine(
            host,
            host_id,
            latchkey,
            desktop_gateway_password,
            package_layout,
            migration_context,
            load_doorway_package(),
            doorway_source,
            bridge,
        )
        return MachinePassOutcome.DOORWAY
    elif bridge.machine_generation == MACHINE_GENERATION:
        context = remote_package_context(package_layout)
        _install_remote_package(host, context, build_remote_package(context))
    else:
        raise RemoteGatewayError(
            f"VPS {host.get_name()} is marked as generation {bridge.machine_generation}, which no package of "
            "this build is for"
        )
    # The container is looked at to decide the reverse tunnel, which also decides whether the machine can move.
    reading = _read_machine(host, host_id, latchkey.latchkey_directory, is_container_asked_about=True)
    is_tunnel_needed = _does_container_need_reverse_tunnel(host, host_id, reading.state)
    # The tunnel keeps the machine on its gateway whatever the directory holds, so it is not read for one.
    doorway_package = (
        _doorway_package_for_move(host, load_doorway_package, bridge)
        if load_doorway_package is not None and not is_tunnel_needed
        else None
    )
    if doorway_package is not None:
        _move_machine_to_doorway(host, doorway_package, bridge, package_layout)
        _provision_doorway_machine(
            host,
            host_id,
            latchkey,
            desktop_gateway_password,
            package_layout,
            migration_context,
            doorway_package,
            doorway_source,
            bridge,
        )
        return MachinePassOutcome.DOORWAY
    _hand_machine_what_it_should_hold(
        host,
        host_id,
        container_ssh_user,
        container_ssh_port,
        latchkey,
        desktop_gateway_password,
        migration_context,
        bridge.address,
        reading,
        is_tunnel_needed=is_tunnel_needed,
    )
    if load_doorway_package is None:
        return MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER
    if is_tunnel_needed:
        return MachinePassOutcome.GATEWAY_FOR_TUNNEL
    return MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER


def _doorway_package_for_move(
    host: OuterHostInterface, load_doorway_package: Callable[[], DoorwayMachinePackage] | None, bridge: DockerBridge
) -> DoorwayMachinePackage | None:
    """The doorway's installer a generation 1 pass may move the machine with, or ``None`` when it has none to.

    A pass given no directory holds none. One whose directory cannot be read,
    or holds packages for other architectures than the machine's alone, holds
    none either, with a warning: the machine runs the gateway it has whatever
    the directory holds, so such a directory costs no generation 1 machine its
    pass, and only its move.
    """
    if load_doorway_package is None:
        return None
    try:
        package = load_doorway_package()
        _local_package_for_machine(host.get_name(), package, bridge.debian_architecture)
    except RemoteGatewayError as e:
        logger.warning(
            "Leaving VPS {} on the mngr-latchkey package's gateway: this process holds nothing that installs the "
            "doorway on it, so the machine cannot be moved to the doorway: {}",
            host.get_name(),
            e,
        )
        return None
    return package


def _provision_doorway_machine(
    host: OuterHostInterface,
    host_id: HostId,
    latchkey: Latchkey,
    desktop_gateway_password: str,
    package_layout: RemotePackageLayout,
    migration_context: PermissionsMigrationContext,
    package: DoorwayMachinePackage,
    doorway_source: DoorwaySource,
    bridge: DockerBridge,
) -> None:
    """Install the doorway on a machine marked for it, then read the machine and hand it what it should hold.

    What a pass does for a machine found on generation 2, and for one it has
    just marked so. The container is not looked at: the doorway has no
    reverse tunnel to decide.

    Raises what :func:`_install_doorway_package` and
    :func:`_hand_machine_what_it_should_hold` raise.
    """
    _install_doorway_package(host, package_layout.artifact_dir, package, doorway_source, bridge.debian_architecture)
    reading = _read_machine(host, host_id, latchkey.latchkey_directory, is_container_asked_about=False)
    _hand_machine_what_it_should_hold(
        host,
        host_id,
        None,
        None,
        latchkey,
        desktop_gateway_password,
        migration_context,
        bridge.address,
        reading,
        is_tunnel_needed=False,
    )


def _read_machine(
    host: OuterHostInterface, host_id: HostId, latchkey_directory: Path, *, is_container_asked_about: bool
) -> _MachineReading:
    """Read what the machine holds, with its credential store when this computer has no key recorded for it.

    Without a recorded key, deciding one may mean trying the desktop's key
    against the machine's store, so the store comes back with this read.

    Raises :class:`RemoteGatewayError` when the recorded key cannot be read,
    and what :func:`read_remote_state` raises.
    """
    recorded_key = _recorded_machine_encryption_key(latchkey_directory, host_id)
    state = read_remote_state(
        host,
        RemoteStateRequest(
            container_host_id=host_id if is_container_asked_about else None,
            is_credential_store_included=recorded_key is None,
        ),
        host_id,
    )
    return _MachineReading(recorded_key=recorded_key, state=state)


def _hand_machine_what_it_should_hold(
    host: OuterHostInterface,
    host_id: HostId,
    container_ssh_user: str | None,
    container_ssh_port: int | None,
    latchkey: Latchkey,
    desktop_gateway_password: str,
    migration_context: PermissionsMigrationContext,
    # The address the machine's gateway binds: its docker bridge's.
    listen_host: str,
    reading: _MachineReading,
    *,
    # Whether the agent in the host's container reaches the gateway only over the reverse tunnel, which is
    # then wired in the same update. Never for a machine that runs the doorway.
    is_tunnel_needed: bool,
) -> None:
    """Decide from what was read what the machine should hold, hand it over in one update, and adopt the rest here.

    The second half of every pass, whichever software the machine runs; see
    :func:`provision_remote_gateway` for what is decided and why.

    Raises :class:`RemoteGatewayError` if a step against the machine fails,
    and :class:`LatchkeyStoreError` if what was read from it cannot be stored
    here.
    """
    state = reading.state
    latchkey_directory = latchkey.latchkey_directory
    record_operations_named_by_machine(plugin_data_dir(latchkey_directory), host_id, state.operations)
    key_decision = _resolve_machine_encryption_key(latchkey, host_id, state, reading.recorded_key)
    listen_password = _resolve_machine_gateway_password(latchkey_directory, host_id, state, desktop_gateway_password)
    if is_host_policy_this_computers_own(plugin_data_dir(latchkey_directory), host_id):
        _provision_machine_that_keeps_its_own_policy(
            host, host_id, latchkey, state, key_decision, listen_password, listen_host
        )
        return
    # CLEANUP: delete the rest of this pass, with the seed, the config and the migration it sends, in phase 14 of
    # specs/web-desktop-consolidation/spec.md, once every machine keeps a policy of its own.
    # CLEANUP: drop the tunnel target together with the reverse tunnel; see the
    # comment above ``_does_container_need_reverse_tunnel``.
    tunnel = (
        _reverse_tunnel_target(host, host_id, container_ssh_user, container_ssh_port) if is_tunnel_needed else None
    )
    seed = _policy_to_seed(latchkey_directory, host_id, state)
    config_json = _merged_remote_config(host, state)
    update = RemoteStateUpdate(
        is_credential_store_abandoned=key_decision.is_store_abandoned,
        encryption_key=key_decision.key,
        listen_password=listen_password,
        config_json=config_json,
        permissions_json=seed.permissions_json if seed is not None else None,
        permissions_format_version=seed.permissions_format_version if seed is not None else None,
        gateway_listen_host=listen_host,
        tunnel=tunnel,
        is_gateway_restarted=True,
        # A seed replaces the machine's policy, so it lands only on the policy that was just read.
        expected_policy_fingerprint=state.policy_fingerprint if seed is not None else None,
    )
    with log_span("Applying the latchkey gateway state of host {} to VPS {}", host_id, host.get_name()):
        policy_fingerprint = apply_remote_state(host, update, host_id)
    if key_decision.is_decided_here:
        _record_machine_encryption_key(latchkey_directory, host_id, key_decision.key)
    adopt_machine_custom_services(latchkey, host_id, custom_service_registrations_of_config(config_json, host_id))
    data_dir = plugin_data_dir(latchkey_directory)
    newer_permissions_json = machine_policy_newer_than_this_build_reads(
        host_id, state.permissions_json, state.permissions_format_version
    )
    if newer_permissions_json is not None:
        keep_newer_machine_policy_apart(data_dir, host_id, newer_permissions_json, state.permissions_format_version)
        logger.warning(
            "Leaving the permissions of host {} as its machine holds them, and this computer's copy as it is: they "
            "are in format version {}, which this build cannot read",
            host_id,
            state.permissions_format_version,
        )
        return
    forget_newer_machine_permissions(data_dir, host_id)
    if seed is None and state.permissions_json is not None:
        adopt_machine_permissions(latchkey_directory, host_id, state.permissions_json)
        adopt_machine_permissions_format_version(latchkey_directory, host_id, state.permissions_format_version)
    _migrate_adopted_permissions_and_push(host, latchkey, host_id, migration_context, policy_fingerprint)


def _provision_machine_that_keeps_its_own_policy(
    host: OuterHostInterface,
    host_id: HostId,
    latchkey: Latchkey,
    state: RemoteMachineState,
    key_decision: _MachineKeyDecision,
    listen_password: str,
    listen_host: str,
) -> None:
    """Hand a machine that changes its own state through operations the little a pass still sends it.

    The address its gateway binds, with the restart that makes it bind there,
    every time. Its listen password only when it holds none, and its key the
    same way, with the removal of a store nobody holds the key to: without a
    key the machine can keep no credential, and no operation hands it one.
    The custom services its config registers are adopted here as they were
    read, since nothing is merged into that config from this computer.

    Raises:
        RemoteGatewayError: when the machine does not take the update, or the
            key it took cannot be recorded.
        LatchkeyStoreError: when the machine's custom services cannot be
            stored here.
    """
    is_key_missing = state.encryption_key is None
    update = RemoteStateUpdate(
        is_credential_store_abandoned=is_key_missing and key_decision.is_store_abandoned,
        encryption_key=key_decision.key if is_key_missing else None,
        listen_password=listen_password if state.listen_password is None else None,
        gateway_listen_host=listen_host,
        is_gateway_restarted=True,
    )
    with log_span("Applying the gateway address of host {} to VPS {}", host_id, host.get_name()):
        apply_remote_state(host, update, host_id)
    if key_decision.is_decided_here:
        _record_machine_encryption_key(latchkey.latchkey_directory, host_id, key_decision.key)
    adopt_machine_custom_services(
        latchkey, host_id, custom_service_registrations_of_config(state.config_json, host_id)
    )
    forget_newer_machine_permissions(plugin_data_dir(latchkey.latchkey_directory), host_id)


def _reverse_tunnel_target(
    host: OuterHostInterface, host_id: HostId, container_ssh_user: str | None, container_ssh_port: int | None
) -> RemoteTunnelTarget:
    """Where the reverse tunnel into the host's container connects. Raises :class:`RemoteGatewayError` when the caller could not say."""
    if container_ssh_user is None or container_ssh_port is None:
        raise RemoteGatewayError(
            f"The container of host {host_id} on VPS {host.get_name()} reaches its gateway over the reverse "
            "tunnel, which only the pass of a running ``mngr latchkey forward`` can wire"
        )
    return RemoteTunnelTarget(host_id=host_id, ssh_user=container_ssh_user, ssh_port=container_ssh_port)


def set_machine_generation(
    host: OuterHostInterface,
    host_id: HostId,
    # The generation the machine is to run: the ``mngr-latchkey`` package's, or the doorway's.
    target_generation: int,
    latchkey: Latchkey,
    desktop_gateway_password: str,
    package_layout: RemotePackageLayout,
    migration_context: PermissionsMigrationContext,
    doorway_package: DoorwayMachinePackage | None,
    doorway_source: DoorwaySource,
) -> None:
    """Move a machine to another generation of its software, and install that generation's package.

    The machine is marked first and provisioned second, which is the order a
    machine marked for the doorway when it is created goes through: the pass
    installs the software of the generation the machine is marked as. A
    machine that is moved keeps its key, its gateway's password and its
    credential store. A doorway rewrites the machine's policy as it starts, in
    format 2: the grants for the user's computers leave it for
    ``device_grants_before_split.json``. A machine
    already of the target generation is provisioned again, which repairs it.

    A machine is not moved to the doorway while its container reaches the
    gateway over the reverse tunnel, which the doorway does not have. A machine
    is not moved back from the doorway once its doorway has rewritten its
    policy in a format the ``mngr-latchkey`` package's side does not read: that
    policy lets every agent call the routes a computer answers, because each
    computer decides those for itself, and this computer would adopt it as the
    whole of what the host's agents may do here. The pass this command runs for a
    move back is given no doorway package, whatever it was handed, so the
    machine is left on the ``mngr-latchkey`` package; it is moved to the
    doorway again by the next pass of any forward that holds the doorway's
    installer (see :func:`provision_remote_gateway`): the refusal, the mark and
    the provisioning here are the same as that pass's.

    A pass that fails after the mark was moved leaves the mark moved: the
    machine's software may be either generation's by then, and what a doorway
    that started has written is not undone by a mark. The error says so, and
    how to finish the move or go back, for a pass that lost the machine as for
    one the machine refused.

    Raises:
        MachineNewerError: when the machine's software is of a newer
            generation than this build drives.
        RemoteGatewayError: when the machine is local, the target is not a
            generation this build drives, the machine is marked as a
            generation this build does not know, the doorway's package was
            not given for a move to the doorway, the machine needs the
            reverse tunnel, it is of an architecture this computer holds no
            package for while it holds one for another, its doorway has
            rewritten its policy, a step against the machine fails, or the
            machine is lost once it was marked.
    """
    if host.is_local:
        raise RemoteGatewayError(f"Host {host_id} runs on this computer and has no machine of its own to move")
    if target_generation not in (MACHINE_GENERATION, DOORWAY_MACHINE_GENERATION):
        raise RemoteGatewayError(
            f"Generation {target_generation} is not one this build drives "
            f"({MACHINE_GENERATION} or {DOORWAY_MACHINE_GENERATION})"
        )
    if target_generation == DOORWAY_MACHINE_GENERATION and doorway_package is None:
        raise RemoteGatewayError(
            f"Moving VPS {host.get_name()} to the doorway needs the doorway's package (--doorway-package-directory)"
        )
    bridge = _resolve_bridge(host)
    if bridge.machine_generation not in (MACHINE_GENERATION, DOORWAY_MACHINE_GENERATION):
        raise RemoteGatewayError(
            f"VPS {host.get_name()} is marked as generation {bridge.machine_generation}, which this build does "
            "not know; the machine keeps its mark and its software"
        )
    is_moving_to_doorway = (
        target_generation == DOORWAY_MACHINE_GENERATION and bridge.machine_generation != DOORWAY_MACHINE_GENERATION
    )
    is_moving_back_from_doorway = (
        target_generation == MACHINE_GENERATION and bridge.machine_generation == DOORWAY_MACHINE_GENERATION
    )
    is_mark_moved = bridge.machine_generation != target_generation
    if is_moving_to_doorway and doorway_package is not None:
        # The machine still runs the ``mngr-latchkey`` package here, whose read looks at the container. A machine
        # no pass has provisioned has no such command, and fails the read.
        state = read_remote_state(
            host, RemoteStateRequest(container_host_id=host_id, is_credential_store_included=False), host_id
        )
        _refuse_machine_that_needs_reverse_tunnel(host, host_id, state)
        _move_machine_to_doorway(host, doorway_package, bridge, package_layout)
    elif target_generation == DOORWAY_MACHINE_GENERATION and doorway_package is not None:
        # Refused before anything is sent: a machine this build holds no package for keeps what it runs.
        _local_package_for_machine(host.get_name(), doorway_package, bridge.debian_architecture)
    elif is_moving_back_from_doorway:
        _refuse_machine_whose_doorway_rewrote_its_policy(host, host_id)
        _mark_machine_generation_from(host, package_layout, target_generation, bridge.machine_generation)
    else:
        pass
    try:
        provision_remote_gateway(
            host,
            host_id=host_id,
            container_ssh_user=None,
            container_ssh_port=None,
            latchkey=latchkey,
            desktop_gateway_password=desktop_gateway_password,
            package_layout=package_layout,
            migration_context=migration_context,
            # A pass that holds the installer moves a generation 1 machine to the doorway, which would undo a move
            # back (or a repair of a generation 1 machine) within this very command.
            load_doorway_package=(
                _loader_of_package_already_read(doorway_package)
                if doorway_package is not None and target_generation == DOORWAY_MACHINE_GENERATION
                else None
            ),
            doorway_source=doorway_source,
        )
    except MachineNewerError:
        raise
    except (RemoteGatewayError, *COMMAND_TRANSPORT_FAILURES) as e:
        if not is_mark_moved:
            raise
        raise RemoteGatewayError(
            f"{e}. VPS {host.get_name()} is now marked as generation {target_generation} (it was "
            f"{bridge.machine_generation}), and the software of generation {target_generation} was not installed "
            f"whole: run this again to finish the move, or with generation {bridge.machine_generation} to go back"
        ) from e


def _move_machine_to_doorway(
    host: OuterHostInterface,
    doorway_package: DoorwayMachinePackage,
    bridge: DockerBridge,
    package_layout: RemotePackageLayout,
) -> None:
    """Mark a machine that runs the ``mngr-latchkey`` package for the doorway, which the pass that follows installs.

    The mark is what moves a machine: a pass installs the software of the
    generation it finds. So the mark is refused for a machine this build holds
    no package for, which would otherwise be marked for software no pass of
    this build can give it. Whether the machine's container lets it move is
    the caller's to settle first (:func:`_does_container_need_reverse_tunnel`).

    Raises:
        RemoteGatewayError: when this computer holds packages and none is for
            the machine's architecture, or the mark does not land.
    """
    _local_package_for_machine(host.get_name(), doorway_package, bridge.debian_architecture)
    _mark_machine_generation_from(host, package_layout, DOORWAY_MACHINE_GENERATION, bridge.machine_generation)


def _mark_machine_generation_from(
    host: OuterHostInterface, package_layout: RemotePackageLayout, target_generation: int, previous_generation: int
) -> None:
    """Mark a machine as of ``target_generation``, saying which it was. Raises :class:`RemoteGatewayError` when it does not land."""
    with log_span(
        "Marking VPS {} as generation {} (it was {})", host.get_name(), target_generation, previous_generation
    ):
        _mark_machine_generation(
            host,
            machine_generation_write_command(package_layout.generation_file, target_generation),
            target_generation,
        )


def _mark_machine_generation(host: OuterHostInterface, marking_command: str, generation: int) -> None:
    """Run the command that marks a machine as of ``generation``. Raises :class:`RemoteGatewayError` when it does not land."""
    try:
        result = host.execute_idempotent_command(marking_command, timeout_seconds=_MARK_GENERATION_TIMEOUT_SECONDS)
    except COMMAND_TRANSPORT_FAILURES as e:
        raise RemoteGatewayError(f"Failed to mark VPS {host.get_name()} as generation {generation}: {e}") from e
    if not result.success:
        raise RemoteGatewayError(
            f"Failed to mark VPS {host.get_name()} as generation {generation}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


def install_doorway_on_new_machine(
    host: OuterHostInterface,
    host_id: HostId,
    # Where on the machine a package this computer holds is uploaded to before it is installed.
    artifact_dir: Path,
    package: DoorwayMachinePackage,
    source: DoorwaySource,
    # The release the machine is to install from the repository, or ``None`` for the newest ``source`` offers.
    version: DoorwayVersion | None,
) -> None:
    """Leave a machine nobody owns yet running the doorway, with an address for it to bind.

    For whatever creates a machine, to run before any desktop's provisioning
    pass reaches it. In this order, the machine is marked for the doorway,
    the doorway is installed as a pass installs it (:func:`_run_doorway_installer`,
    which a pass runs with no version: a named one is for whatever creates a
    machine, which knows the release its template names), and it is sent the
    address its doorway binds, which is its docker bridge's.
    The address is resolved before the mark, so a machine whose software is of
    a newer generation keeps its mark, and one with no bridge to bind is left
    as it was. So is a machine of an architecture this computer holds no
    package for while it holds one for another, which the same answer names.

    The machine is sent no key and no listen password. Its doorway creates the
    key when it first starts, and the password is decided by whoever creates
    the machine's first workspace, so the doorway serves no agents until then.
    That is also why the update asks for no restart: a doorway fails an update
    that asks for one and leaves it serving no agents.

    Raises:
        MachineNewerError: when the machine's software is of a newer
            generation than this build drives.
        RemoteGatewayError: when the machine is local, cannot be marked, has
            no docker bridge address, is of an architecture this computer
            holds no package for while it holds one for another, is given a
            ``version`` while this computer holds a package for it (the
            installer takes one or the other), does not take the install
            (:class:`DoorwayVersionNotListedError` when the suite it read
            lists no ``version``), or does not take the address.
        MngrError: when the machine cannot be reached while the installer
            is sent or run, as the host itself reports it.
    """
    if host.is_local:
        raise RemoteGatewayError(f"Host {host_id} runs on this computer and has no machine of its own to install on")
    bridge = _resolve_bridge(host)
    # Refused before the mark: a machine this build holds no package for, or one that is asked for a release
    # beside the package this build holds, is left as it was.
    local_package = _local_package_for_machine(host.get_name(), package, bridge.debian_architecture)
    if local_package is not None and version is not None:
        raise RemoteGatewayError(
            f"Cannot install doorway {version} from the repository on VPS {host.get_name()} beside the package "
            f"{local_package.version} this computer holds for it: the installer takes one or the other"
        )
    with log_span("Marking VPS {} as generation {}", host.get_name(), DOORWAY_MACHINE_GENERATION):
        _mark_machine_generation(host, doorway_machine_marking_command(), DOORWAY_MACHINE_GENERATION)
    _run_doorway_installer(host, artifact_dir, package, source, version, bridge.debian_architecture)
    with log_span("Applying the gateway address of host {} to VPS {}", host_id, host.get_name()):
        apply_remote_state(host, RemoteStateUpdate(gateway_listen_host=bridge.address), host_id)


@pure
def _loader_of_package_already_read(package: DoorwayMachinePackage) -> Callable[[], DoorwayMachinePackage]:
    """What a pass is handed in place of a read, by a caller that read the doorway's package before it touched the machine."""
    return lambda: package


def _refuse_machine_that_needs_reverse_tunnel(
    host: OuterHostInterface, host_id: HostId, state: RemoteMachineState
) -> None:
    """Raise :class:`RemoteGatewayError` for a machine whose container, as ``state`` read it, reaches the gateway over the reverse tunnel.

    What a move by hand does where a pass records the machine as one that
    keeps its gateway instead (:attr:`MachinePassOutcome.GATEWAY_FOR_TUNNEL`).
    """
    if _does_container_need_reverse_tunnel(host, host_id, state):
        raise RemoteGatewayError(
            f"The container of host {host_id} on VPS {host.get_name()} reaches its gateway over the reverse "
            "tunnel, which the doorway does not have; the machine keeps its current software"
        )


@pure
def machine_policy_stamp_command() -> str:
    """The POSIX ``sh`` command that prints the stamp of a machine's policy from the machine's own files, or nothing for a machine that holds none."""
    stamp_file = f'"$HOME"/{REMOTE_LATCHKEY_DIR_NAME}/{PERMISSIONS_FORMAT_VERSION_FILENAME}'
    return f"if [ -e {stamp_file} ]; then cat {stamp_file}; fi"


def _refuse_machine_whose_doorway_rewrote_its_policy(host: OuterHostInterface, host_id: HostId) -> None:
    """Raise :class:`RemoteGatewayError` for a machine whose policy is in a format newer than this build writes.

    The stamp is read from the machine's files and not through its doorway,
    so that a machine whose doorway does not answer, and never rewrote its
    policy, can still be moved back.
    """
    try:
        result = host.execute_idempotent_command(
            machine_policy_stamp_command(), timeout_seconds=_READ_POLICY_STAMP_TIMEOUT_SECONDS
        )
    except COMMAND_TRANSPORT_FAILURES as e:
        raise RemoteGatewayError(f"Failed to read the policy's format of VPS {host.get_name()}: {e}") from e
    if not result.success:
        raise RemoteGatewayError(
            f"Failed to read the policy's format of VPS {host.get_name()}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    stamp = result.stdout.strip()
    if stamp == "":
        return
    if not stamp.isdecimal():
        raise RemoteGatewayError(
            f"The policy of host {host_id} on VPS {host.get_name()} is stamped with a format that cannot be "
            f"read ({stamp!r}); the machine keeps its current software"
        )
    if int(stamp) > CURRENT_PERMISSIONS_FORMAT_VERSION:
        raise RemoteGatewayError(
            f"The doorway of VPS {host.get_name()} has rewritten the policy of host {host_id} in format "
            f"{stamp}, which the mngr-latchkey package's side does not read "
            f"(it reads up to {CURRENT_PERMISSIONS_FORMAT_VERSION}); the machine keeps its current software"
        )


def _migrate_adopted_permissions_and_push(
    host: OuterHostInterface,
    latchkey: Latchkey,
    host_id: HostId,
    migration_context: PermissionsMigrationContext,
    # The machine's fingerprint of the policy just adopted from it; ``None`` when its package gave none.
    policy_fingerprint: MachinePolicyFingerprint | None,
) -> None:
    """Bring the policy just adopted from the machine to the format this build reads, and hand it back.

    A policy stamped newer than this build knows is left alone with a warning
    rather than failing the pass: the gateway still has to be wired, and a
    build that does not know the format cannot make it worse by not touching
    it. Every other failure is the pass's, so it is retried on the next
    discovery cycle like the rest of provisioning.

    Raises:
        RemoteGatewayError: when the policy cannot be migrated, the migrated
            copy here cannot be read back, or the machine does not take it.
    """
    try:
        migrate_permissions_and_push(host, latchkey, host_id, migration_context, policy_fingerprint)
    except PermissionsFormatNewerError as e:
        logger.warning(
            "Leaving the permissions of host {} as its machine holds them; this build cannot migrate them: {}",
            host_id,
            e,
        )
    except (PermissionsMigrationError, LatchkeyStoreError) as e:
        raise RemoteGatewayError(f"Failed to migrate the permissions of host {host_id}: {e}") from e


def _install_remote_package(
    host: OuterHostInterface, context: RemotePackageContext, artifact: RemotePackageArtifact
) -> None:
    """Upload the package and run the bootstrap that installs it (and what it depends on).

    Idempotent: the bootstrap installs the Debian dependencies and Node.js only
    when missing (or, for Node.js, too old), and reinstalling the package
    re-runs its ``postinst``, which repairs whatever a previous pass left
    unfinished and re-applies the bridge-services firewall (a machine the
    policy cannot be loaded on fails the install, so nothing is started
    unfenced). The bootstrap then removes the owner-exec daemon an earlier
    build left on the machine, which never fails it. The read that follows is
    what makes the install verifiable: it
    runs the package's own command. A latchkey plugin the ``postinst`` could not
    install is no failure of the install -- the machine serves every other
    service without it -- so it is logged here as a warning instead. Raises
    :class:`RemoteGatewayError` if the install fails, and
    :class:`MachineNewerError` if the bootstrap found the machine's software
    of a newer generation and installed nothing.
    """
    host_name = host.get_name()
    artifact_path = context.layout.artifact_dir / artifact.filename
    with log_span("Installing latchkey gateway package {} on VPS {}", artifact.version, host_name):
        # Atomic, so the rename replaces whatever another local user may have
        # planted at this predictable path in the world-writable /tmp with a
        # root-owned file dpkg then reads as uploaded.
        host.write_file(artifact_path, artifact.content, is_atomic=True)
        started_at = time.monotonic()
        result = host.execute_idempotent_command(
            render_bootstrap_script(context, artifact), timeout_seconds=_INSTALL_TIMEOUT_SECONDS
        )
        elapsed_seconds = time.monotonic() - started_at
    _judge_package_install(host_name, f"latchkey gateway package {artifact.version}", result, elapsed_seconds)
    for skipped_plugin in _skipped_plugin_reports(result.stderr, PLUGIN_SKIPPED_MESSAGE_PREFIX):
        logger.warning(
            "VPS {} runs without latchkey plugin {}; its services are unavailable there until a later "
            "provisioning pass installs it",
            host_name,
            skipped_plugin,
        )


def _install_doorway_package(
    host: OuterHostInterface,
    # Where on the machine a package this computer holds is uploaded to before it is installed.
    artifact_dir: Path,
    package: DoorwayMachinePackage,
    source: DoorwaySource,
    # The machine's Debian architecture, or ``None`` for a machine that named none.
    machine_architecture: DebianArchitecture | None,
) -> None:
    """Run the doorway's installer as a provisioning pass runs it: with the package this computer holds, else from ``source``.

    A pass names no release: the version a machine takes from the repository
    is left to the host's own update. See :func:`_run_doorway_installer`.
    """
    _run_doorway_installer(host, artifact_dir, package, source, None, machine_architecture)


def _run_doorway_installer(
    host: OuterHostInterface,
    # Where on the machine a package this computer holds is uploaded to before it is installed.
    artifact_dir: Path,
    package: DoorwayMachinePackage,
    source: DoorwaySource,
    # The release the installer is to take from the repository, or ``None`` for the newest ``source`` offers.
    version: DoorwayVersion | None,
    # The machine's Debian architecture, or ``None`` for a machine that named none.
    machine_architecture: DebianArchitecture | None,
) -> None:
    """Run the doorway's installer on a machine, with the package this computer holds for it when it holds one.

    The installer is the doorway's own, sent as the text of one remote command
    after the lines that say what it reads (:func:`doorway_install_command`).
    It installs only on a machine marked for the doorway, and installing the
    doorway removes the ``mngr-latchkey`` package, which the doorway's
    conflicts with. What it installs depends on what this computer holds:

    - A package for the machine's architecture is uploaded and installed, on
      every call, whatever the machine already runs: a developer's build
      reaches a machine this way.
    - With no package at all, the installer sets the machine up to follow
      ``source`` and installs from there: ``version`` where one is named,
      which the suite ``source`` names has to list, and otherwise the newest
      that suite offers, and that only on a machine that holds no doorway able
      to update itself. A machine that holds one keeps its version, which the
      host's own update changes.
    - With packages for other architectures alone, nothing is sent: a build
      that holds a package of its own is one whose package is meant to reach
      the machine.

    The installer writes the apt entry that has a machine follow ``source``
    only on a machine that holds none, and keeps it only where apt can read
    the repository: a machine that held an entry goes on following what that
    one names.

    Raises :class:`RemoteGatewayError` when this computer holds packages and
    none is for the machine's architecture, or the machine named none, if the
    package cannot be read here, or if the install fails
    (:class:`DoorwayRepositoryNotReadError` when it fails because the machine
    could not read the repository it was to install from, and
    :class:`DoorwayVersionNotListedError` when the suite it read lists no
    ``version``), and
    :class:`MachineNewerError` if the installer found the machine's software
    of a newer generation, or its policy in a format its build's doorway does
    not know, and installed nothing.

    An install that succeeds on a machine the installer could give no apt
    entry, because the repository holds no index apt accepts, is logged as a
    warning: that machine runs the doorway and can update it from nowhere.
    """
    host_name = host.get_name()
    local_package = _local_package_for_machine(host_name, package, machine_architecture)
    description = _describe_doorway_install(local_package, source, version)
    with log_span("Installing {} on VPS {}", description, host_name):
        uploaded_package = (
            None if local_package is None else _upload_doorway_package(host, artifact_dir, local_package)
        )
        started_at = time.monotonic()
        result = host.execute_idempotent_command(
            doorway_install_command(package.installer_script, source, version, uploaded_package),
            timeout_seconds=_INSTALL_TIMEOUT_SECONDS,
        )
        elapsed_seconds = time.monotonic() - started_at
    _judge_package_install(host_name, description, result, elapsed_seconds)
    if NOTE_REPOSITORY_NOT_FOLLOWED_MARKER in result.stdout.splitlines():
        logger.warning(
            "VPS {} follows no repository of the doorway: the {} repository holds no index apt accepts, so the "
            "machine was given no apt entry for it, and can install no update of its doorway "
            "until a later install finds the repository there",
            host_name,
            doorway_repository_word(source.repository),
        )


@pure
def _describe_doorway_install(
    local_package: DoorwayLocalPackage | None, source: DoorwaySource, version: DoorwayVersion | None
) -> str:
    """What an install is of, for its log line and for the error of one that fails."""
    if local_package is not None:
        return f"doorway package {local_package.version}"
    repository_and_channel = (
        f"the {doorway_repository_word(source.repository)} repository's {doorway_channel_word(source.channel)} channel"
    )
    if version is None:
        return f"doorway from {repository_and_channel}"
    return f"doorway {version} from {repository_and_channel}"


def _upload_doorway_package(
    host: OuterHostInterface, artifact_dir: Path, local_package: DoorwayLocalPackage
) -> UploadedDoorwayPackage:
    """Put a package this computer holds on the machine, and say where. Raises :class:`RemoteGatewayError` when it cannot be read here."""
    uploaded_path = artifact_dir / local_package.filename
    try:
        package_content = local_package.path.read_bytes()
    except OSError as e:
        raise RemoteGatewayError(f"Failed to read the doorway package {local_package.path}: {e}") from e
    # Atomic, so the rename replaces whatever another local user planted at this predictable path.
    host.write_file(uploaded_path, package_content, is_atomic=True)
    return UploadedDoorwayPackage(path=uploaded_path, version=local_package.version)


@pure
def doorway_install_command(
    installer_script: str,
    source: DoorwaySource,
    # The release the installer is to take from the repository, or ``None`` for the newest the suite offers.
    version: DoorwayVersion | None,
    # The package that was uploaded to the machine for this command, or ``None`` when none was.
    uploaded_package: UploadedDoorwayPackage | None,
) -> str:
    """The doorway's installer as one remote command: the lines that set the five variables it reads, then its text.

    The command may be sent again after a connection that was lost, with no
    second upload. The installer removes the upload once it has installed it,
    so it is told the package's version: a missing upload is an install
    already made only on a machine whose doorway is of that version.
    """
    return "\n".join(
        (
            f"_dw_repository={shlex.quote(doorway_repository_word(source.repository))}",
            f"_dw_channel={shlex.quote(doorway_channel_word(source.channel))}",
            f"_dw_local_package={shlex.quote('' if uploaded_package is None else str(uploaded_package.path))}",
            f"_dw_local_package_version={shlex.quote('' if uploaded_package is None else uploaded_package.version)}",
            f"_dw_version={shlex.quote('' if version is None else str(version))}",
            installer_script,
        )
    )


@pure
def _local_package_for_machine(
    host_name: str, package: DoorwayMachinePackage, machine_architecture: DebianArchitecture | None
) -> DoorwayLocalPackage | None:
    """The package this computer holds for a machine of ``machine_architecture``, or ``None`` when it holds no package at all.

    Raises:
        RemoteGatewayError: when this computer holds packages and none is for
            the machine, or the machine named no architecture to choose by.
    """
    if not package.local_package_by_architecture:
        return None
    built_architectures = ", ".join(sorted(package.local_package_by_architecture))
    if machine_architecture is None:
        raise RemoteGatewayError(
            f"VPS {host_name} did not say which Debian architecture it is, so none of the doorway packages this "
            f"build holds ({built_architectures}) can be chosen for it"
        )
    local_package = package.local_package_by_architecture.get(machine_architecture)
    if local_package is None:
        wanted_architectures = " ".join(sorted({*package.local_package_by_architecture, machine_architecture}))
        raise RemoteGatewayError(
            f"VPS {host_name} is {machine_architecture}, and no doorway package was built for {machine_architecture}: "
            f"this build holds one for {built_architectures} alone. A build removes the packages of the one before "
            f"it, so build for them together (`just doorway-package {wanted_architectures}`)"
        )
    return local_package


def _judge_package_install(
    host_name: str,
    package_description: str,
    result: CommandResult,
    elapsed_seconds: float,
) -> None:
    """Raise for an install that failed or stopped at a newer machine, and warn of one that succeeded slowly.

    An install the doorway's installer ended because it could not read the
    doorway's repository raises :class:`DoorwayRepositoryNotReadError`, which a
    later pass may not meet; one it ended because the suite it read lists no
    version it was asked for raises :class:`DoorwayVersionNotListedError`; any
    other failure raises :class:`RemoteGatewayError`.
    """
    if not result.success:
        message = "Failed to install {} on VPS {}: {}".format(
            package_description, host_name, result.stderr.strip() or result.stdout.strip()
        )
        stdout_lines = result.stdout.strip().splitlines()
        last_line = stdout_lines[-1] if stdout_lines else None
        if last_line == OUTCOME_REPOSITORY_NOT_READ_MARKER:
            raise DoorwayRepositoryNotReadError(message)
        if last_line == OUTCOME_VERSION_NOT_LISTED_MARKER:
            raise DoorwayVersionNotListedError(message)
        raise RemoteGatewayError(message)
    if is_machine_newer_outcome(result.stdout):
        raise MachineNewerError(host_name)
    if elapsed_seconds > _SLOW_INSTALL_WARNING_THRESHOLD_SECONDS:
        logger.warning(
            "Installing the {} on VPS {} took {:.0f}s",
            package_description,
            host_name,
            elapsed_seconds,
        )


@pure
def _skipped_plugin_reports(install_stderr: str, message_prefix: str) -> tuple[str, ...]:
    """What a package's ``postinst`` said of each latchkey plugin it skipped: the plugin's name and why."""
    return tuple(
        line.removeprefix(message_prefix) for line in install_stderr.splitlines() if line.startswith(message_prefix)
    )


def _resolve_bridge(host: OuterHostInterface) -> DockerBridge:
    """The VPS's docker bridge address, which the gateway binds, and the generation of the machine's software.

    Raises :class:`RemoteGatewayError` rather than falling back to a wildcard
    bind, which on a VPS would put the gateway on the public interface.
    """
    try:
        return resolve_docker_bridge(host)
    except DockerBridgeAddressError as e:
        raise RemoteGatewayError(
            "Refusing to bind the latchkey gateway on VPS {} to a public/wildcard interface: {}".format(
                host.get_name(), e
            )
        ) from e


@pure
def _do_extra_hosts_resolve_outer_host(extra_hosts: Sequence[str]) -> bool:
    """Whether a container's creation-time ``--add-host`` mappings (its inspect's ``HostConfig.ExtraHosts``) name the outer host."""
    return any(entry.split(":", 1)[0] == OUTER_HOST_HOSTNAME_IN_CONTAINER for entry in extra_hosts)


# CLEANUP: drop this decision together with the reverse tunnel; see the comment
# above ``CONTAINER_TUNNEL_KEY_FILENAME`` in ``remote/package.py``.
def _does_container_need_reverse_tunnel(host: OuterHostInterface, host_id: HostId, state: RemoteMachineState) -> bool:
    """Whether the agent in the host's container reaches the gateway only over the reverse tunnel.

    The agent's ``LATCHKEY_GATEWAY`` was decided by the client that created its
    host and cannot change for the life of the container, while the container's
    ``host.docker.internal`` mapping is decided by the outer host it was created
    on. An agent in a container without the mapping names its own loopback,
    and so does one whose host an older client created in a container that
    already carried the mapping; that client wired the tunnel for it, minting
    the keypair the tunnel presents. So the tunnel is needed when the container cannot resolve the outer host at
    all (the read found no such mapping among the ones it was created with),
    or when the machine holds a tunnel keypair; a tunnel once wired is never
    dropped (a container recreated on the same VPS keeps a redundant one, which
    is harmless), and none is wired for a container that resolves the outer
    host. Raises :class:`RemoteGatewayError` if the read did not look at the
    container.
    """
    if state.container_extra_hosts is None:
        raise RemoteGatewayError(
            f"Cannot decide the gateway route of host {host_id} on VPS {host.get_name()}: the machine was not asked "
            "how its container was created"
        )
    if not _do_extra_hosts_resolve_outer_host(state.container_extra_hosts):
        logger.info(
            "Container of host {} on VPS {} predates the {} mapping; keeping its latchkey reverse tunnel",
            host_id,
            host.get_name(),
            OUTER_HOST_HOSTNAME_IN_CONTAINER,
        )
        return True
    if state.has_container_tunnel_key:
        logger.info(
            "Container of host {} on VPS {} resolves {} but an earlier provisioning wired a latchkey reverse "
            "tunnel into it (its agent may name its own loopback); keeping the tunnel",
            host_id,
            host.get_name(),
            OUTER_HOST_HOSTNAME_IN_CONTAINER,
        )
        return True
    return False


def _merged_remote_config(host: OuterHostInterface, state: RemoteMachineState) -> str:
    """This plugin's hidden services and bundled service registrations, merged into the machine's config.

    The same merge the desktop applies to its own config
    (:func:`~imbue.mngr_latchkey.core.merge_minds_latchkey_config`), so an agent
    talking to the VPS-resident gateway sees the same hidden built-in services
    as one talking to the desktop gateway, and the VPS gateway knows the
    bundled additional services. The user-created custom services a machine
    registers are its own and are left as they are: a connection an agent on
    the machine asked for registers one there, by way of the machine store
    (see :meth:`~imbue.mngr_latchkey.remote.credentials.MachineCredentials._config_registering`),
    and the caller adopts the machine's set into that store once the merged
    config has landed. Any other config latchkey wrote on the machine is
    preserved. Raises :class:`RemoteGatewayError` if the existing remote
    config is not a valid JSON object.
    """
    try:
        return merge_minds_latchkey_config(state.config_json)
    except LatchkeyError as e:
        raise RemoteGatewayError(f"Failed to update the latchkey config on VPS {host.get_name()}: {e}") from e


def _policy_to_seed(latchkey_directory: Path, host_id: HostId, state: RemoteMachineState) -> _PolicySeed | None:
    """The policy to hand a machine that has none yet, or ``None`` for a machine that has one.

    A machine's policy lives on the machine (``~/.latchkey/permissions.json``),
    which is what lets a second computer see what the first one granted -- it
    reads the machine rather than a copy it never had. This computer keeps the
    canonical file at
    ``<latchkey_directory>/mngr_latchkey/hosts/<host_id>/latchkey_permissions.json``,
    which is the one the permission UI edits and the gateway extension writes.

    Edits made here are pushed to the machine when they are made
    (:meth:`~imbue.mngr_latchkey.remote.credentials.MachineCredentials.set_permissions`),
    so this never has to guess which side is newer: a machine that has a
    provisioned policy keeps it (and the caller adopts it, exactly as an
    ordinary refresh does). The one write toward the machine is the seed: a
    machine with no policy yet -- or with only the rule-less default an
    earlier pass handed it, which denies everything (see
    :func:`~imbue.mngr_latchkey.remote._transfer.is_policy_provisioned`) --
    gets this computer's copy, with the format stamp that copy carries, or
    the restrictive deny-all default, in the format this build writes, so a
    host with no explicit grants still gets a locked-down gateway.

    Raises :class:`RemoteGatewayError` if this computer's copy or its stamp
    cannot be read, or the machine's policy cannot be.
    """
    if state.permissions_json is not None and is_policy_provisioned(host_id, state.permissions_json):
        return None
    data_dir = plugin_data_dir(latchkey_directory)
    local_path = permissions_path_for_host(data_dir, host_id)
    if local_path.is_file():
        try:
            permissions_json = local_path.read_text()
        except OSError as e:
            raise RemoteGatewayError(f"Failed to read host permissions file {local_path}: {e}") from e
        try:
            permissions_format_version = read_permissions_format_version(data_dir, host_id)
        except LatchkeyStoreError as e:
            raise RemoteGatewayError(f"Failed to read the permissions format version of host {host_id}: {e}") from e
        return _PolicySeed(permissions_json=permissions_json, permissions_format_version=permissions_format_version)
    logger.debug("No local permissions file for host {} at {}; using the restrictive default", host_id, local_path)
    return _PolicySeed(
        permissions_json=_default_permissions_json(),
        permissions_format_version=CURRENT_PERMISSIONS_FORMAT_VERSION,
    )


def _default_permissions_json() -> str:
    """Serialize the deny-all default permissions config, in the shape the plugin writes locally."""
    return dump_permissions_text(LatchkeyPermissionsConfig())


def _recorded_machine_encryption_key(latchkey_directory: Path, host_id: HostId) -> SecretStr | None:
    """The key this computer recorded for the machine, or ``None`` when it has none.

    Raises:
        RemoteGatewayError: when the record exists but cannot be read.
    """
    try:
        return stored_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id)
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(f"Failed to read the recorded encryption key of host {host_id}: {e}") from e


def _resolve_machine_encryption_key(
    latchkey: Latchkey, host_id: HostId, state: RemoteMachineState, recorded_key: SecretStr | None
) -> _MachineKeyDecision:
    """Return the encryption key this machine keeps its own credential store under.

    The machine's own copy -- the file in its latchkey directory, which the
    read found -- is the source of truth: any of the user's computers may have
    provisioned the machine, so what this computer recorded is only a *mirror*
    of the machine's key, kept so that a push can be encrypted for the machine
    without reading it first. Adopting the machine's key, rather than deciding
    one, is what lets two desktops manage one machine without re-keying it out
    from under each other.

    A machine holding no key is one nothing has provisioned yet, or one that
    lost it. It is handed back the key recorded here when there is one, and
    otherwise gets one decided for it
    (see :func:`_decide_key_for_machine_with_no_known_key`). A decided key is
    not recorded here: the caller records it once the machine has taken it
    (:func:`_record_machine_encryption_key`), since the apply that hands it
    over is also what removes a store nobody can read, and a record written
    ahead of a failed apply would have the next pass hand the machine a key its
    store was never written under.

    Raises:
        RemoteGatewayError: when the key cannot be read, decided, or recorded.
    """
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    try:
        if state.encryption_key is not None:
            if recorded_key is None or recorded_key.get_secret_value() != state.encryption_key.get_secret_value():
                store_machine_encryption_key(data_dir, host_id, state.encryption_key)
                logger.info("Adopted the encryption key the machine of host {} already holds", host_id)
            return _MachineKeyDecision(key=state.encryption_key, is_store_abandoned=False, is_decided_here=False)
        # The machine lost its key; the one recorded here is what its store is
        # written under, so handing it back keeps that store readable.
        if recorded_key is not None:
            return _MachineKeyDecision(key=recorded_key, is_store_abandoned=False, is_decided_here=False)
        decision = _decide_key_for_machine_with_no_known_key(latchkey, host_id, state)
    except (LatchkeyStoreError, LatchkeyEncryptionKeyPermissionError) as e:
        raise RemoteGatewayError(f"Failed to resolve the encryption key for host {host_id}: {e}") from e
    return decision


def _record_machine_encryption_key(latchkey_directory: Path, host_id: HostId, key: SecretStr) -> None:
    """Record the key the machine has just taken, which is what a push to it is encrypted with.

    Raises:
        RemoteGatewayError: when the record cannot be written.
    """
    try:
        store_machine_encryption_key(plugin_data_dir(latchkey_directory), host_id, key)
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(f"Failed to record the encryption key of host {host_id}: {e}") from e


def _resolve_machine_gateway_password(
    latchkey_directory: Path,
    host_id: HostId,
    state: RemoteMachineState,
    desktop_gateway_password: str,
) -> str:
    """Return the listen password this machine's gateway holds its callers to.

    Adopted, never decided, for a blunter reason than the encryption key is
    (:func:`_resolve_machine_encryption_key`): the agents on this machine
    present the password from a host env file written once, at ``mngr create``,
    and nothing rewrites that file for the life of the host. Whichever of
    the user's computers created them therefore fixed the value, and a second
    computer that wrote its own here would answer every one of their requests
    with a 401.

    So the machine's own copy wins. A machine holding none is handed back the
    password recorded here when there is one, and otherwise gets
    ``desktop_gateway_password`` -- the value this computer bakes into the
    hosts it creates, and hence the right one for a machine it is about to
    provision for the first time. A machine that lost its copy, with none
    recorded here, is seeded the same way, which serves the agents on it only
    if this computer created them.

    Raises:
        RemoteGatewayError: when a password recorded here cannot be read.
    """
    if state.listen_password is not None:
        return state.listen_password
    # CLEANUP: drop this hand-back, with ``stored_machine_gateway_password`` and
    # the record it reads, once no machine set up by a build that kept the
    # machine's password in RAM remains to be upgraded. Such a machine lost its
    # password to every reboot, and that build recorded it here to hand it back.
    try:
        recorded_password = stored_machine_gateway_password(plugin_data_dir(latchkey_directory), host_id)
    except LatchkeyStoreError as e:
        raise RemoteGatewayError(f"Failed to read the recorded gateway listen password of host {host_id}: {e}") from e
    if recorded_password is not None:
        return recorded_password
    logger.info("Host {} will hold its callers to this computer's gateway listen password", host_id)
    return desktop_gateway_password


def _decide_key_for_machine_with_no_known_key(
    latchkey: Latchkey, host_id: HostId, state: RemoteMachineState
) -> _MachineKeyDecision:
    """Decide the key for a machine that holds none, with none recorded here.

    A machine holding no credential store gets a fresh random key: there is
    nothing a key choice could make unreadable, and a key of its own means what
    the machine will hold is readable by that machine and by the desktops the
    user manages it from, and by nothing else.

    A machine that *does* hold a store can only be served by the key the store
    was written under, so the one candidate anyone here holds -- this desktop's
    key, which is what a build predating per-machine keys provisioned
    machines with -- is tried against the copy of the store the read brought
    back. When it opens the store, this is our own legacy machine, and the
    desktop key is kept so that what the machine holds stays readable. The
    desktop's key goes to the machine only then, once it is known to be the
    machine's own.

    When it does not, the store was written under a key the machine has lost.
    The store is abandoned -- removed, and a fresh key minted -- because signing
    the machine's services in again is always possible, while a store without
    its key can never be read again.

    CLEANUP: drop the desktop-key check (abandoning every store no recorded key
    opens) once no machine provisioned before per-machine keys remains.
    """
    if not state.has_credential_store:
        logger.info("Host {} will keep its credentials under its own encryption key", host_id)
        return _MachineKeyDecision(
            key=generate_machine_encryption_key(), is_store_abandoned=False, is_decided_here=True
        )
    if state.credential_store is None:
        raise RemoteGatewayError(
            f"Cannot decide the encryption key of host {host_id}: the machine holds a credential store but the read "
            "did not bring it back"
        )
    desktop_key = load_or_create_encryption_key(latchkey.latchkey_directory)
    if _does_key_open_the_machine_store(latchkey, host_id, state.credential_store, desktop_key):
        logger.info(
            "Host {} keeps its credentials under the desktop's key, which opens its store "
            "(provisioned before per-machine keys)",
            host_id,
        )
        return _MachineKeyDecision(key=desktop_key, is_store_abandoned=False, is_decided_here=True)
    logger.warning(
        "Abandoning the credential store of host {}: its machine no longer holds the key it was written under; "
        "its services need signing in again",
        host_id,
    )
    return _MachineKeyDecision(key=generate_machine_encryption_key(), is_store_abandoned=True, is_decided_here=True)


def _does_key_open_the_machine_store(
    latchkey: Latchkey, host_id: HostId, machine_store: EncryptedCredentialStore, candidate_key: SecretStr
) -> bool:
    """Whether the machine's own credential store decrypts under ``candidate_key``.

    Tried here, against the copy of the store the read brought back, so the
    candidate never reaches the machine unless it turns out to be the key the
    store was written under.

    Raises:
        RemoteGatewayError: when the store cannot be tried, or fails for any
            reason other than the key (a caller abandons a store no candidate
            opens, so nothing else may read as a key that does not).
    """
    with log_span("Trying the desktop's key against the credential store of host {}", host_id):
        try:
            is_opened = latchkey.does_key_open_foreign_store(machine_store, candidate_key)
        except LatchkeyError as e:
            raise RemoteGatewayError(
                f"Failed to try the desktop's key against the credential store of host {host_id}: {e}"
            ) from e
    if not is_opened:
        logger.debug("Ruled out the desktop's key for the credential store of host {}", host_id)
    return is_opened
