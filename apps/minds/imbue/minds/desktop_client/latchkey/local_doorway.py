"""The doorway of this computer: started, watched and stopped by the backend.

Where the ``use_local_doorway`` setting says so, or the env's default for an
install that does not hold it, the doorway serves what ``latchkey gateway``
serves, on a port the backend chose, and ``mngr latchkey forward`` is told
that port rather than starting a gateway of its own. The backend is then the
gateway's parent, so it also does what a gateway needs done before it starts.

The doorway's owner side is a Unix socket only this user can open, as the
owner side of a machine's doorway is one only root can. That is all that
makes a request on it the owner's: a browser cannot open a Unix socket, and
an agent in a workspace's container cannot reach the file.

The doorway also has a signed listener, on a second port the backend chose,
which serves the owner's operations to a client that signs its requests: the
web client, through the container of a workspace this doorway serves. It is
one listener for all those workspaces. Which of them have web access, and
whose signature each accepts, the backend tells the doorway on its owner side
(:func:`set_local_doorway_web_access`). The doorway signs its answers with a
key it makes and keeps in a file the backend names
(:func:`resolve_local_doorway_answer_key_path`), and says the public half in
its status (:meth:`LocalDoorway.read_answer_key`).
"""

import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from typing import assert_never

import httpx2
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessSetupError
from imbue.concurrency_group.local_process import RunningProcess
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.api_socket import is_socket_answering
from imbue.minds.desktop_client.api_socket import max_socket_path_bytes
from imbue.minds.desktop_client.api_socket import resolve_user_runtime_directory
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.errors import LocalDoorwayError
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_latchkey.core import GATEWAY_MAX_BODY_SIZE_BYTES
from imbue.mngr_latchkey.core import GatewayOutputTail
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import allocate_free_port
from imbue.mngr_latchkey.core import gateway_extensions_directory
from imbue.mngr_latchkey.core import secrets_in_gateway_environment
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.devices import build_local_device_env
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.gateway_preparation import prepare_desktop_gateway_directory
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import SignedListenerStatus
from imbue.mngr_latchkey.remote.doorway_owner import WEB_ACCESS_PATH
from imbue.mngr_latchkey.remote.doorway_owner import parse_signed_listener_status
from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import hosts_dir

DOORWAY_BINARY_ENV_VAR: Final[str] = "MINDS_DOORWAY_BINARY"
DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: Final[str] = "MINDS_DOORWAY_MACHINE_PACKAGE_DIRECTORY"
LOCAL_DOORWAY_ENV_VAR: Final[str] = "MINDS_LOCAL_DOORWAY"

_DEFAULT_DOORWAY_BINARY: Final[str] = "doorway"
# Where a checkout holds the doorway, as the Electron shell finds it there (``electron/doorway-env.js``):
# its project, the launcher of its built program, the file whose presence says the program was built, and
# the directory its build writes the machine installer to.
_CHECKOUT_DOORWAY_PROJECT: Final[Path] = Path("libs") / "doorway"
_CHECKOUT_DOORWAY_PROGRAM: Final[Path] = _CHECKOUT_DOORWAY_PROJECT / "bin" / "doorway.mjs"
_CHECKOUT_DOORWAY_PROGRAM_EVIDENCE: Final[Path] = _CHECKOUT_DOORWAY_PROJECT / "dist" / "main.js"
_CHECKOUT_DOORWAY_MACHINE_PACKAGE_DIRECTORY: Final[Path] = _CHECKOUT_DOORWAY_PROJECT / "dist-package"
# This module's file is six directories below the root of a checkout
# (apps/minds/imbue/minds/desktop_client/latchkey).
_CHECKOUT_ROOT_PARENT_COUNT: Final[int] = 6
_DESKTOP_ROLE: Final[str] = "desktop"
_START_TIMEOUT_SECONDS: Final[float] = 10.0
_PORT_ALLOCATION_ATTEMPTS: Final[int] = 10
# How long a start waits on the doorway's owner socket before it looks whether the doorway is still running.
_START_POLL_SECONDS: Final[float] = 0.25
# How long a start waits between two tries of the owner socket. One that is not there yet refuses at once,
# so without this the tries would follow each other unpaced.
_START_RETRY_PAUSE_SECONDS: Final[float] = 0.02
# The least time a try of the owner socket is given. A start whose deadline has passed asks for a try of no
# time at all, and a socket with a timeout of zero does not block, so its connect can fail on a listener.
_OWNER_SOCKET_PROBE_FLOOR_SECONDS: Final[float] = 0.01
_DOORWAY_DIRECTORY_NAME: Final[str] = "doorway"
_OWNER_SOCKET_FILENAME_PREFIX: Final[str] = "owner-"
_OWNER_SOCKET_FILENAME_SUFFIX: Final[str] = ".sock"
_PRIVATE_DIRECTORY_MODE: Final[int] = 0o700
_ANSWER_KEY_FILENAME: Final[str] = "answer_key"
# A request to this computer's doorway goes to its socket, so the host of its URL is never resolved.
LOCAL_DOORWAY_URL_BASE: Final[str] = "http://doorway"
# Names which host's policy a request to this computer's doorway is about.
DOORWAY_HOST_HEADER: Final[str] = "X-Doorway-Host"
_STATUS_URL: Final[str] = f"{LOCAL_DOORWAY_URL_BASE}/{DOORWAY_OWNER_PATH_PREFIX}status"
_STATUS_READ_TIMEOUT_SECONDS: Final[float] = 5.0
_WEB_ACCESS_URL: Final[str] = f"{LOCAL_DOORWAY_URL_BASE}/{WEB_ACCESS_PATH}"
_WEB_ACCESS_TIMEOUT_SECONDS: Final[float] = 5.0
_AGENT_LISTENER_SERVING_STATE: Final[str] = "SERVING"
# What a doorway says of a signed listener that should be serving and is not.
SIGNED_LISTENER_NOT_SERVING_STATE: Final[str] = "NOT_SERVING"
_WATCH_INTERVAL_SECONDS: Final[float] = 10.0
# How long the doorway has to exit after SIGTERM before it is killed. The backend's teardown waits
# this out when it exits its root group, out of the five seconds the Electron shell gives the
# backend, so it is far less than the ten seconds the doorway gives a request in flight.
_SIGTERM_GRACE_SECONDS: Final[float] = 1.0
# Past the grace, for the kill that follows it to be reaped.
_STOP_TIMEOUT_SECONDS: Final[float] = _SIGTERM_GRACE_SECONDS + 2.0
_NO_PROGRAM_REMEDY: Final[str] = (
    f"Build it (`just doorway-package` in a checkout), or set {DOORWAY_BINARY_ENV_VAR} to it, "
    "or turn the use_local_doorway setting off."
)


def resolve_local_doorway_setting(environment: Mapping[str, str], configured: bool | None) -> bool | None:
    """What this install says of running the doorway: its setting, unless the environment says ``1`` or ``0``.

    None when neither says anything, which leaves it to the env's default.

    Raises :class:`LocalDoorwayError` for any other value of the variable.
    """
    override = environment.get(LOCAL_DOORWAY_ENV_VAR)
    if override is None or override == "":
        return configured
    if override == "1":
        return True
    if override == "0":
        return False
    raise LocalDoorwayError(f"{LOCAL_DOORWAY_ENV_VAR} must be 1 or 0, not {override!r}.")


def is_doorway_program_present(doorway_binary: str | None) -> bool:
    """Whether the doorway program this build names is there to be started."""
    return doorway_binary is not None and (shutil.which(doorway_binary) is not None or Path(doorway_binary).is_file())


def decide_is_local_doorway_enabled(
    setting: bool | None,
    is_on_by_default: bool,
    doorway_binary: str | None,
) -> bool:
    """Whether this computer's gateway is the doorway: what the install says, and the env's default otherwise.

    A default is followed only by a build that has the doorway program, so that an env where the doorway is
    on by default still gets a gateway from a checkout that has not built it. A setting somebody turned on is
    followed either way, and fails where the doorway is started.
    """
    if setting is not None:
        return setting
    if not is_on_by_default:
        return False
    if is_doorway_program_present(doorway_binary):
        return True
    logger.warning(
        "This env runs the doorway by default, but this build has no doorway program, so this computer "
        "runs the latchkey gateway. A start from a checkout builds it (`pnpm start`), and so does "
        "`just doorway-package`."
    )
    return False


@pure
def is_doorway_missing_from_build(
    setting: bool | None,
    is_on_by_default: bool,
    is_program_present: bool,
    is_machine_installer_present: bool,
) -> bool:
    """Whether the env's default is the doorway and this build lacks the part a default would use.

    The program is missed only by an install that leaves the choice to the
    env: one that turned the doorway off chose the gateway for this computer,
    and one that turned it on fails where the doorway is started. The
    installer is missed whatever the install says, since it is what gives a
    new workspace's machine its doorway.
    """
    if not is_on_by_default:
        return False
    is_program_missed = setting is None and not is_program_present
    return is_program_missed or not is_machine_installer_present


def find_checkout_root() -> Path | None:
    """The checkout this backend runs from, or None for one installed any other way, as a packaged app's is."""
    return _checkout_root_holding(Path(__file__))


def _checkout_root_holding(module_file: Path) -> Path | None:
    """The checkout that holds this module as ``module_file``, or None when that path is in no checkout.

    A checkout is known by the doorway's project being where a checkout holds it. A path with too few
    directories above it to be in one is in none.
    """
    parents = module_file.resolve().parents
    if len(parents) <= _CHECKOUT_ROOT_PARENT_COUNT:
        return None
    candidate = parents[_CHECKOUT_ROOT_PARENT_COUNT]
    return candidate if (candidate / _CHECKOUT_DOORWAY_PROJECT / "package.json").is_file() else None


def resolve_doorway_binary(
    environment: Mapping[str, str],
    # The checkout the backend runs from, or None when it runs from none.
    checkout_root: Path | None,
) -> str | None:
    """The doorway program: the one the Electron shell names, or None when it says this build has none.

    The shell says so with an empty value. A backend that no shell started has no such variable: it uses the
    doorway its checkout has built, where the shell would have found it, and ``doorway`` on ``PATH`` otherwise.
    """
    named = environment.get(DOORWAY_BINARY_ENV_VAR)
    if named is not None:
        return named or None
    if checkout_root is not None and (checkout_root / _CHECKOUT_DOORWAY_PROGRAM_EVIDENCE).is_file():
        return str(checkout_root / _CHECKOUT_DOORWAY_PROGRAM)
    return _DEFAULT_DOORWAY_BINARY


def resolve_doorway_machine_package_directory(
    environment: Mapping[str, str],
    # The checkout the backend runs from, or None when it runs from none.
    checkout_root: Path | None,
) -> Path | None:
    """Where what installs the doorway on a machine is: the directory the environment names, or the checkout's, when it holds it.

    The Electron shell names the directory only when the doorway's build wrote its manifest there, and names
    an empty value otherwise. A backend that no shell started has no such variable, and looks where its
    checkout's build writes the installer. A value from anywhere is held to the same, and the manifest is
    read as the forward reads it: a directory without one, or with one the forward refuses (as an earlier
    build of the doorway leaves in a checkout), holds no installer, so that this app never marks a machine
    for a doorway its forward cannot install. The forward runs in another directory, so the path is made
    absolute here.
    """
    named = environment.get(DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR)
    if named is None:
        built_in_checkout = (
            None if checkout_root is None else checkout_root / _CHECKOUT_DOORWAY_MACHINE_PACKAGE_DIRECTORY
        )
        # A checkout that has built no installer is not one that named a directory with none in it.
        if built_in_checkout is None or not (built_in_checkout / DOORWAY_PACKAGE_MANIFEST_FILENAME).is_file():
            return None
        return _usable_doorway_machine_package_directory(built_in_checkout)
    if named == "":
        return None
    return _usable_doorway_machine_package_directory(Path(named).expanduser())


def _usable_doorway_machine_package_directory(named_directory: Path) -> Path | None:
    """``named_directory`` made absolute when it holds an installer the forward accepts, else None, with a warning that says why."""
    directory = named_directory.resolve()
    if not (directory / DOORWAY_PACKAGE_MANIFEST_FILENAME).is_file():
        logger.warning(
            "{} holds no doorway package (no {}); this app installs the doorway on no machine",
            directory,
            DOORWAY_PACKAGE_MANIFEST_FILENAME,
        )
        return None
    try:
        load_doorway_machine_package(directory)
    except DoorwayPackageError as e:
        logger.warning(
            "The doorway package in {} cannot be used, so this app installs the doorway on no machine: {}. "
            "Build it again with `just doorway-package` in a checkout.",
            directory,
            e,
        )
        return None
    return directory


@pure
def doorway_source_for_machines(repository: DoorwayRepository, release_channel: ReleaseChannel) -> DoorwaySource:
    """Where a machine this app installs the doorway on takes it from: the env's repository, on the app's own release channel."""
    match release_channel:
        case ReleaseChannel.STABLE:
            return DoorwaySource(repository=repository, channel=DoorwayChannel.STABLE)
        case ReleaseChannel.BETA:
            return DoorwaySource(repository=repository, channel=DoorwayChannel.BETA)
        case ReleaseChannel.ALPHA:
            return DoorwaySource(repository=repository, channel=DoorwayChannel.ALPHA)
        case _ as unreachable:
            assert_never(unreachable)


class LocalDoorwayAddresses(FrozenModel):
    """Where this computer's doorway listens, kept for as long as the backend runs."""

    agent_port: int = Field(description="The loopback port agents, tunnels and the backend's gateway client reach.")
    signed_port: int = Field(
        description="The loopback port of the signed listener, which a workspace's container reaches through a tunnel."
    )
    owner_socket_path: Path = Field(description="The Unix socket of the owner side, which only this user can open.")


def resolve_local_doorway_owner_socket_path(
    state_dir: Path,
    tier: str,
    # The process that starts the doorway. It has no default, which would be the process that imported this module.
    pid: int,
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    uid: int = os.getuid(),
) -> Path:
    """Where the owner side's socket goes: under the state root, or in the user's runtime directory.

    A Unix socket's path is capped at about a hundred bytes and the state root
    is long on macOS, so a path over the cap falls back to a directory of this
    tier's own in the user's runtime directory, as the same-machine API socket
    does (``api_socket.py``). Only under the shared ``/tmp`` does the directory's
    name carry the uid: the fallback has little room to spare under the cap, and
    a runtime directory is the user's already. The directory is created for this
    user alone before the doorway is started, and one that is someone else's is
    refused.

    The file is named for the process that starts the doorway. A doorway
    removes its socket's path as it exits, whichever process bound that path
    last, so one left by a backend that died must not share a path with the
    doorway of the backend that follows it.
    """
    filename = f"{_OWNER_SOCKET_FILENAME_PREFIX}{pid}{_OWNER_SOCKET_FILENAME_SUFFIX}"
    canonical = state_dir / _DOORWAY_DIRECTORY_NAME / filename
    if len(str(canonical).encode()) <= max_socket_path_bytes(platform):
        return canonical
    runtime_dir = resolve_user_runtime_directory(platform, environ)
    if runtime_dir is not None:
        return runtime_dir / f"imbue-studio-{tier}-doorway" / filename
    return Path("/tmp") / f"imbue-studio-{uid}-{tier}-doorway" / filename


def choose_local_doorway_addresses(listen_host: str, state_dir: Path, tier: str) -> LocalDoorwayAddresses:
    """Choose two free ports on ``listen_host``, for agents and for the signed listener, and the socket of the owner side."""
    agent_port = allocate_free_port(listen_host)
    return LocalDoorwayAddresses(
        agent_port=agent_port,
        signed_port=allocate_free_port_other_than(listen_host, agent_port, allocate_free_port),
        owner_socket_path=resolve_local_doorway_owner_socket_path(state_dir, tier, pid=os.getpid()),
    )


def allocate_free_port_other_than(listen_host: str, taken_port: int, allocate_port: Callable[[str], int]) -> int:
    """A free port on ``listen_host`` that is not ``taken_port``, as ``allocate_port`` names free ports there.

    A port is free until something binds it, and neither of the doorway's
    ports is bound before the doorway starts, so the system may name one twice.
    """
    for _ in range(_PORT_ALLOCATION_ATTEMPTS):
        port = allocate_port(listen_host)
        if port != taken_port:
            return port
    raise LocalDoorwayError(
        f"No free port other than {taken_port} was found on {listen_host} for the doorway's signed listener."
    )


def resolve_local_doorway_answer_key_path(state_dir: Path) -> Path:
    """Where the doorway keeps the key it signs its answers with: a file of this install, kept across restarts.

    The doorway makes the key the first time it starts. The directory is made
    this user's alone before the doorway is started, so the key is one no
    other user can read whatever the file's own mode.
    """
    return state_dir.resolve() / _DOORWAY_DIRECTORY_NAME / _ANSWER_KEY_FILENAME


def _prepare_private_directory(directory: Path, purpose: str) -> None:
    """Create ``directory`` for this user alone.

    Raises :class:`LocalDoorwayError` when the directory cannot be made this
    user's own: what is kept in a directory someone else owns could be replaced.
    """
    try:
        directory.mkdir(mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
        status = directory.lstat()
        if directory.is_symlink() or status.st_uid != os.getuid():
            raise LocalDoorwayError(f"The directory for {purpose}, {directory}, is not this user's own directory.")
        directory.chmod(_PRIVATE_DIRECTORY_MODE)
    except OSError as e:
        raise LocalDoorwayError(f"Failed to prepare {directory} for {purpose}: {e}") from e


def _prepare_owner_socket_directory(owner_socket_path: Path) -> None:
    """Create the directory of the owner side's socket for this user alone, holding no socket of an earlier run.

    Raises :class:`LocalDoorwayError` when the directory cannot be made this
    user's own: a directory someone else owns could have its socket replaced.
    """
    directory = owner_socket_path.parent
    _prepare_private_directory(directory, "the doorway's owner socket")
    try:
        # One backend runs for a state root at a time, so every other socket here is a dead backend's.
        for left_behind in directory.glob(f"{_OWNER_SOCKET_FILENAME_PREFIX}*{_OWNER_SOCKET_FILENAME_SUFFIX}"):
            if left_behind != owner_socket_path:
                left_behind.unlink(missing_ok=True)
    except OSError as e:
        raise LocalDoorwayError(f"Failed to prepare {directory} for the doorway's owner socket: {e}") from e


class _AgentListenerStatus(FrozenModel):
    """What a doorway's status says of its agent listener."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    state: str = Field(description="SERVING when the doorway serves agents.")
    reason: str | None = Field(default=None, description="Why the doorway serves no agent, when it serves none.")


class _DoorwayStatus(FrozenModel):
    """The part of a doorway's status the backend reads."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    agent_listener: _AgentListenerStatus = Field(description="Whether the doorway serves agents.")
    operations: tuple[str, ...] = Field(default=(), description="The owner operations the doorway serves, by name.")
    signed_listener: SignedListenerStatus | None = Field(
        default=None, description="What the doorway says of its signed listener; None from a doorway that has none."
    )


def _read_agent_listener_status(owner_socket_path: Path) -> _AgentListenerStatus:
    """Ask the doorway, on its owner side, whether it serves agents.

    Raises :class:`LocalDoorwayError` when the status cannot be read.
    """
    return _read_status(owner_socket_path).agent_listener


def read_local_doorway_operations(owner_socket_path: Path) -> frozenset[str]:
    """The owner operations the doorway of this computer names in its status.

    Raises :class:`LocalDoorwayError` when the status cannot be read.
    """
    return frozenset(_read_status(owner_socket_path).operations)


def set_local_doorway_web_access(
    owner_socket_path: Path,
    host_id: HostId,
    is_open: bool,
    # The keys whose signatures the doorway accepts for the host, as ssh-ed25519 lines. Sent only to open.
    owner_public_keys: Sequence[str],
) -> bool:
    """Tell the doorway of this computer whether the workspace on ``host_id`` has web access, and who may sign for it.

    The doorway keeps what it is told in the host's own directory and reads it
    for each signed request, so the request may be sent twice without harm and
    outlives a restart of the doorway. Returns False, having changed nothing,
    for a doorway that serves no such operation. A doorway that took an open
    while its signed listener is not serving has kept it, which is logged:
    the web reaches nothing there until the listener serves.

    Raises :class:`LocalDoorwayError` when the doorway cannot be asked, or refuses.
    """
    body: dict[str, object] = {"is_open": is_open}
    if is_open:
        body["owner_public_keys"] = list(owner_public_keys)
    with httpx2.Client(transport=httpx2.HTTPTransport(uds=str(owner_socket_path))) as client:
        try:
            response = client.post(
                _WEB_ACCESS_URL,
                headers={DOORWAY_HOST_HEADER: str(host_id), "Content-Type": "application/json"},
                content=json.dumps(body).encode("utf-8"),
                timeout=_WEB_ACCESS_TIMEOUT_SECONDS,
            )
        except httpx2.RequestError as e:
            raise LocalDoorwayError(
                f"The doorway could not be told of the web access of host {host_id}: {type(e).__name__}: {e}"
            ) from e
    if response.status_code == httpx2.codes.NOT_FOUND:
        return False
    if response.status_code >= httpx2.codes.BAD_REQUEST:
        raise LocalDoorwayError(
            f"The doorway answered HTTP {response.status_code} when told of the web access of host {host_id}."
        )
    signed_listener = parse_signed_listener_status(response.content)
    if is_open and signed_listener is not None and signed_listener.state == SIGNED_LISTENER_NOT_SERVING_STATE:
        logger.warning(
            "This computer's doorway took the web access of host {}, and its signed listener is not serving: {}",
            host_id,
            signed_listener.reason or "no reason given",
        )
    return True


def _read_status(owner_socket_path: Path) -> _DoorwayStatus:
    with httpx2.Client(transport=httpx2.HTTPTransport(uds=str(owner_socket_path))) as client:
        try:
            response = client.get(_STATUS_URL, timeout=_STATUS_READ_TIMEOUT_SECONDS)
        except httpx2.RequestError as e:
            raise LocalDoorwayError(f"The doorway's status could not be asked for: {type(e).__name__}: {e}") from e
    if response.status_code != httpx2.codes.OK:
        raise LocalDoorwayError(f"The doorway answered HTTP {response.status_code} for its status.")
    try:
        return _DoorwayStatus.model_validate_json(response.content)
    except ValidationError as e:
        raise LocalDoorwayError(
            "The doorway answered a status that does not say whether its agent listener is serving."
        ) from e


def desktop_gateway_directory_preparer(
    latchkey: Latchkey, device_id: DesktopDeviceId, concurrency_group: ConcurrencyGroup
) -> Callable[[], None]:
    """What ``mngr latchkey forward`` does before it starts a gateway of its own, for the backend to do instead.

    Nothing else may be running a gateway over the directory when the
    returned function is called, so a forward left by an earlier run is
    stopped first.
    """
    return lambda: prepare_desktop_gateway_directory(
        latchkey, PermissionsMigrationContext(device_id=device_id), concurrency_group
    )


class LocalDoorway(MutableModel):
    """Runs the doorway of this computer for as long as the backend runs.

    :meth:`start` prepares the latchkey directory, starts the doorway in its
    desktop role and waits for its owner side. A doorway that serves its owner
    side and no agent is kept, since its owner side is how it is looked at and
    repaired. A watch thread then starts the doorway again, at the same
    addresses, whenever its process is found gone.
    """

    doorway_binary: str | None = Field(
        frozen=True,
        description="The doorway program, as a path or a name on PATH, or None when this build has none.",
    )
    latchkey: Latchkey = Field(frozen=True, description="The latchkey directory the doorway serves.")
    device: DesktopDeviceIdentity = Field(
        frozen=True,
        description="Who this computer is: what the gateway answers on /devices.",
    )
    prepare_directory: Callable[[], None] = Field(
        frozen=True,
        description=(
            "Does what a gateway over the latchkey directory needs done before it starts, once, before the "
            "first start. See desktop_gateway_directory_preparer."
        ),
    )
    addresses: LocalDoorwayAddresses = Field(frozen=True, description="Where the doorway listens.")
    answer_key_path: Path = Field(
        frozen=True,
        description=(
            "The file the doorway keeps the key it signs its answers with in, and makes the first time it "
            "starts. See resolve_local_doorway_answer_key_path."
        ),
    )
    extra_env: Mapping[str, str] = Field(
        frozen=True,
        description=(
            "What the gateway's extensions and its permission checks read from the environment, beyond what "
            "latchkey itself is told."
        ),
    )
    parent_pid: int = Field(frozen=True, description="The process whose end is the doorway's end.")
    concurrency_group: ConcurrencyGroup = Field(frozen=True, description="The group that owns the doorway's process.")
    start_timeout_seconds: float = Field(
        default=_START_TIMEOUT_SECONDS, frozen=True, description="How long a start waits for the owner socket."
    )
    watch_interval_seconds: float = Field(
        default=_WATCH_INTERVAL_SECONDS, frozen=True, description="How often the doorway's process is checked."
    )

    # Guards the fields below. Never held across a start, which can take seconds.
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Held across a start, so two callers never start two doorways.
    _start_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _process: RunningProcess | None = PrivateAttr(default=None)
    _is_directory_prepared: bool = PrivateAttr(default=False)
    # Why the doorway served no agent when that was last logged, so a start that finds the same says it once.
    _logged_not_serving_reason: str | None = PrivateAttr(default=None)
    _is_watching: bool = PrivateAttr(default=False)
    _stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    # The public half of the key the doorway signs its answers with, once the status of the doorway now running
    # has said it.
    _answer_key: str | None = PrivateAttr(default=None)

    @property
    def is_running(self) -> bool:
        """Whether the doorway's process is alive."""
        with self._lock:
            process = self._process
        return process is not None and process.poll() is None

    def read_answer_key(self) -> str | None:
        """The public half of the key the doorway signs its answers with, as an OpenSSH public key line.

        Asked of the doorway's status until it has said one, and answered
        as it was said from then on, until the doorway is started again. None
        for a doorway that has said none and is not running, cannot be asked,
        or names no key: one from before the signed listener, or one that
        could not make its key.
        """
        with self._lock:
            known = self._answer_key
        if known is not None or not self.is_running:
            return known
        try:
            signed_listener = _read_status(self.addresses.owner_socket_path).signed_listener
        except LocalDoorwayError as e:
            logger.debug("Could not ask the doorway of this computer for its answer key: {}", e)
            return None
        answer_key = signed_listener.answer_key if signed_listener is not None else None
        with self._lock:
            self._answer_key = answer_key
        return answer_key

    def start(self) -> None:
        """Prepare the latchkey directory, start the doorway, and keep it running until :meth:`stop`.

        The watch thread is started even when the doorway did not come up, so a
        failure that passes is recovered from without a restart of the app. A
        build with no doorway program is not watched: it has none until the app
        is started again.

        Raises :class:`LocalDoorwayError` when the doorway cannot be started.
        """
        try:
            self.ensure_running()
        finally:
            with self._lock:
                is_watch_needed = (
                    self.doorway_binary is not None and not self._is_watching and not self._stop_event.is_set()
                )
                self._is_watching = self._is_watching or is_watch_needed
            if is_watch_needed:
                start_mngr_thread(
                    self.concurrency_group,
                    target=self._watch,
                    name="minds-local-doorway-watch",
                    daemon=True,
                    is_checked=False,
                )

    def ensure_running(self) -> None:
        """Start the doorway unless its process is alive, or it was stopped.

        Raises :class:`LocalDoorwayError` when it cannot be started.
        """
        with self._start_lock:
            with self._lock:
                previous = self._process
            if self._stop_event.is_set() or (previous is not None and previous.poll() is None):
                return
            if previous is not None:
                logger.warning(
                    "The doorway of this computer exited with code {}; starting it again at the same addresses",
                    previous.poll(),
                )
            process = self._spawn()
            with self._lock:
                is_stopped = self._stop_event.is_set()
                if not is_stopped:
                    self._process = process
                    self._answer_key = None
            if is_stopped:
                _terminate(process)

    def stop(self) -> None:
        """Stop the doorway and the watch that would start it again."""
        self._stop_event.set()
        with self._lock:
            process = self._process
            self._process = None
        if process is not None:
            logger.info("Stopping the doorway of this computer")
            _terminate(process)

    def _watch(self) -> None:
        while not self._stop_event.wait(timeout=self.watch_interval_seconds):
            try:
                self.ensure_running()
            except LocalDoorwayError as e:
                logger.warning("The doorway of this computer is not running; trying again shortly: {}", e)

    def _spawn(self) -> RunningProcess:
        doorway_binary = self.doorway_binary
        if doorway_binary is None:
            raise LocalDoorwayError(f"This build has no doorway program. {_NO_PROGRAM_REMEDY}")
        if not is_doorway_program_present(doorway_binary):
            raise LocalDoorwayError(f"The doorway program was not found: {doorway_binary}. {_NO_PROGRAM_REMEDY}")
        environment = self._build_environment()
        owner_socket_path = self.addresses.owner_socket_path
        _prepare_owner_socket_directory(owner_socket_path)
        _prepare_private_directory(self.answer_key_path.parent, "the doorway's answer key")
        output_tail = GatewayOutputTail(log_line=_log_doorway_output_line)
        try:
            process = self.concurrency_group.run_process_in_background(
                command=[doorway_binary, _DESKTOP_ROLE],
                env=environment,
                on_output=output_tail.on_output,
                # This class starts a doorway that died again, and a checked
                # strand that failed would make that very call raise.
                is_checked_by_group=False,
                is_output_accumulated=False,
                shutdown_timeout_sec=_SIGTERM_GRACE_SECONDS,
            )
        except (ConcurrencyExceptionGroup, ProcessSetupError, OSError) as e:
            raise LocalDoorwayError(f"Failed to start the doorway of this computer: {e}") from e
        deadline = time.monotonic() + self.start_timeout_seconds
        while not is_socket_answering(
            owner_socket_path,
            max(min(_START_POLL_SECONDS, deadline - time.monotonic()), _OWNER_SOCKET_PROBE_FLOOR_SECONDS),
        ):
            exit_code = process.poll()
            if exit_code is None and time.monotonic() < deadline:
                threading.Event().wait(timeout=_START_RETRY_PAUSE_SECONDS)
                continue
            _terminate(process)
            # Its output reaches the log at DEBUG alone, which a report of this failure does not carry.
            logger.warning(
                "What the doorway of this computer said before it failed to start:\n{}",
                output_tail.render(secrets_in_gateway_environment(environment)) or "<no output>",
            )
            if exit_code is not None:
                raise LocalDoorwayError(
                    f"The doorway of this computer exited with code {exit_code} before it accepted "
                    f"connections on {owner_socket_path}."
                )
            raise LocalDoorwayError(
                f"The doorway of this computer did not accept connections on {owner_socket_path} within "
                f"{self.start_timeout_seconds}s."
            )
        self._log_whether_agents_are_served()
        return process

    def _log_whether_agents_are_served(self) -> None:
        """Read the status of a doorway whose owner side is up, and say once why it serves no agent."""
        owner_socket_path = self.addresses.owner_socket_path
        agent_address = f"{self.latchkey.listen_host}:{self.addresses.agent_port}"
        try:
            agent_listener = _read_agent_listener_status(owner_socket_path)
        except LocalDoorwayError as e:
            logger.warning(
                "The doorway of this computer is serving its owner side on {}, and did not say whether it "
                "serves agents on {}: {}",
                owner_socket_path,
                agent_address,
                e,
            )
            return
        if agent_listener.state == _AGENT_LISTENER_SERVING_STATE:
            self._logged_not_serving_reason = None
            logger.info(
                "The doorway of this computer is serving agents on {} and its owner side on {}",
                agent_address,
                owner_socket_path,
            )
            return
        not_serving_reason = agent_listener.reason or agent_listener.state
        if not_serving_reason == self._logged_not_serving_reason:
            return
        self._logged_not_serving_reason = not_serving_reason
        logger.warning(
            "The doorway of this computer is serving no agent on {} ({}); it is kept running, with its owner "
            "side on {}",
            agent_address,
            not_serving_reason,
            owner_socket_path,
        )

    def _build_environment(self) -> dict[str, str]:
        """Prepare the directory the first time, and build what the doorway is started with."""
        try:
            if not self._is_directory_prepared:
                self.prepare_directory()
                self._is_directory_prepared = True
            environment = self.latchkey.build_gateway_environment(self.addresses.agent_port)
        except (LatchkeyError, LatchkeyStoreError, OSError) as e:
            raise LocalDoorwayError(f"Failed to prepare for the doorway of this computer: {e}") from e
        # The backend's Latchkey names no device, so the gateway's device list is told here.
        environment.update(build_local_device_env(self.device))
        environment.update(self.extra_env)
        environment.update(
            {
                "DOORWAY_OWNER_SOCKET_PATH": str(self.addresses.owner_socket_path),
                "DOORWAY_SIGNED_LISTEN_PORT": str(self.addresses.signed_port),
                "DOORWAY_ANSWER_KEY_PATH": str(self.answer_key_path),
                "DOORWAY_HOSTS_DIRECTORY": str(hosts_dir(self.latchkey.plugin_data_dir)),
                "DOORWAY_EXTENSION_DATA_DIRECTORY": str(
                    gateway_extensions_directory(self.latchkey.latchkey_directory)
                ),
                "DOORWAY_PARENT_PID": str(self.parent_pid),
                "DOORWAY_MAX_BODY_SIZE_BYTES": str(GATEWAY_MAX_BODY_SIZE_BYTES),
            }
        )
        return environment


def _terminate(process: RunningProcess) -> None:
    if not process.wait_for_termination(_STOP_TIMEOUT_SECONDS):
        logger.warning("The doorway of this computer was still stopping after {}s", _STOP_TIMEOUT_SECONDS)


def _log_doorway_output_line(line: str, is_stdout: bool) -> None:
    logger.debug("doorway: {}", line.rstrip("\n"))
